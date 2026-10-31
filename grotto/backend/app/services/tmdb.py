"""
tmdb.py

Client for TheMovieDB, which is Grotto's only source of metadata.

Sonarr and Radarr say whether a title is on the server; everything a user
reads - the title, art, overview, cast, trailers, genres, ratings - comes from
here. Nothing in this module knows about availability.

Connection settings (TMDB_API_KEY, TMDB_BASE_URL, TMDB_LANGUAGE, TMDB_REGION)
are read from the application settings (see app/config/config.py). The key may
be either a v3 API key or a v4 read access token; which one you pasted is
detected from its shape.

Responses are cached in-process: details for TMDB_DETAIL_TTL_SECONDS (24 h by
default), which keeps a detail page from spending a round trip on metadata that
changes a few times a year, and the discovery lists for
TMDB_LIST_TTL_SECONDS (1 h), which do change daily.

Example:
    from app.services.tmdb import TmdbClient

    async with TmdbClient() as tmdb:
        movie = await tmdb.get_movie(603)
        print(movie["title"], certification_of(movie, "movie"))
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.config import get_settings

# TMDB's genre id for Animation, in both the movie and TV lists.
ANIMATION_GENRE_ID = 16
# The original language that, with Animation, makes a title anime.
ANIME_LANGUAGE = "ja"

# Appended to the detail calls so one request carries everything the detail
# page needs. The two lists differ because TMDB names the same thing
# differently for movies and TV.
MOVIE_APPEND = "credits,videos,release_dates,external_ids,recommendations"
TV_APPEND = "credits,videos,content_ratings,external_ids,recommendations"

# Appended to the *summary* calls, which fill a cached title row rather than a
# detail page. Deliberately everything `titles` stores and nothing it doesn't:
# cast, trailers, and recommendations are the detail page's, and asking for
# them here would make a browse grid pay for data no card shows. Certifications
# and external ids are in, so a row hydrated from a summary is complete and a
# later refresh can never blank a column out.
SUMMARY_MOVIE_APPEND = "release_dates,external_ids"
SUMMARY_TV_APPEND = "content_ratings,external_ids"

# A person's own page is only ever read to list what they were in, so the
# credits come with it rather than as a second call.
PERSON_APPEND = "combined_credits"

# How TMDB's departments read on screen. TMDB names the department a person is
# best known for ("Acting"); the UI wants what they are ("Actor").
DEPARTMENT_ROLES = {
    "Acting": "Actor",
    "Directing": "Director",
    "Writing": "Writer",
    "Production": "Producer",
    "Sound": "Composer",
    "Camera": "Cinematographer",
    "Editing": "Editor",
    "Art": "Art department",
    "Visual Effects": "Visual effects",
    "Crew": "Crew",
}

# Discover's floors on vote count.
#
# TMDB's catalogue goes all the way down, and a discover call with no floor
# surfaces it: "A to Z" opens on titles whose names are single punctuation
# marks, and "highest rated" ranks a film with four votes above Casablanca.
# A quorum is what makes browsing TMDB mean anything. "Highest rated" needs a
# bigger one, because it is ranking *by* the number these votes produce.
DISCOVER_MIN_VOTES = 50
RATED_MIN_VOTES = 200


class TmdbError(Exception):
    """Raised when TMDB returns an error response or isn't configured."""


class TmdbNotFoundError(TmdbError):
    """Raised when TMDB has no title with the requested id."""


class _TTLCache:
    """
    A small in-process cache with a per-entry expiry.

    Detail responses are immutable for practical purposes and are read far
    more often than they change, so this saves most of the TMDB traffic a
    browse page would otherwise generate. It is deliberately process-local:
    the durable copy of what matters lives in the ``titles`` table.
    """

    def __init__(self) -> None:
        self._entries: dict[str, tuple[float, Any]] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= time.monotonic():
                del self._entries[key]
                return None
            return value

    async def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        async with self._lock:
            self._entries[key] = (time.monotonic() + ttl_seconds, value)

    def clear(self) -> None:
        self._entries.clear()


# Shared by every client instance, so a request that builds a client per call
# still benefits from what the last one fetched. Tests clear it between cases.
detail_cache = _TTLCache()


class TmdbClient:
    """Async client for the TMDB endpoints the UI reads."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        language: str | None = None,
        region: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.TMDB_API_KEY
        if not self.api_key:
            raise TmdbError("TMDB API key is required (set TMDB_API_KEY in .env)")
        self.base_url = (base_url or settings.TMDB_BASE_URL).rstrip("/")
        self.language = language or settings.TMDB_LANGUAGE
        self.region = region or settings.TMDB_REGION
        self.ttl_seconds = settings.TMDB_DETAIL_TTL_SECONDS
        self.list_ttl_seconds = settings.TMDB_LIST_TTL_SECONDS
        self.search_ttl_seconds = settings.TMDB_SEARCH_TTL_SECONDS
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def _uses_bearer_token(self) -> bool:
        """
        True when the configured key is a v4 read access token.

        v4 tokens are JWTs and go in an Authorization header; v3 keys are
        32-character hex strings and go in the query string. Accepting either
        means nobody has to work out which one TMDB handed them.
        """
        return self.api_key.count(".") == 2

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._uses_bearer_token:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def __aenter__(self) -> TmdbClient:
        self._client = httpx.AsyncClient(
            base_url=self.base_url, headers=self._headers(), timeout=self.timeout
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    async def _get(self, path: str, *, ttl: int | None = None, **params: Any) -> dict[str, Any]:
        """
        GET a TMDB path, serving from the cache when it's still warm.

        Args:
            ttl: How long to keep the response. Defaults to the detail TTL;
                the discovery lists pass the shorter list TTL.
        """
        params = {"language": self.language, **params}
        if not self._uses_bearer_token:
            params["api_key"] = self.api_key

        cache_key = f"{path}?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        cached = await detail_cache.get(cache_key)
        if cached is not None:
            return cached

        client = self._client
        # Allow use without the context manager; one-off calls shouldn't have
        # to care about the connection pool.
        owned = client is None
        if client is None:
            client = httpx.AsyncClient(
                base_url=self.base_url, headers=self._headers(), timeout=self.timeout
            )
        try:
            response = await client.get(path, params=params)
        except httpx.HTTPError as e:
            raise TmdbError(f"TMDB request failed: GET {path} -> {e}") from e
        finally:
            if owned:
                await client.aclose()

        if response.status_code == 404:
            raise TmdbNotFoundError(f"TMDB has nothing at {path}")
        if response.is_error:
            raise TmdbError(
                f"TMDB request failed: GET {path} -> {response.status_code} {response.text}"
            )

        data = response.json()
        await detail_cache.set(cache_key, data, self.ttl_seconds if ttl is None else ttl)
        return data

    # ------------------------------------------------------------------
    # Details
    # ------------------------------------------------------------------

    async def get_movie(self, tmdb_id: int) -> dict[str, Any]:
        """Full movie details, with credits, videos, certifications, and ids."""
        return await self._get(f"/movie/{tmdb_id}", append_to_response=MOVIE_APPEND)

    async def get_show(self, tmdb_id: int) -> dict[str, Any]:
        """Full TV details, with credits, videos, content ratings, and ids."""
        return await self._get(f"/tv/{tmdb_id}", append_to_response=TV_APPEND)

    async def get_season(self, tmdb_id: int, season_number: int) -> dict[str, Any]:
        """One season's episode list, with names, stills, runtimes, and air dates."""
        return await self._get(f"/tv/{tmdb_id}/season/{season_number}")

    async def get_person(self, tmdb_id: int) -> dict[str, Any]:
        """One person, with every title they are credited on."""
        return await self._get(f"/person/{tmdb_id}", append_to_response=PERSON_APPEND)

    async def get_movie_summary(self, tmdb_id: int) -> dict[str, Any]:
        """
        Everything a cached title row holds for a movie, and nothing more.

        What the browse surfaces hydrate a card from. A grid of fifty titles
        shouldn't be downloading fifty cast lists.
        """
        return await self._get(f"/movie/{tmdb_id}", append_to_response=SUMMARY_MOVIE_APPEND)

    async def get_show_summary(self, tmdb_id: int) -> dict[str, Any]:
        """The same, for a series. Also carries `number_of_seasons`."""
        return await self._get(f"/tv/{tmdb_id}", append_to_response=SUMMARY_TV_APPEND)

    # ------------------------------------------------------------------
    # Discovery lists
    #
    # Everything here is cached for the list TTL rather than the detail one.
    # They are what Home and the category pages are built out of, so they're
    # read on nearly every page load and they do go stale.
    # ------------------------------------------------------------------

    async def trending(self, media_type: str = "all", window: str = "week") -> list[dict[str, Any]]:
        """
        TMDB's trending list.

        Args:
            media_type: "all", "movie", or "tv". "all" also returns people,
                which callers drop.
            window: "day" or "week".

        Returns:
            Raw list entries, in TMDB's order.
        """
        data = await self._get(
            f"/trending/{media_type}/{window}", ttl=self.list_ttl_seconds
        )
        return data.get("results") or []

    async def search_multi(self, query: str, page: int = 1) -> list[dict[str, Any]]:
        """
        One page of TMDB's mixed search: movies, series, and people together.

        Cached for the search TTL (10 minutes), which is short because a
        search is typed rather than linked to - somebody refining a query
        re-reads the same prefixes, and tomorrow's catalogue is different.

        Args:
            query: What the user typed. Sent as-is; TMDB does the matching.
            page: TMDB's 1-based page number. Pages hold 20 entries.

        Returns:
            Raw entries in TMDB's relevance order, each carrying a
            ``media_type`` of "movie", "tv", or "person".
        """
        data = await self._get(
            "/search/multi",
            ttl=self.search_ttl_seconds,
            query=query,
            page=page,
            include_adult=False,
        )
        return data.get("results") or []

    async def discover(
        self, namespace: str, page: int = 1, **params: Any
    ) -> tuple[list[dict[str, Any]], int]:
        """
        One page of TMDB discover.

        Args:
            namespace: "movie" or "tv".
            page: TMDB's 1-based page number. Pages hold 20 entries.
            **params: Discover filters, e.g. ``sort_by``, ``with_genres``.

        Returns:
            The page's entries, and how many pages TMDB says there are.
        """
        path = "/discover/movie" if namespace == "movie" else "/discover/tv"
        data = await self._get(path, ttl=self.list_ttl_seconds, page=page, **params)
        return (data.get("results") or []), (data.get("total_pages") or 0)

    async def genres(self, namespace: str) -> dict[int, str]:
        """
        TMDB's genre list for a namespace, as id -> name.

        List entries carry genre *ids* while detail payloads carry names, so
        anything built from a list needs this to put a genre on a card.
        """
        path = "/genre/movie/list" if namespace == "movie" else "/genre/tv/list"
        data = await self._get(path, ttl=self.list_ttl_seconds)
        return {g["id"]: g["name"] for g in data.get("genres") or [] if g.get("id")}


# ---------------------------------------------------------------------------
# Reading a TMDB payload
#
# Pure functions, so the mapping from TMDB's shape to Grotto's is testable
# without a client and reusable by every slice that touches a TMDB payload.
# ---------------------------------------------------------------------------


def genre_names(payload: dict[str, Any]) -> list[str]:
    """Genre names in TMDB's order."""
    return [g["name"] for g in payload.get("genres") or [] if g.get("name")]


def genre_ids(payload: dict[str, Any]) -> set[int]:
    """Genre ids, from either a detail payload or a list entry."""
    ids = {g["id"] for g in payload.get("genres") or [] if g.get("id") is not None}
    ids.update(payload.get("genre_ids") or [])
    return ids


def is_anime(payload: dict[str, Any], sonarr_series_type: str | None = None) -> bool:
    """
    Whether a title should be filed under anime rather than shows or movies.

    The TMDB rule is Animation with Japanese as the original language, which
    catches the overwhelming majority. Sonarr's own series type wins when it
    is set, because someone chose it by hand for the cases TMDB gets wrong.
    """
    if sonarr_series_type and sonarr_series_type.lower() == "anime":
        return True
    return (
        ANIMATION_GENRE_ID in genre_ids(payload)
        and payload.get("original_language") == ANIME_LANGUAGE
    )


def genre_names_from_ids(payload: dict[str, Any], genre_map: dict[int, str]) -> list[str]:
    """
    Genre names for a *list* entry, which only carries ids.

    Falls back to the names a detail payload would have, so one call site can
    take either shape.
    """
    names = genre_names(payload)
    if names:
        return names
    return [genre_map[i] for i in payload.get("genre_ids") or [] if i in genre_map]


def list_entry_namespace(entry: dict[str, Any]) -> str:
    """
    Which TMDB namespace a list entry belongs to.

    ``media_type`` is only set on mixed lists (trending/all, search/multi).
    Everywhere else the shape gives it away: TV has a ``name``, movies have a
    ``title``.
    """
    media_type = entry.get("media_type")
    if media_type in ("movie", "tv"):
        return media_type
    return "tv" if entry.get("name") else "movie"


def title_of(payload: dict[str, Any]) -> str:
    """Display title. TMDB calls it `title` for movies and `name` for TV."""
    return payload.get("title") or payload.get("name") or ""


def year_of(payload: dict[str, Any]) -> int | None:
    """Release or first-air year, or None when TMDB has no date yet."""
    raw = payload.get("release_date") or payload.get("first_air_date") or ""
    if len(raw) < 4 or not raw[:4].isdigit():
        return None
    return int(raw[:4])


def runtime_of(payload: dict[str, Any]) -> int | None:
    """
    Runtime in minutes.

    Movies report one number; TV reports a list of typical episode runtimes,
    of which the first is the usual one.
    """
    if payload.get("runtime") is not None:
        return payload["runtime"]
    runtimes = payload.get("episode_run_time") or []
    return runtimes[0] if runtimes else None


def certification_of(payload: dict[str, Any], kind: str, region: str = "US") -> str | None:
    """
    The age rating for a region, e.g. "R" or "TV-14".

    TMDB files these under different keys for movies and TV, and returns every
    country's; this picks out the one the server is configured for.
    """
    if kind == "movie":
        for entry in (payload.get("release_dates") or {}).get("results") or []:
            if entry.get("iso_3166_1") != region:
                continue
            for release in entry.get("release_dates") or []:
                if release.get("certification"):
                    return release["certification"]
        return None

    for entry in (payload.get("content_ratings") or {}).get("results") or []:
        if entry.get("iso_3166_1") == region and entry.get("rating"):
            return entry["rating"]
    return None


def trailer_key(payload: dict[str, Any]) -> str | None:
    """
    The YouTube key of the best trailer, or None.

    Official trailers beat unofficial ones, trailers beat teasers, and
    anything that isn't on YouTube is ignored because the player embeds
    youtube-nocookie.
    """
    candidates = [
        v
        for v in (payload.get("videos") or {}).get("results") or []
        if v.get("site") == "YouTube" and v.get("key")
    ]
    if not candidates:
        return None

    def rank(video: dict[str, Any]) -> tuple[int, int]:
        type_rank = {"Trailer": 0, "Teaser": 1}.get(video.get("type"), 2)
        return (type_rank, 0 if video.get("official") else 1)

    return min(candidates, key=rank)["key"]


def person_role(payload: dict[str, Any]) -> str:
    """
    What a person is, in one word: "Actor", "Director", "Writer".

    TMDB answers a different question - which department they are best known
    for - so anything it doesn't name falls back to "Actor", which is what the
    overwhelming majority of searched-for people are.
    """
    department = payload.get("known_for_department") or ""
    return DEPARTMENT_ROLES.get(department, department or "Actor")


def external_ids(payload: dict[str, Any]) -> dict[str, Any]:
    """The external_ids block, or an empty dict when it wasn't appended."""
    return payload.get("external_ids") or {}
