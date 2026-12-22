"""
tmdb.py

What TMDB adds to a title's detail page: cast, crew, trailer, the episodes of
a show the server hasn't got, and recommendations. Nothing else may use it.

Example:
    from app.services.tmdb import TmdbClient

    print(TmdbClient().show(81189)["name"])
"""

from __future__ import annotations

from typing import Any

import requests

from app.config import get_settings
from app.services.library import _KeyedCache

BASE_URL = "https://api.themoviedb.org/3"
STILL_URL = "https://image.tmdb.org/t/p/w300"
# So that one request has everything the page needs.
APPEND = "credits,videos,recommendations"
TTL_SECONDS = 86400
# How long to go without TMDB after a failure, or every page would wait for it.
RETRY_SECONDS = 60

tmdb_cache = _KeyedCache()


class TmdbError(Exception):
    """Raised when TMDB can't be asked, or has no such title."""


class TmdbClient:
    """Thin wrapper around the TMDB endpoints the detail page reads."""

    def __init__(self, timeout: float = 5.0) -> None:
        self.api_key = get_settings().TMDB_API_KEY
        self.timeout = timeout

    def movie(self, tmdb_id: int) -> dict[str, Any]:
        return self._get(f"/movie/{tmdb_id}", append_to_response=APPEND)

    def show(self, tvdb_id: int) -> dict[str, Any]:
        """A show by its TVDB id, which is what Sonarr knows it by."""
        found = self._get(f"/find/{tvdb_id}", external_source="tvdb_id")["tv_results"]
        if not found:
            raise TmdbError(f"TMDB has no show with TVDB id {tvdb_id}")
        return self._get(f"/tv/{found[0]['id']}", append_to_response=APPEND)

    def season(self, tvdb_id: int, number: int) -> dict[str, Any]:
        return self._get(f"/tv/{self.show(tvdb_id)['id']}/season/{number}")

    def tvdb_id(self, tmdb_id: int) -> int | None:
        return self._get(f"/tv/{tmdb_id}/external_ids").get("tvdb_id")

    def _get(self, path: str, **params: str) -> dict[str, Any]:
        """
        A path's JSON, asked for once a day.

        Raises:
            TmdbError: TMDB didn't answer, has nothing there, or no key is set.
        """
        if not self.api_key:
            raise TmdbError("No TMDB_API_KEY is set")
        cached = tmdb_cache.get(path)
        if cached is not None:
            return cached
        if tmdb_cache.get("down"):
            raise TmdbError("TMDB didn't answer a moment ago")

        headers = {}
        # A v4 token is a JWT and goes in a header; a v3 key goes in the query.
        if self.api_key.count(".") == 2:
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            params["api_key"] = self.api_key
        # The messages leave out the original error, whose URL has the key in it.
        try:
            response = requests.get(
                BASE_URL + path, params=params, headers=headers, timeout=self.timeout
            )
            if response.status_code == 404:
                raise TmdbError(f"TMDB has nothing at {path}")
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            # Any other refusal is about this path alone.
            if status is None or status == 429 or status >= 500:
                tmdb_cache.set("down", True, RETRY_SECONDS)
            reason = status or type(e).__name__
            raise TmdbError(f"TMDB couldn't be asked for {path}: {reason}") from None
        tmdb_cache.set(path, data, TTL_SECONDS)
        return data


def trailer_key(payload: dict[str, Any]) -> str | None:
    """The YouTube key of the best trailer: official ones first, then teasers."""
    videos = [
        v
        for v in (payload.get("videos") or {}).get("results") or []
        if v.get("site") == "YouTube" and v.get("key") and v.get("type") in ("Trailer", "Teaser")
    ]
    videos.sort(key=lambda v: (v["type"] != "Trailer", not v.get("official")))
    return videos[0]["key"] if videos else None
