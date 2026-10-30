"""
library.py

One read of the whole Sonarr and Radarr library, shared by everything that
needs more than one title's availability at a time.

The detail page can afford to resolve a title exactly: one lookup by TMDB id
into Radarr, or by TVDB id into Sonarr. A browse grid can't - fifty cards
would mean fifty lookups - so the browse surfaces read both libraries once and
answer every card from that snapshot. The snapshot is also where "what is on
this server" comes from: the New on Grotto rows, the Coming soon row, the top
genres, and the availability chips are all views over these entries.

Nothing here reads metadata from Sonarr or Radarr. TMDB is the only metadata
source, so an entry carries ids, availability, and the date the server got it,
and the title/year only as a way to recognise the same title in TMDB.

The snapshot is cached in-process for LIBRARY_TTL_SECONDS. It is deliberately
process-local and deliberately not a background job: nothing is read unless
somebody is looking at a page.

Example:
    from app.services.library import ServerLibrary

    library = ServerLibrary()
    snapshot = await library.snapshot()
    print(len(snapshot.entries), "titles on the server")
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from requests import RequestException

from app.config import get_settings
from app.db.models import NAMESPACE_MOVIE, NAMESPACE_TV
from app.services.availability import (
    AvailabilitySnapshot,
    AvailabilityStatus,
    resolve_movie,
    resolve_series,
)
from app.services.radarr import MovieResult, RadarrClient, RadarrError
from app.services.sonarr import SeriesResult, SonarrClient, SonarrError

# Everything that can go wrong reaching Sonarr or Radarr: their own errors, a
# connection that never opened, and a client that was never configured with a
# key. None of them should take a page down - the metadata is still worth
# showing, and the titles just read as not on the server.
BACKEND_ERRORS = (SonarrError, RadarrError, RequestException, ValueError)


@dataclass
class LibraryEntry:
    """
    One title the server actually has, or is trying to get.

    Attributes:
        namespace: "movie" or "tv" - which TMDB endpoint the id belongs to.
        tmdb_id: TMDB's id, or None. Radarr always stores one; Sonarr only
            does on recent versions, and an entry without one can't be matched
            to TMDB metadata at all, so the browse surfaces skip it.
        tvdb_id: TheTVDB id, for series.
        title: Sonarr/Radarr's title. Used to recognise the title and never
            shown - everything on screen is TMDB's.
        year: Likewise.
        added_at: When Sonarr/Radarr took the title on. This is what
            "New on Grotto" and the Recently added sort order by.
        series_type: Sonarr's own series type ("anime", "standard", "daily").
            Overrides the TMDB anime rule, because somebody set it by hand.
        snapshot: Availability, resolved from the library record alone.
    """

    namespace: str
    tmdb_id: int | None
    tvdb_id: int | None
    title: str
    year: int | None
    added_at: datetime | None
    series_type: str | None
    snapshot: AvailabilitySnapshot

    @property
    def is_on_server(self) -> bool:
        """True when at least one file exists."""
        return self.snapshot.is_on_server

    @property
    def is_coming_soon(self) -> bool:
        """True when the server is actively trying to get this."""
        return self.snapshot.status in (
            AvailabilityStatus.DOWNLOADING,
            AvailabilityStatus.REQUESTED,
            AvailabilityStatus.SEARCHING,
        )


@dataclass
class LibrarySnapshot:
    """
    The Sonarr and Radarr libraries at one moment, indexed for lookups.

    ``entries`` is the list the browse surfaces walk. The dicts answer "where
    does this one TMDB title stand", which is what the detail page's
    recommendations need.

    Movies index cleanly: Radarr stores the TMDB id. Sonarr is keyed by TVDB
    id, and only newer versions carry a tmdbId as well, so shows fall back to
    matching on title and year. That fallback can miss a remake sharing a
    title and year with its original, which is the right trade for a row of
    suggestions: a wrong badge on a recommendation is recoverable, and opening
    the title resolves it exactly.
    """

    entries: list[LibraryEntry] = field(default_factory=list)
    movies_by_tmdb: dict[int, MovieResult] = field(default_factory=dict)
    series_by_tmdb: dict[int, SeriesResult] = field(default_factory=dict)
    series_by_title_year: dict[tuple[str, int | None], SeriesResult] = field(
        default_factory=dict
    )

    def entries_for_namespace(self, namespace: str) -> list[LibraryEntry]:
        """Entries in one TMDB namespace that can be matched to TMDB at all."""
        return [
            e for e in self.entries if e.namespace == namespace and e.tmdb_id is not None
        ]

    def tmdb_ids(self, namespace: str) -> set[int]:
        """The TMDB ids the server holds in one namespace."""
        return {
            e.tmdb_id
            for e in self.entries
            if e.namespace == namespace and e.tmdb_id is not None
        }

    def snapshot_for(
        self, namespace: str, tmdb_id: int, title: str, year: int | None
    ) -> AvailabilitySnapshot:
        """Best-effort availability for a title we only know from TMDB."""
        if namespace == NAMESPACE_MOVIE:
            return resolve_movie(self.movies_by_tmdb.get(tmdb_id))

        series = self.series_by_tmdb.get(tmdb_id) or self.series_by_title_year.get(
            (title.casefold(), year)
        )
        if series is None:
            # Without a TVDB id we can't tell "not added yet" from "can't be
            # added", and claiming the second would hide a Request button
            # that works. Missing is the safe answer.
            return AvailabilitySnapshot(status=AvailabilityStatus.MISSING)
        return resolve_series(series, tvdb_id=series.tvdb_id)


def build_snapshot(sonarr: SonarrClient, radarr: RadarrClient) -> LibrarySnapshot:
    """
    Read both libraries and index them. Synchronous: the clients are.

    A library that can't be reached shouldn't take the page down with it. The
    titles it would have matched fall through to "not on server", which offers
    a Request button rather than a wrong badge.
    """
    snapshot = LibrarySnapshot()

    try:
        for movie in radarr.get_library_movies():
            snapshot.movies_by_tmdb[movie.tmdb_id] = movie
            snapshot.entries.append(
                LibraryEntry(
                    namespace=NAMESPACE_MOVIE,
                    tmdb_id=movie.tmdb_id,
                    tvdb_id=None,
                    title=movie.title,
                    year=movie.year,
                    added_at=_parse_added(movie.raw.get("added")),
                    series_type=None,
                    snapshot=resolve_movie(movie),
                )
            )
    except BACKEND_ERRORS:
        pass

    try:
        for series in sonarr.get_library_series():
            tmdb_id = series.raw.get("tmdbId") or None
            if tmdb_id:
                snapshot.series_by_tmdb[tmdb_id] = series
            snapshot.series_by_title_year[(series.title.casefold(), series.year)] = series
            snapshot.entries.append(
                LibraryEntry(
                    namespace=NAMESPACE_TV,
                    tmdb_id=tmdb_id,
                    tvdb_id=series.tvdb_id,
                    title=series.title,
                    year=series.year,
                    added_at=_parse_added(series.raw.get("added")),
                    series_type=series.raw.get("seriesType"),
                    snapshot=resolve_series(series, tvdb_id=series.tvdb_id),
                )
            )
    except BACKEND_ERRORS:
        pass

    return snapshot


def _parse_added(raw: Any) -> datetime | None:
    """
    Sonarr and Radarr report `added` as an ISO timestamp, usually with a Z.

    Returned naive in UTC, like every other datetime Grotto stores, so
    comparisons don't mix aware and naive values.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(UTC).replace(tzinfo=None)


class _SnapshotCache:
    """
    Holds one library snapshot, with an expiry and a lock.

    The lock matters more than the expiry: a page load fires several browse
    requests at once, and without it each would start its own library read.
    The first one through does the work and the rest wait for it.
    """

    def __init__(self) -> None:
        self._expires_at = 0.0
        self._value: LibrarySnapshot | None = None
        self._lock = asyncio.Lock()

    async def get(self, build, ttl_seconds: int) -> LibrarySnapshot:
        async with self._lock:
            if self._value is not None and self._expires_at > time.monotonic():
                return self._value
            value = await build()
            self._value = value
            self._expires_at = time.monotonic() + ttl_seconds
            return value

    def clear(self) -> None:
        self._value = None
        self._expires_at = 0.0


# Shared across requests, and cleared between tests.
snapshot_cache = _SnapshotCache()


class ServerLibrary:
    """Reads the Sonarr and Radarr libraries, once per TTL."""

    def __init__(
        self,
        sonarr: SonarrClient | None = None,
        radarr: RadarrClient | None = None,
    ) -> None:
        self._sonarr = sonarr
        self._radarr = radarr
        self.ttl_seconds = get_settings().LIBRARY_TTL_SECONDS

    @property
    def sonarr(self) -> SonarrClient:
        if self._sonarr is None:
            self._sonarr = SonarrClient()
        return self._sonarr

    @property
    def radarr(self) -> RadarrClient:
        if self._radarr is None:
            self._radarr = RadarrClient()
        return self._radarr

    async def snapshot(self) -> LibrarySnapshot:
        """The current snapshot, reading the libraries only if it has aged out."""
        return await snapshot_cache.get(self._build, self.ttl_seconds)

    async def _build(self) -> LibrarySnapshot:
        """
        Read both libraries off the event loop.

        Both clients are synchronous, so this hands them to a worker thread
        rather than blocking everything else the server is serving.
        """

        def _read() -> LibrarySnapshot:
            return build_snapshot(self.sonarr, self.radarr)

        try:
            return await asyncio.to_thread(_read)
        except BACKEND_ERRORS:
            return LibrarySnapshot()
