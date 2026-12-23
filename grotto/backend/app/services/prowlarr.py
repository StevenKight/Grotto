"""
prowlarr.py

Asks Prowlarr what the indexers have for a search term, and reads which film
or show each release is.

An indexer lists releases ("The.Matrix.1999.1080p.BluRay.x264-GRP"), often
dozens for one title. ``release_name`` reads the name and year out of one, and
``ReleaseNames`` folds a search's releases into the distinct titles they are.

Example:
    from app.services.prowlarr import ReleaseNames

    search = ReleaseNames("2026", rank=lambda r: -r.popularity, categories=[CATEGORY_MOVIES])
    names = await search.first(24)
    print([n.name for n in names])
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

import requests

from app.config import get_settings
from app.db.models import NAMESPACE_MOVIE, NAMESPACE_TV
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# Newznab's category numbers: films, television, and anime inside television.
CATEGORY_MOVIES = 2000
CATEGORY_TV = 5000
CATEGORY_ANIME = 5070

# Releases to ask each indexer for at a time.
RELEASE_LIMIT = 100
# The most batches one search will ask for, however many titles are wanted.
MAX_BATCHES = 5


class ProwlarrError(Exception):
    """Raised when Prowlarr returns an error response."""


# What can go wrong reaching Prowlarr. ValueError is a missing API key.
PROWLARR_ERRORS = (ProwlarrError, requests.RequestException, ValueError)


class ProwlarrClient:
    """Thin wrapper around Prowlarr's search."""

    def __init__(self, timeout: float = 60.0) -> None:
        settings = get_settings()
        if not settings.PROWLARR_API_KEY:
            raise ValueError("Prowlarr API key is required (set PROWLARR_API_KEY in .env)")
        self.base_url = f"http://{settings.PROWLARR_HOST}:{settings.PROWLARR_PORT}/api/v1"
        self.headers = {"X-Api-Key": settings.PROWLARR_API_KEY}
        self.timeout = timeout

    def search(
        self, term: str, categories: list[int], limit: int, offset: int = 0
    ) -> list[dict[str, Any]]:
        """
        Releases matching a term, from every indexer.

        ``limit`` and ``offset`` apply to each indexer separately. Many can't
        page: they ignore the limit, and answer any later offset with nothing.
        """
        response = requests.get(
            f"{self.base_url}/search",
            params={
                "query": term,
                "type": "search",
                "categories": categories,
                "limit": limit,
                "offset": offset,
            },
            headers=self.headers,
            timeout=self.timeout,
        )
        if not response.ok:
            raise ProwlarrError(f"Prowlarr search failed: {response.status_code}")
        return response.json()


# ---------------------------------------------------------------------------
# Reading a release's name
# ---------------------------------------------------------------------------


@dataclass
class ReleaseName:
    """
    The film or show a release says it is.

    Attributes:
        external_id: Its TMDB or TVDB id, from the few indexers that give one.
        popularity: Peers on its busiest torrent, or grabs for usenet.
        unsure: It is only a show if an anime has this name.
    """

    namespace: str
    name: str
    year: int | None
    external_id: int | None = None
    popularity: int = 0
    unsure: bool = False


_LEADING_TAG = re.compile(r"^\s*(?:\[[^\]]*\]|www\.\S+\s+-)\s*", re.I)
# "DD5.1x264" is sound and a codec, not an episode.
_SEASON = re.compile(
    r"^(.+?)[\s._\-(\[]+(?:S\d{1,3}(?:[\s._-]?E\d+)*|Seasons?[\s._]*\d+|\d{1,2}x(?!26[45])\d{2,3})(?![a-z0-9])",
    re.I,
)
# "[Group] Frieren - 12 (1080p)", the way anime releases are named.
_ANIME_EPISODE = re.compile(r"^(.+?)\s+-\s+\d{1,4}(?:v\d)?(?![\w.])")
# "The Daily Show 2026.12.15", the way daily shows are.
_DAILY_EPISODE = re.compile(
    r"^(.+?)[\s._(\[-]+(?:19|20)\d{2}[\s._-](?:0[1-9]|1[0-2])[\s._-](?:0[1-9]|[12]\d|3[01])(?!\w)"
)
# Greedy, so the last year wins: "2001 A Space Odyssey 1968".
_YEAR = re.compile(r"^(.+)[\s._(\[]+((?:19|20)\d{2})(?![\dpx])", re.I)


# Longer than any real name. The patterns above take quadratic time on junk.
MAX_NAME_LENGTH = 300


@lru_cache(maxsize=65536)
def normal_name(name: str) -> str:
    """A name with everything two spellings of it could differ by removed."""
    name = re.sub(r"\s*\((?:19|20)\d{2}\)$", "", name).replace("&", "and")
    folded = unicodedata.normalize("NFKD", name.casefold())
    return "".join(c for c in folded if c.isalnum())


def release_name(release: dict[str, Any]) -> ReleaseName | None:
    """Which film or show a release is, or None if its title doesn't say."""
    text = _LEADING_TAG.sub("", (release.get("title") or "")[:MAX_NAME_LENGTH])
    categories = {c.get("id") for c in release.get("categories") or []}

    kinds = {c // 1000 * 1000 for c in categories if c}

    season = _SEASON.match(text)
    unsure = False
    if season is None and CATEGORY_TV in kinds:
        season = _DAILY_EPISODE.match(text)
        if season is None:
            season = _ANIME_EPISODE.match(text)
            # Few general indexers have the anime category to say it with.
            unsure = season is not None and CATEGORY_ANIME not in categories
    head = season[1] if season else text

    # Past next year it is part of the name: "Blade Runner 2049".
    dated = _YEAR.match(head + " ")
    while dated and int(dated[2]) > datetime.now(UTC).year + 1:
        dated = _YEAR.match(dated[1] + " ")
    if not season and not dated:
        return None

    name = re.sub(r"[\s._]+", " ", dated[1] if dated else head).strip(" -([")
    if not normal_name(name):
        return None

    # Anime films are filed under television too, so those go by the name alone.
    is_show = season or (
        CATEGORY_TV in kinds
        and CATEGORY_MOVIES not in kinds
        and CATEGORY_ANIME not in categories
    )
    namespace = NAMESPACE_TV if is_show else NAMESPACE_MOVIE
    peers = (release.get("seeders") or 0) + (release.get("leechers") or 0)
    return ReleaseName(
        namespace=namespace,
        name=name,
        year=int(dated[2]) if dated else None,
        external_id=release.get("tvdbId" if is_show else "tmdbId") or None,
        popularity=peers or release.get("grabs") or 0,
        unsure=unsure,
    )


# ---------------------------------------------------------------------------
# One search
# ---------------------------------------------------------------------------


class ReleaseNames:
    """The distinct titles one search term finds, fetched as they are needed."""

    def __init__(
        self,
        term: str,
        rank: Callable[[ReleaseName], Any],
        categories: list[int],
    ) -> None:
        self.term = term
        self._categories = categories
        self._rank = rank
        self._names: dict[tuple[str, str, int | None], ReleaseName] = {}
        self._batches = 0
        self._more = True

    async def first(self, count: int) -> list[ReleaseName]:
        """
        The first ``count`` titles, or all there are.

        Raises one of PROWLARR_ERRORS if Prowlarr can't be asked. Once it has
        found something a failure only ends the list early, until next time.
        """
        while self._more and len(self._names) <= count:
            try:
                await self._fetch()
            except PROWLARR_ERRORS as e:
                if not self._names:
                    raise
                logger.warning(f"No more results from Prowlarr: {e}")
                break
        return list(self._names.values())[:count]

    async def _fetch(self) -> None:
        releases = await asyncio.to_thread(
            lambda: ProwlarrClient().search(
                self.term,
                self._categories,
                RELEASE_LIMIT,
                self._batches * RELEASE_LIMIT,
            )
        )
        self._batches += 1

        # Only an indexer that filled its limit can have another batch.
        per_indexer: dict[int | None, int] = {}
        batch: dict[tuple[str, str, int | None], ReleaseName] = {}
        for release in releases:
            indexer = release.get("indexerId")
            per_indexer[indexer] = per_indexer.get(indexer, 0) + 1
            found = release_name(release)
            if found is None:
                continue
            key = (found.namespace, normal_name(found.name), found.year)
            known = batch.setdefault(key, found)
            known.popularity = max(known.popularity, found.popularity)
            known.external_id = known.external_id or found.external_id
            known.unsure = known.unsure and found.unsure

        self._more = self._batches < MAX_BATCHES and any(
            n >= RELEASE_LIMIT for n in per_indexer.values()
        )
        # Ranked within a batch only, so a later one never reorders what came before.
        for key, found in sorted(batch.items(), key=lambda kv: self._rank(kv[1])):
            self._names.setdefault(key, found)
