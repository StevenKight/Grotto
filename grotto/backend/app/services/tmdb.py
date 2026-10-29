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

Responses are cached in-process for TMDB_DETAIL_TTL_SECONDS (24 h by default),
which is what keeps a detail page from spending a round trip on metadata that
changes a few times a year.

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

# Appended to the detail calls so one request carries everything the detail
# page needs. The two lists differ because TMDB names the same thing
# differently for movies and TV.
MOVIE_APPEND = "credits,videos,release_dates,external_ids,recommendations"
TV_APPEND = "credits,videos,content_ratings,external_ids,recommendations"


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

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET a TMDB path, serving from the cache when it's still warm."""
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
        await detail_cache.set(cache_key, data, self.ttl_seconds)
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
    return ANIMATION_GENRE_ID in genre_ids(payload) and payload.get("original_language") == "ja"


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


def external_ids(payload: dict[str, Any]) -> dict[str, Any]:
    """The external_ids block, or an empty dict when it wasn't appended."""
    return payload.get("external_ids") or {}
