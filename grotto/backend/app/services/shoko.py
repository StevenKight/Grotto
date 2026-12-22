"""
shoko.py

The other titles an anime goes by, from Shoko's copy of AniDB's title list.

Fansub releases use a show's Japanese name ("Ore dake Level Up na Ken"), which
Sonarr often doesn't know. The list covers every anime, not only the ones on
the server.

Example:
    from app.services.shoko import ShokoClient

    print(ShokoClient().anime_titles("Sousou no Frieren"))
"""

from __future__ import annotations

import re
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


class ShokoError(Exception):
    """Raised when Shoko can't be asked."""


def _rank(title: dict[str, Any]) -> int:
    """Sorts first the title Sonarr is likeliest to know."""
    if title["Language"] == "en" and title.get("Type") == "Official":
        return 0
    return 1 if title.get("Type") == "Main" else 2


class ShokoClient:
    """Thin wrapper around Shoko's AniDB title search."""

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
        if not self.api_key:
            return []
        try:
            response = requests.get(
                f"{self.base_url}/Series/AniDB/Search",
                params={"query": name, "searchById": "false", "pageSize": 20},
                headers={"apikey": self.api_key},
                timeout=self.timeout,
            )
            response.raise_for_status()
            found = response.json()["List"]
        except (requests.RequestException, ValueError, KeyError) as e:
            raise ShokoError(f"Shoko search failed: {e}") from e

        for anime in found:
            # Short ones are initials, which many shows share.
            titles = [t for t in anime.get("Titles") or [] if t.get("Type") != "Short"]
            if normal_name(name) in {normal_name(t["Name"]) for t in titles}:
                titles.sort(key=_rank)
                names = [_SEASON_SUFFIX.sub("", t["Name"]) for t in titles]
                return list(dict.fromkeys(names))
        return []
