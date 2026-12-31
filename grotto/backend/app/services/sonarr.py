"""
sonarr.py

Client for interacting with the Sonarr v3 API to search for and download TV series.

Connection settings (SONARR_HOST, SONARR_PORT, SONARR_API_KEY) are read from
the application settings (see app/config/config.py), which load them from the
environment / .env file. Set these in your .env (see .env.example) to point
at your Sonarr instance, then use SonarrClient to look up shows and add them
to the library (which triggers Sonarr to start downloading them).

Grotto's own requests go through the by-id calls rather than the text search:
``lookup_by_tvdb_id`` / ``add_series_by_tvdb_id`` are exact, where matching a
name can add the wrong show with nobody there to correct it.

Example:
    from app.services.sonarr import SonarrClient

    client = SonarrClient()
    results = client.search_series("Breaking Bad")
    for show in results:
        print(show.tvdb_id, show.title, show.year)

    client.add_series(results[0])

    # Or, without a search, which is what a request does:
    client.add_series_by_tvdb_id(81189)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import requests

from app.config import get_settings
from app.services.prowlarr import normal_name

# Word edges for release names, where "_" is a space.
_START, _END = r"(?<![a-z\d])", r"(?![a-z\d])"

# "S01 to S03", "Season 1 & 2", "S01 to 03". Sonarr catches "S01-S03" itself.
# "S2 - 05" is an episode, and "S2 (S02)" is one season said twice.
SHOW_PACK = (
    rf"/{_START}S(?:eason[\W_]*)?0?(\d|[1-9]\d)(?:(?!&)[\W_])*"
    r"(?:(?:to|thru|through|and|&)[\W_]*(?:S(?:eason[\W_]*)?)?|S(?:eason[\W_]*)?)"
    rf"(?!0?\1(?!\d))\d\d?{_END}/i"
)

# What TheTVDB adds to a name that is taken: "(2024)", "(US)", "(CA) (2012)".
_TOLD_APART_BY = re.compile(r"(?:\s*\((?:\d{4}|[A-Z]{2})\))+$")

# How releases name the service they came from, by TheTVDB's name for it.
SERVICE_TAGS = {
    "Netflix": "NF|Netflix",
    "Prime Video": "AMZN",
    "Disney+": "DSNP",
    "Hulu": "HULU",
    "Apple TV": "ATVP",
    "Paramount+": "PMTP",
}


class SonarrError(Exception):
    """Raised when the Sonarr API returns an error response or an operation is invalid."""


@dataclass
class SeriesSearchResult:
    """A single match from a Sonarr series lookup (not necessarily in the library yet)."""

    tvdb_id: int
    title: str
    year: int | None
    overview: str | None
    status: str | None
    seasons: int
    poster_url: str | None
    fanart_url: str | None
    genres: list[str]
    runtime: int | None
    rating: float | None
    raw: dict[str, Any]


@dataclass
class DownloadStatus:
    """Current Sonarr queue state for a series with an active or recent download."""

    status: str
    tracked_download_state: str | None
    size: float
    size_remaining: float | None


@dataclass
class SeriesResult:
    """A series that exists in the Sonarr library."""

    id: int
    tvdb_id: int
    title: str
    monitored: bool
    year: int | None
    overview: str | None
    poster_url: str | None
    fanart_url: str | None
    genres: list[str]
    runtime: int | None
    rating: float | None
    download_status: DownloadStatus | None
    raw: dict[str, Any]


class SonarrClient:
    """Thin wrapper around the Sonarr v3 API for searching and downloading TV series."""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        api_key: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        settings = get_settings()
        host = host or settings.SONARR_HOST
        port = port or settings.SONARR_PORT
        api_key = api_key or settings.SONARR_API_KEY
        if not api_key:
            raise ValueError("Sonarr API key is required (set SONARR_API_KEY in .env)")
        self.base_url = f"http://{host}:{port}/api/v3"
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"X-Api-Key": api_key})

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}{path}"
        response = self._session.request(method, url, timeout=self.timeout, **kwargs)
        if not response.ok:
            raise SonarrError(
                f"Sonarr API request failed: {method} {path} -> {response.status_code} {response.text}"
            )
        return response.json() if response.content else None

    # ------------------------------------------------------------------
    # Searching
    # ------------------------------------------------------------------

    def search_series(self, term: str) -> list[SeriesSearchResult]:
        """
        Search for TV series by title using Sonarr's external lookup (TheTVDB).

        Args:
            term: Show title (or partial title) to search for.

        Returns:
            Matching shows, ordered by Sonarr's relevance ranking.
        """
        data = self._request("GET", "/series/lookup", params={"term": term})
        return [self._to_search_result(item) for item in data]

    def lookup_by_tvdb_id(self, tvdb_id: int) -> SeriesSearchResult | None:
        """
        Resolve a show by its TVDB id, for adding it without a text search.

        Sonarr has no lookup-by-id endpoint of its own, but its term lookup
        understands a ``tvdb:<id>`` prefix, which is exact. That matters for
        requests: matching a title by name can pick the wrong show entirely
        when two share one, and there is nobody to disambiguate it.

        Args:
            tvdb_id: TheTVDB id, which TMDB supplies in external_ids.

        Returns:
            The match, or None if Sonarr doesn't recognise the id.
        """
        data = self._request("GET", "/series/lookup", params={"term": f"tvdb:{tvdb_id}"})
        for item in data or []:
            if item.get("tvdbId") == tvdb_id:
                return self._to_search_result(item)
        return None

    def get_library_series(self, tvdb_id: int | None = None) -> list[SeriesResult]:
        """Return all series currently in the Sonarr library, with their current download status."""
        # Left out of the query when it is None.
        data = self._request("GET", "/series", params={"tvdbId": tvdb_id})
        download_statuses = self._download_status_by_series_id()
        return [self._to_series_result(item, download_statuses.get(item.get("id", 0))) for item in data]

    def find_in_library_by_tvdb_id(self, tvdb_id: int) -> SeriesResult | None:
        """Return the library entry for a given TVDB id, or None if not added yet."""
        for series in self.get_library_series(tvdb_id):
            if series.tvdb_id == tvdb_id:
                return series
        return None

    # ------------------------------------------------------------------
    # Download status / single item lookup
    # ------------------------------------------------------------------

    def get_queue(self, series_ids: list[int] | None = None) -> list[dict[str, Any]]:
        """
        Return raw Sonarr queue entries (active/recent downloads), optionally
        filtered to specific series ids.
        """
        # All of it: a title past the end would look like it is still searching.
        params: dict[str, Any] = {"pageSize": 10000}
        if series_ids is not None:
            params["seriesIds"] = series_ids
        data = self._request("GET", "/queue", params=params)
        return data.get("records") or []

    def _download_status_by_series_id(self) -> dict[int, DownloadStatus]:
        statuses: dict[int, DownloadStatus] = {}
        for item in self.get_queue():
            series_id = item.get("seriesId")
            if series_id is not None:
                statuses[series_id] = self._to_download_status(item)
        return statuses

    def download_status_by_episode_id(
        self, series_ids: list[int] | None = None
    ) -> dict[int, DownloadStatus]:
        """
        Queue entries keyed by episode id rather than series id.

        A series downloading three episodes has three queue entries, all with
        the same seriesId. Keying by series collapses them to whichever one
        came last, which is why the detail page and the player need this one:
        "Downloading 41%" belongs to an episode, not to a show.
        """
        statuses: dict[int, DownloadStatus] = {}
        for item in self.get_queue(series_ids=series_ids):
            episode_id = item.get("episodeId")
            if episode_id is not None:
                statuses[episode_id] = self._to_download_status(item)
        return statuses

    def get_episodes(self, series_id: int, include_episode_file: bool = True) -> list[dict[str, Any]]:
        """
        Every episode Sonarr knows about for a series.

        Args:
            series_id: The Sonarr series id.
            include_episode_file: Ask Sonarr to inline each episode's file
                record, which carries the quality and the media info the
                detail page shows as "1080p · English 5.1", and its still.

        Returns:
            Raw Sonarr episode records, in Sonarr's order.
        """
        params: dict[str, Any] = {"seriesId": series_id}
        if include_episode_file:
            params["includeEpisodeFile"] = "true"
            params["includeImages"] = "true"
        return self._request("GET", "/episode", params=params) or []

    # ------------------------------------------------------------------
    # Library configuration helpers
    # ------------------------------------------------------------------

    def get_quality_profiles(self) -> list[dict[str, Any]]:
        return self._request("GET", "/qualityprofile")

    def get_root_folders(self) -> list[dict[str, Any]]:
        return self._request("GET", "/rootfolder")

    def _default_quality_profile_id(self) -> int:
        profiles = self.get_quality_profiles()
        if not profiles:
            raise SonarrError("No quality profiles configured in Sonarr")
        return profiles[0]["id"]

    def _default_root_folder_path(self) -> str:
        folders = self.get_root_folders()
        if not folders:
            raise SonarrError("No root folders configured in Sonarr")
        return folders[0]["path"]

    # ------------------------------------------------------------------
    # Adding / downloading
    # ------------------------------------------------------------------

    def add_series(
        self,
        series: SeriesSearchResult,
        quality_profile_id: int | None = None,
        root_folder_path: str | None = None,
        monitored: bool = True,
        season_folder: bool = True,
        search_now: bool = True,
        monitor: str | None = None,
    ) -> SeriesResult:
        """
        Add a series found via search_series() to the Sonarr library, which
        causes Sonarr to monitor it and (if search_now is True) immediately
        search indexers and start downloading it.

        Args:
            series: A result from search_series().
            quality_profile_id: Quality profile to use. Defaults to the
                first profile configured in Sonarr.
            root_folder_path: Library folder to store the series in.
                Defaults to the first root folder configured in Sonarr.
            monitored: Whether Sonarr should monitor this series for episodes.
            season_folder: Whether to organize episodes into season subfolders.
            search_now: Whether to immediately search for and download
                missing episodes after adding.
            monitor: Sonarr's own monitor mode ("all", "none", "future", ...),
                when the caller wants something other than all-or-nothing. A
                request for some episodes adds the show with "none" and then
                monitors only those.

        Returns:
            The series record as Sonarr created it in the library.

        Raises:
            SonarrError: If the series is already in the library, or Sonarr
                rejects the add request (e.g. invalid root folder/profile).
        """
        if self.find_in_library_by_tvdb_id(series.tvdb_id):
            raise SonarrError(f"'{series.title}' is already in the Sonarr library")

        payload = dict(series.raw)
        payload["qualityProfileId"] = quality_profile_id or self._default_quality_profile_id()
        payload["rootFolderPath"] = root_folder_path or self._default_root_folder_path()
        payload["monitored"] = monitored
        payload["seasonFolder"] = season_folder
        payload["addOptions"] = {
            "monitor": monitor or ("all" if monitored else "none"),
            "searchForMissingEpisodes": search_now,
            "searchForCutoffUnmetEpisodes": False,
        }

        data = self._request("POST", "/series", json=payload)
        return self._to_series_result(data, None)

    def add_series_by_tvdb_id(
        self,
        tvdb_id: int,
        quality_profile_id: int | None = None,
        root_folder_path: str | None = None,
        monitored: bool = True,
        season_folder: bool = True,
        search_now: bool = True,
        monitor: str | None = None,
    ) -> SeriesResult:
        """
        Add a show to the library by its TVDB id alone.

        What a request needs, as opposed to add_series(): no search term, no
        result to pick from, and no chance of adding the wrong show. A show
        already in the library is not an error, because two people requesting
        the same show is a normal thing to happen. If all of it is wanted, the
        episodes without a file are searched for again.

        Releases of another show with the same name are refused before anything
        is searched for, because Sonarr tells releases apart by name alone.

        Args:
            tvdb_id: TheTVDB id to add.
            quality_profile_id: Defaults to Sonarr's first profile.
            root_folder_path: Defaults to Sonarr's first root folder. Anime
                gets its own, which the caller passes.
            monitored: Whether Sonarr should watch for episodes.
            season_folder: Whether to use season subfolders.
            search_now: Whether to search indexers immediately.
            monitor: See add_series().

        Raises:
            SonarrError: If Sonarr doesn't recognise the id, or rejects the add.
        """
        existing = self.find_in_library_by_tvdb_id(tvdb_id)
        if existing is not None:
            try:
                tag = self._refuse_namesakes(existing.raw)
            except (SonarrError, requests.RequestException):
                # The lookup is an outside service, and this show has its rule.
                if not self.has_namesake(existing):
                    raise
                tag = None
            if tag is not None and tag not in (existing.raw.get("tags") or []):
                self._request(
                    "PUT",
                    "/series/editor",
                    json={"seriesIds": [existing.id], "tags": [tag], "applyTags": "add"},
                )
            if monitored and search_now:
                self._search_missing(existing)
            return existing

        match = self.lookup_by_tvdb_id(tvdb_id)
        if match is None:
            raise SonarrError(f"Sonarr has no series with tvdbId {tvdb_id}")
        tag = self._refuse_namesakes(match.raw)
        if tag is not None:
            match.raw["tags"] = [tag]

        return self.add_series(
            match,
            quality_profile_id=quality_profile_id,
            root_folder_path=root_folder_path,
            monitored=monitored,
            season_folder=season_folder,
            search_now=search_now,
            monitor=monitor,
        )

    def _search_missing(self, series: SeriesResult) -> None:
        """
        Search for what a show is missing, monitoring every episode first,
        because Sonarr only searches for monitored ones.
        """
        # "all" unmonitors specials, which may be someone's request.
        # shortcut: they stay unmonitored if the second call fails, redo them by hand
        specials = [
            r["id"]
            for r in self.get_episodes(series.id, include_episode_file=False)
            if r.get("seasonNumber") == 0 and r.get("monitored")
        ]
        # "missing" would unmonitor every episode that has a file, ending upgrades.
        self._request(
            "POST",
            "/seasonpass",
            json={
                "series": [{"id": series.id, "monitored": True}],
                "monitoringOptions": {"monitor": "all"},
            },
        )
        self.monitor_episodes(specials)
        # Sent even if monitored: an earlier try may have got no further.
        self._request(
            "POST",
            "/command",
            json={"name": "MissingEpisodeSearch", "seriesId": series.id},
        )

    # ------------------------------------------------------------------
    # Episode-level requests
    # ------------------------------------------------------------------

    def monitor_episodes(self, episode_ids: list[int], monitored: bool = True) -> None:
        """
        Turn monitoring on (or off) for specific episodes.

        Sonarr won't grab an episode it isn't monitoring, so this is half of
        "Request missing episodes": the other half is search_episodes(). Both
        are needed - monitoring alone only takes effect the next time Sonarr
        happens to look.

        Args:
            episode_ids: Sonarr episode ids, as carried on the episode records.
            monitored: Whether to monitor or unmonitor them.
        """
        if not episode_ids:
            return
        self._request(
            "PUT",
            "/episode/monitor",
            json={"episodeIds": episode_ids, "monitored": monitored},
        )

    def monitor_series(self, series_id: int) -> None:
        """Monitor a show itself, leaving its episodes as they are."""
        self._request(
            "PUT", "/series/editor", json={"seriesIds": [series_id], "monitored": True}
        )

    def search_episodes(self, episode_ids: list[int]) -> None:
        """
        Ask Sonarr to search indexers for specific episodes now.

        Args:
            episode_ids: Sonarr episode ids to search for.
        """
        if not episode_ids:
            return
        self._request(
            "POST",
            "/command",
            json={"name": "EpisodeSearch", "episodeIds": episode_ids},
        )

    def search_season(self, series_id: int, season: int) -> None:
        """Ask Sonarr to search for a whole season, which is what finds a pack."""
        self._request(
            "POST",
            "/command",
            json={"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": season},
        )

    def is_searching(self, series_id: int) -> bool:
        """Whether a search for a show or one of its seasons is still to finish."""
        return any(
            command["name"].endswith("Search")
            and command["status"] in ("queued", "started")
            and (command.get("body") or {}).get("seriesId") == series_id
            for command in self._request("GET", "/command")
        )

    def reject_show_packs(self) -> None:
        """Stop Sonarr downloading a whole show, which it files as one season."""
        self._ensure_release_profile("Grotto: no full-show packs", [SHOW_PACK], [])

    def _refuse_namesakes(self, show: dict[str, Any]) -> int | None:
        """
        Stop Sonarr taking another show's releases for this one's.

        Returns the tag that puts the rule on the show, or None if no other show
        has its name, or nothing is known that tells them apart.
        """
        name = _TOLD_APART_BY.sub("", show["title"])
        namesakes = [
            other.raw
            for other in self.search_series(name)
            if other.tvdb_id != show["tvdbId"]
            and normal_name(_TOLD_APART_BY.sub("", other.title)) == normal_name(name)
        ]
        patterns = namesake_patterns(show, namesakes)
        if not patterns:
            return None
        tag = self._ensure_tag(_namesake_label(show["tvdbId"]))
        self._ensure_release_profile(
            f"Grotto: only {show['title']} ({show['tvdbId']})",
            patterns,
            [tag],
        )
        return tag

    def has_namesake(self, series: SeriesResult) -> bool:
        """Whether a show was found to share its name when it was requested."""
        tags = series.raw.get("tags") or []
        return bool(tags) and any(
            tag["id"] in tags and tag["label"] == _namesake_label(series.tvdb_id)
            for tag in self._request("GET", "/tag")
        )

    def _ensure_tag(self, label: str) -> int:
        for tag in self._request("GET", "/tag"):
            if tag["label"] == label:
                return tag["id"]
        return self._request("POST", "/tag", json={"label": label})["id"]

    def _ensure_release_profile(
        self, name: str, ignored: list[str], tags: list[int]
    ) -> None:
        """Have Sonarr refuse releases matching any of these."""
        for profile in self._request("GET", "/releaseprofile"):
            if profile.get("name") == name:
                if profile["ignored"] != ignored:
                    self._request(
                        "PUT",
                        f"/releaseprofile/{profile['id']}",
                        json={**profile, "ignored": ignored},
                    )
                return
        self._request(
            "POST",
            "/releaseprofile",
            json={
                "name": name,
                "enabled": True,
                "required": [],
                "ignored": ignored,
                "indexerId": 0,
                "tags": tags,
            },
        )

    # ------------------------------------------------------------------
    # Internal conversion helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_image_url(item: dict[str, Any], cover_type: str) -> str | None:
        for image in item.get("images") or []:
            if image.get("coverType") == cover_type:
                return image.get("remoteUrl") or image.get("url")
        return None

    @staticmethod
    def _extract_rating(item: dict[str, Any]) -> float | None:
        return (item.get("ratings") or {}).get("value")

    @staticmethod
    def _to_search_result(item: dict[str, Any]) -> SeriesSearchResult:
        return SeriesSearchResult(
            tvdb_id=item.get("tvdbId", 0),
            title=item.get("title", ""),
            year=item.get("year"),
            overview=item.get("overview"),
            status=item.get("status"),
            seasons=len(item.get("seasons") or []),
            poster_url=SonarrClient._extract_image_url(item, "poster"),
            fanart_url=SonarrClient._extract_image_url(item, "fanart"),
            genres=item.get("genres") or [],
            runtime=item.get("runtime"),
            rating=SonarrClient._extract_rating(item),
            raw=item,
        )

    @staticmethod
    def _to_download_status(item: dict[str, Any]) -> DownloadStatus:
        return DownloadStatus(
            status=item.get("status", "unknown"),
            tracked_download_state=item.get("trackedDownloadState"),
            size=item.get("size", 0.0),
            size_remaining=item.get("sizeleft"),
        )

    @staticmethod
    def _to_series_result(item: dict[str, Any], download_status: DownloadStatus | None) -> SeriesResult:
        return SeriesResult(
            id=item.get("id", 0),
            tvdb_id=item.get("tvdbId", 0),
            title=item.get("title", ""),
            monitored=item.get("monitored", False),
            year=item.get("year"),
            overview=item.get("overview"),
            poster_url=SonarrClient._extract_image_url(item, "poster"),
            fanart_url=SonarrClient._extract_image_url(item, "fanart"),
            genres=item.get("genres") or [],
            runtime=item.get("runtime"),
            rating=SonarrClient._extract_rating(item),
            download_status=download_status,
            raw=item,
        )


def _namesake_label(tvdb_id: int) -> str:
    return f"grotto-{tvdb_id}"


def namesake_patterns(show: dict[str, Any], namesakes: list[dict[str, Any]]) -> list[str]:
    """
    What a release says when it is of another show with this one's name: a year
    this one wasn't on, or a service that only the other is on.

    A release that says neither can't be told apart by its name.
    """
    if not namesakes:
        return []
    # Sonarr dates Battlestar Galactica (2003) to 2005, so both count.
    named = [int(year) for year in re.findall(r"\b(?:19|20)\d\d\b", show["title"])]
    told_apart_by = _TOLD_APART_BY.search(show["title"])
    dated = re.findall(r"\d{4}", told_apart_by[0]) if told_apart_by else []
    starts = sorted({int(year) for year in (show.get("year"), *dated) if year})

    patterns = []
    if starts:
        ended = show.get("status") == "ended" and show.get("lastAired")
        last = int(show["lastAired"][:4]) if ended else 2099
        years = sorted({*range(min(starts), last + 1), *starts, *named})
        # From 1930, as "1920 x 1080" is a size.
        patterns.append(
            rf"/{_START}(?!{'|'.join(map(str, years))})(?:19[3-9]|20\d)\d{_END}/i"
        )
    # Shows are streamed in more places than their own network, so a release
    # that says when this one started is let through.
    unless = f"(?!.*{_START}(?:{'|'.join(map(str, starts))}){_END})" if starts else ""
    services = {other.get("network") for other in namesakes} - {show.get("network")}
    patterns += [
        rf"/^{unless}.*{_START}(?:{tag}){_END}/i"
        for service, tag in SERVICE_TAGS.items()
        if service in services
    ]
    return patterns
