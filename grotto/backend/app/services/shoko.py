"""
shoko.py

What AniDB knows about an anime, through Shoko: the other titles it goes by,
and its details.

Fansub releases use a show's Japanese name ("Ore dake Level Up na Ken"), which
Sonarr often doesn't know. The list covers every anime, not only the ones on
the server.

Example:
    from app.services.shoko import ShokoClient

    print(ShokoClient().anime_titles("Sousou no Frieren"))
"""

from __future__ import annotations

import re
import time
from collections import deque
from typing import Any

import requests

from app.config import get_settings
from app.services.prowlarr import normal_name

# AniDB lists each season as its own anime, and Sonarr has one show for all.
_SEASON_SUFFIX = re.compile(
    r"[\s:-]+(?:(?:\d+(?:st|nd|rd|th)|second|third|fourth|final) season"
    r"|(?:season|part) \d+|II|III|IV|V|VI)$",
    re.I,
)


# How many anime of one name to read when looking for the right year.
MAX_CANDIDATES = 3
DOWNLOAD_TIMEOUT_SECONDS = 30
# AniDB bans whoever asks for much, and Shoko needs it to recognize new files.
# shortcut: counted since the last restart and for all users together, count per user if one uses them up
MAX_DOWNLOADS_A_DAY = 100
# When each download of the last day was, oldest first.
_downloads: deque[float] = deque()


class ShokoError(Exception):
    """Raised when Shoko can't be asked."""


def _rank(title: dict[str, Any]) -> int:
    """Sorts first the title Sonarr is likeliest to know."""
    if title["Language"] == "en" and title.get("Type") == "Official":
        return 0
    return 1 if title.get("Type") == "Main" else 2


def _count_download() -> None:
    """Raises ShokoError if AniDB has been asked for enough today."""
    now = time.monotonic()
    while _downloads and _downloads[0] < now - 86400:
        _downloads.popleft()
    if len(_downloads) >= MAX_DOWNLOADS_A_DAY:
        raise ShokoError("AniDB has been asked for enough today")
    _downloads.append(now)


class ShokoClient:
    """Thin wrapper around the parts of Shoko's API that read AniDB."""

    def __init__(self, timeout: float = 10.0) -> None:
        settings = get_settings()
        self.base_url = f"http://{settings.SHOKO_HOST}:{settings.SHOKO_PORT}/api/v3"
        self.api_key = settings.SHOKO_API_KEY
        self.timeout = timeout

    def anime_titles(self, name: str) -> list[str]:
        """
        Every title of the anime with this exact name, without their season:
        the official English one first, then the main one. Empty if no anime
        has the name, or no key is set.

        Raises:
            ShokoError: Shoko didn't answer.
        """
        found = self._named(name, {normal_name(name)})
        if not found:
            return []
        titles = sorted(_titles(found[0]), key=_rank)
        return list(dict.fromkeys(_SEASON_SUFFIX.sub("", t["Name"]) for t in titles))

    def anime_details(
        self, name: str, aliases: list[str], year: int | None, is_film: bool
    ) -> dict[str, Any] | None:
        """
        AniDB's record of an anime, or None if it has none by this name, of
        this year. A series is matched to its first season.

        Shoko downloads a record the first time it is asked for, which can
        take several seconds, and keeps it.

        Raises:
            ShokoError: Shoko didn't answer, or AniDB won't answer it.
        """
        names = {normal_name(n) for n in (name, *aliases)}
        candidates = [a for a in self._named(name, names) if _could_be(a, year, is_film)]
        # A remake shares its name with the original, and only the full record
        # is sure to have the year.
        for candidate in candidates[:MAX_CANDIDATES]:
            path = f"/Series/AniDB/{candidate['ID']}"
            anime = self._call("GET", path)
            if anime is None:
                _count_download()
                # Without a series entry, or it would join the user's collection.
                self._call(
                    "POST",
                    f"{path}/Refresh",
                    {
                        "immediate": "true",
                        "createSeriesEntry": "false",
                        "skipTmdbUpdate": "true",
                    },
                    timeout=DOWNLOAD_TIMEOUT_SECONDS,
                )
                anime = self._call("GET", path)
                if anime is None:
                    raise ShokoError(f"AniDB has no answer for anime {candidate['ID']}")
            if _could_be(anime, year, is_film):
                return anime
        return None

    def cast(self, series_id: int) -> list[dict[str, Any]]:
        """The voice cast of a series in Shoko's collection."""
        return self._call("GET", f"/Series/{series_id}/Cast", {"roleType": "Actor"}) or []

    def _named(self, query: str, names: set[str]) -> list[dict[str, Any]]:
        """The anime that have one of these names, which are normalized."""
        if not self.api_key:
            return []
        found = self._call(
            "GET",
            "/Series/AniDB/Search",
            {"query": query, "searchById": "false", "pageSize": 20},
        )
        return [
            anime
            for anime in (found or {}).get("List") or []
            if names & {normal_name(t["Name"]) for t in _titles(anime)}
        ]

    def _call(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """The answer's JSON, or None for a 404."""
        try:
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                params=params,
                headers={"apikey": self.api_key},
                timeout=timeout or self.timeout,
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as e:
            raise ShokoError(f"Shoko couldn't be asked: {e}") from e


def _titles(anime: dict[str, Any]) -> list[dict[str, Any]]:
    """An anime's titles but the short ones: initials, which many shows share."""
    return [t for t in anime.get("Titles") or [] if t.get("Type") != "Short"]


def _could_be(anime: dict[str, Any], year: int | None, is_film: bool) -> bool:
    """Whether what is known of an anime fits. Search results often lack these."""
    kind = anime.get("Type") or "Unknown"
    if kind != "Unknown" and (kind == "Movie") != is_film:
        return False
    aired = (anime.get("AirDate") or "")[:4]
    return not (year and aired) or abs(int(aired) - year) <= 1
