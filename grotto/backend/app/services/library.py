"""
library.py

What Sonarr and Radarr hold: every title, its details, and where it stands.

This is Grotto's only source of titles, and it is kept in memory rather than
in the database. Both libraries are read in one go and every card, page and
badge is answered from that snapshot, because a grid of fifty cards can't cost
fifty lookups. A title in neither library is looked up by id through
whichever of the two would hold it.

Nothing is read unless somebody is looking at a page. If Sonarr or Radarr
stops answering, the last good copy of its half keeps being served.

Example:
    from app.services.library import ServerLibrary

    library = ServerLibrary()
    snapshot = await library.snapshot()
    print(len(snapshot.entries), "titles in Sonarr and Radarr")
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cached_property
from typing import Any
from weakref import WeakValueDictionary

from requests import RequestException

from app.config import get_settings
from app.db.models import (
    KIND_ANIME,
    KIND_MOVIE,
    KIND_SHOW,
    NAMESPACE_MOVIE,
    NAMESPACE_TV,
    REQUEST_PENDING,
    ListItem,
    Request,
)
from app.services.availability import (
    AvailabilitySnapshot,
    AvailabilityStatus,
    parse_timestamp,
    resolve_movie,
    resolve_series,
)
from app.services.prowlarr import ReleaseName, normal_name
from app.services.radarr import (
    MovieResult,
    MovieSearchResult,
    RadarrClient,
    RadarrError,
)
from app.services.shoko import ShokoClient, ShokoError
from app.services.sonarr import (
    SeriesResult,
    SeriesSearchResult,
    SonarrClient,
    SonarrError,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# Everything that can go wrong reaching Sonarr or Radarr: their own errors, a
# connection that never opened, and a client that was never configured with a
# key.
BACKEND_ERRORS = (SonarrError, RadarrError, RequestException, ValueError)

# How long a snapshot missing one library is kept. Short, so titles come back
# soon after Sonarr or Radarr does.
PARTIAL_TTL_SECONDS = 30
# The oldest copy a page is shown while a new one is read. Past this it waits.
MAX_STALE_SECONDS = 1800

# How long a failed episode read is kept, so everyone waiting for it doesn't try
# again one after another.
FAILED_READ_TTL_SECONDS = 5

# How long a release name stays matched to its title, or to nothing.
RELEASE_MATCH_TTL_SECONDS = 86400
# How long a page waits for the details of saved titles in neither library, how
# long those are kept, and how long until a failed lookup is tried again.
SAVED_WAIT_SECONDS = 5
SAVED_TTL_SECONDS = 86400
SAVED_RETRY_SECONDS = 600
# How many lookups or episode reads one page makes at once. Sonarr can take
# seconds over each.
LOOKUPS_AT_ONCE = 10
# How many all pages together make, which leaves threads for playback.
_reading = asyncio.Semaphore(40)

# One lock for each thing being made, gone once nobody holds or awaits it.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def lock_for(name: str) -> asyncio.Lock:
    """The lock everyone making the same thing shares, so it is made once."""
    return _locks.setdefault(name, asyncio.Lock())


# A title's identity: its namespace and its id there (TMDB for films, TVDB for
# series).
TitleKey = tuple[str, int]


class TitleNotFoundError(Exception):
    """Raised when neither Sonarr nor Radarr knows a title."""


class LibraryUnavailableError(Exception):
    """Raised when a title can't be looked up because the app that would know is down."""


@dataclass
class Title:
    """One film or series, as Radarr or Sonarr describes it."""

    namespace: str
    external_id: int
    kind: str
    title: str
    year: int | None = None
    imdb_id: str | None = None
    poster_path: str | None = None
    backdrop_path: str | None = None
    genres: list[str] = field(default_factory=list)
    rating: float | None = None
    certification: str | None = None
    runtime: int | None = None
    overview: str | None = None
    season_count: int | None = None
    # Its other names, which is what a release may be called.
    aliases: list[str] = field(default_factory=list)

    @property
    def key(self) -> TitleKey:
        return self.namespace, self.external_id

    @property
    def title_id(self) -> str:
        """The id the API uses, e.g. "movie-603" or "tv-81189"."""
        return f"{self.namespace}-{self.external_id}"

    @property
    def is_series(self) -> bool:
        """True when this title lives in Sonarr rather than Radarr."""
        return self.namespace == NAMESPACE_TV


def title_from_movie(movie: MovieResult | MovieSearchResult) -> Title:
    """Radarr has no anime flag, so a Japanese animated film counts as one."""
    language = (movie.raw.get("originalLanguage") or {}).get("name")
    is_anime = language == "Japanese" and "Animation" in movie.genres
    return Title(
        namespace=NAMESPACE_MOVIE,
        external_id=movie.tmdb_id,
        kind=KIND_ANIME if is_anime else KIND_MOVIE,
        **_shared_fields(movie),
    )


def title_from_series(series: SeriesResult | SeriesSearchResult) -> Title:
    """The genre covers shows not in Sonarr yet, which are always "standard"."""
    is_anime = series.raw.get("seriesType") == "anime" or "Anime" in series.genres
    return Title(
        namespace=NAMESPACE_TV,
        external_id=series.tvdb_id,
        kind=KIND_ANIME if is_anime else KIND_SHOW,
        season_count=(series.raw.get("statistics") or {}).get("seasonCount"),
        **_shared_fields(series),
    )


def _shared_fields(
    record: MovieResult | MovieSearchResult | SeriesResult | SeriesSearchResult,
) -> dict[str, Any]:
    return {
        "title": record.title,
        "year": record.year or None,
        "imdb_id": record.raw.get("imdbId"),
        "poster_path": record.poster_url,
        "backdrop_path": record.fanart_url,
        "genres": record.genres,
        "rating": record.rating,
        "certification": record.raw.get("certification"),
        "runtime": record.runtime or None,
        "overview": record.overview,
        "aliases": [
            name
            for name in (
                record.raw.get("originalTitle"),
                *(a.get("title") for a in record.raw.get("alternateTitles") or []),
            )
            if name
        ],
    }


@dataclass
class LibraryEntry:
    """
    One title the server has, or is trying to get.

    Attributes:
        title: Its details.
        added_at: When Sonarr/Radarr took the title on. What "New on Grotto"
            and the Recently added sort order by.
        snapshot: Availability, from the library record alone. For a series
            that leaves out what only its episodes say: see
            ServerLibrary.with_episodes.
        series: The Sonarr record, for a series.
    """

    title: Title
    added_at: datetime | None
    snapshot: AvailabilitySnapshot
    series: SeriesResult | None = None


@dataclass
class LibrarySnapshot:
    """The Sonarr and Radarr libraries at one moment."""

    entries: dict[TitleKey, LibraryEntry] = field(default_factory=dict)
    # Whether each library answered. Anything concluding that a title is
    # *gone* has to tell "not there" from "couldn't ask".
    # See AvailabilitySnapshot.reachable.
    radarr_read: bool = False
    sonarr_read: bool = False
    # When the libraries were read. An absence older than the add that would
    # have ended it means nothing; see RequestService.reconcile.
    built_at: float = field(default_factory=time.monotonic)

    @property
    def age_seconds(self) -> float:
        """How long ago the libraries were read."""
        return max(0.0, time.monotonic() - self.built_at)

    def was_read(self, namespace: str) -> bool:
        return self.radarr_read if namespace == NAMESPACE_MOVIE else self.sonarr_read

    def availability(self, key: TitleKey) -> AvailabilitySnapshot:
        """Where one title stands, whether or not either library has it."""
        entry = self.entries.get(key)
        snapshot = (
            entry.snapshot
            if entry
            else AvailabilitySnapshot(status=AvailabilityStatus.MISSING)
        )
        return replace(snapshot, reachable=self.was_read(key[0]))

    @cached_property
    def _by_name(self) -> dict[tuple[str, str], list[Title]]:
        """Titles by namespace and each name they go by."""
        found: dict[tuple[str, str], list[Title]] = {}
        for entry in self.entries.values():
            title = entry.title
            for name in {normal_name(n) for n in (title.title, *title.aliases)}:
                found.setdefault((title.namespace, name), []).append(title)
        return found

    def title_of(self, release: ReleaseName) -> Title | None:
        """The title here that a release is of, if any."""
        named = self._by_name.get((release.namespace, normal_name(release.name)), [])
        return _first_match(named, [release])

    def keep_unread_half(self, previous: LibrarySnapshot) -> None:
        """Carry over the last good copy of whichever library didn't answer."""
        for key, entry in previous.entries.items():
            if not self.was_read(key[0]):
                self.entries[key] = entry


def with_request(
    snapshot: AvailabilitySnapshot, request_status: str | None
) -> AvailabilitySnapshot:
    """
    Lay an open request over a title the server doesn't have.

    This is what makes a badge change the moment Request is pressed, rather
    than once the library copy catches up. A title that is downloading or
    already partly here says so instead.
    """
    if request_status is None or snapshot.status is not AvailabilityStatus.MISSING:
        return snapshot
    return replace(
        snapshot,
        status=AvailabilityStatus.REQUESTED
        if request_status == REQUEST_PENDING
        else AvailabilityStatus.SEARCHING,
    )


class _SnapshotCache:
    """
    Holds one library snapshot, with an expiry and a lock.

    The lock matters more than the expiry: a page load fires several browse
    requests at once, and without it each would start its own library read.
    The first one through does the work and the rest wait for it, or make do
    with an expired copy under MAX_STALE_SECONDS old.
    """

    def __init__(self) -> None:
        self._expires_at = -math.inf
        self._value: LibrarySnapshot | None = None
        self._lock = asyncio.Lock()
        self._refresh: asyncio.Task | None = None
        # How many times expire() was called.
        self._changes = 0

    async def get(
        self, build, ttl_seconds: float, max_age_seconds: float | None = None
    ) -> LibrarySnapshot:
        """
        The cached snapshot, or a new one if it has expired.

        One that has expired, but is under MAX_STALE_SECONDS old, is still
        returned, and replaced in the background, so a slow Sonarr doesn't hold up every page.

        ``max_age_seconds`` is for a caller that needs something newer than
        the TTL allows, and would rather wait for it. It is never zero, so
        several open tabs can't each trigger their own library read seconds
        apart.
        """
        # Before the lock, so a poll's read doesn't hold up a page that can use
        # the copy already here.
        if (value := self._usable(max_age_seconds)) is not None:
            return value
        if (
            max_age_seconds is None
            and self._value is not None
            and self._expires_at > -math.inf
            and self._value.age_seconds < MAX_STALE_SECONDS
        ):
            if self._refresh is None or self._refresh.done():
                self._refresh = asyncio.create_task(
                    self._read_in_background(build, ttl_seconds)
                )
            return self._value
        return await self._read(build, ttl_seconds, max_age_seconds)

    async def _read(
        self, build, ttl_seconds: float, max_age_seconds: float | None = None
    ) -> LibrarySnapshot:
        async with self._lock:
            if (value := self._usable(max_age_seconds)) is not None:
                return value

            changes = self._changes
            value = await build()
            if self._value is not None:
                value.keep_unread_half(self._value)
            if not (value.radarr_read and value.sonarr_read):
                ttl_seconds = min(ttl_seconds, PARTIAL_TTL_SECONDS)
            self._value = value
            # A change made during the read may be missing from it.
            if changes == self._changes:
                self._expires_at = time.monotonic() + ttl_seconds
            return value

    async def _read_in_background(self, build, ttl_seconds: float) -> None:
        try:
            await self._read(build, ttl_seconds)
        except Exception:
            logger.exception("The library couldn't be refreshed")

    def _usable(self, max_age_seconds: float | None) -> LibrarySnapshot | None:
        value = self._value
        if value is None or self._expires_at <= time.monotonic():
            return None
        if max_age_seconds is not None and value.age_seconds >= max_age_seconds:
            return None
        return value

    def expire(self) -> None:
        """Make the next caller wait for a new read, keeping the copy in case it fails."""
        self._expires_at = -math.inf
        self._changes += 1

    def clear(self) -> None:
        if self._refresh is not None:
            self._refresh.cancel()
            self._refresh = None
        self._value = None
        self._expires_at = -math.inf
        # A lock stays with the event loop that first waited for it.
        self._lock = asyncio.Lock()


class _KeyedCache:
    """Values by key, each with its own expiry."""

    def __init__(self) -> None:
        self._values: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any) -> Any | None:
        expires_at, value = self._values.get(key, (0.0, None))
        return value if expires_at > time.monotonic() else None

    def set(self, key: Any, value: Any, ttl_seconds: float) -> None:
        now = time.monotonic()
        self._values = {k: v for k, v in self._values.items() if v[0] > now}
        self._values[key] = (now + ttl_seconds, value)

    def clear(self) -> None:
        self._values = {}


# Shared across requests, and cleared between tests.
snapshot_cache = _SnapshotCache()
episode_cache = _KeyedCache()
lookup_cache = _KeyedCache()
release_cache = _KeyedCache()
search_cache = _KeyedCache()
anime_cache = _KeyedCache()


class ServerLibrary:
    """Reads Sonarr and Radarr, caching what they say."""

    def __init__(
        self,
        sonarr: SonarrClient | None = None,
        radarr: RadarrClient | None = None,
    ) -> None:
        self._sonarr = sonarr
        self._radarr = radarr
        settings = get_settings()
        self.ttl_seconds = settings.LIBRARY_TTL_SECONDS
        self.poll_min_seconds = settings.LIBRARY_POLL_MIN_SECONDS
        self.title_ttl_seconds = settings.AVAILABILITY_TTL_SECONDS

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

    # ------------------------------------------------------------------
    # The whole library
    # ------------------------------------------------------------------

    async def snapshot(self) -> LibrarySnapshot:
        """
        The library, for grids and rows. Read again after LIBRARY_TTL_SECONDS,
        without waiting for it unless the copy is over MAX_STALE_SECONDS old.
        """
        return await snapshot_cache.get(self._build, self.ttl_seconds)

    async def recent_snapshot(self) -> LibrarySnapshot:
        """Up to AVAILABILITY_TTL_SECONDS old. For somebody looking at one title."""
        return await snapshot_cache.get(
            self._build, self.ttl_seconds, self.title_ttl_seconds
        )

    async def fresh_snapshot(self) -> LibrarySnapshot:
        """Read now, near enough. For the availability poll behind a progress bar."""
        return await snapshot_cache.get(
            self._build, self.ttl_seconds, self.poll_min_seconds
        )

    @staticmethod
    def invalidate() -> None:
        """Forget what was read, after changing something in Sonarr or Radarr."""
        snapshot_cache.expire()
        episode_cache.clear()

    async def _build(self) -> LibrarySnapshot:
        # The clients are synchronous, so the reads go to a worker thread.
        return await asyncio.to_thread(self._read)

    def _read(self) -> LibrarySnapshot:
        """
        Read both libraries. One that can't be reached doesn't take the other
        down with it.
        """
        snapshot = LibrarySnapshot()
        entries: list[LibraryEntry] = []

        try:
            for movie in self.radarr.get_library_movies():
                entries.append(
                    LibraryEntry(
                        title=title_from_movie(movie),
                        added_at=parse_timestamp(movie.raw.get("added")),
                        snapshot=resolve_movie(movie),
                    )
                )
            snapshot.radarr_read = True
        except BACKEND_ERRORS as e:
            logger.warning(f"Radarr's library couldn't be read: {e}")

        try:
            for series in self.sonarr.get_library_series():
                entries.append(
                    LibraryEntry(
                        title=title_from_series(series),
                        added_at=parse_timestamp(series.raw.get("added")),
                        snapshot=resolve_series(series),
                        series=series,
                    )
                )
            snapshot.sonarr_read = True
        except BACKEND_ERRORS as e:
            logger.warning(f"Sonarr's library couldn't be read: {e}")

        snapshot.entries = {e.title.key: e for e in entries if e.title.external_id}
        return snapshot

    # ------------------------------------------------------------------
    # One title
    # ------------------------------------------------------------------

    async def title(self, key: TitleKey) -> Title:
        """
        One title's details, from the library or else looked up by id.

        Raises:
            TitleNotFoundError: Sonarr/Radarr doesn't recognise the id.
            LibraryUnavailableError: It couldn't be asked.
        """
        entry = (await self.snapshot()).entries.get(key)
        if entry is not None:
            return entry.title

        title = lookup_cache.get(key)
        if title is None:
            try:
                async with _reading:
                    title = await asyncio.to_thread(self._look_up, key)
            except BACKEND_ERRORS as e:
                source = "Radarr" if key[0] == NAMESPACE_MOVIE else "Sonarr"
                raise LibraryUnavailableError(
                    f"{source} couldn't look this title up. Try again shortly."
                ) from e
            if title is None or title.key != key:
                raise TitleNotFoundError(f"There is no {key[0]} title with id {key[1]}")
            lookup_cache.set(key, title, self.ttl_seconds)
        return title

    def _look_up(self, key: TitleKey) -> Title | None:
        namespace, external_id = key
        if namespace == NAMESPACE_MOVIE:
            movie = self.radarr.lookup_by_tmdb_id(external_id)
            return title_from_movie(movie) if movie else None
        series = self.sonarr.lookup_by_tvdb_id(external_id)
        return title_from_series(series) if series else None

    async def saved_titles(
        self, rows: list[ListItem] | list[Request]
    ) -> dict[TitleKey, Title]:
        """
        The titles that saved rows or requests name, in the library or not.

        A row only knows its name and year, so the poster and the rest are
        looked up. A title that can't be, or not in time, has just the former;
        a lookup that is only slow finishes on its own, ready for next time.
        """
        library = await self.snapshot()
        slots = asyncio.Semaphore(LOOKUPS_AT_ONCE)

        async def look_up(key: TitleKey) -> None:
            async with slots:
                try:
                    found, ttl = await self.title(key), SAVED_TTL_SECONDS
                except (TitleNotFoundError, LibraryUnavailableError):
                    found, ttl = False, SAVED_RETRY_SECONDS
                lookup_cache.set(("saved", key), found, ttl)

        unknown = {
            row.title_key
            for row in rows
            if row.title_key not in library.entries
            # An app that is down would only be waited for.
            and library.was_read(row.namespace)
            and lookup_cache.get(("saved", row.title_key)) is None
        }
        if unknown:
            await asyncio.wait(
                [asyncio.create_task(look_up(key)) for key in unknown],
                timeout=SAVED_WAIT_SECONDS,
            )

        titles: dict[TitleKey, Title] = {}
        for row in rows:
            key = row.title_key
            if key in library.entries:
                titles[key] = library.entries[key].title
                continue
            named = {"kind": row.kind, "title": row.title, "year": row.year}
            found = lookup_cache.get(("saved", key))
            titles[key] = (
                replace(found, **named)
                if found
                else Title(namespace=row.namespace, external_id=row.external_id, **named)
            )
        return titles

    async def titles_for_releases(
        self, releases: list[ReleaseName]
    ) -> tuple[list[tuple[Title, int]], list[ReleaseName]]:
        """
        The title each release is of, with its popularity, and the releases that
        couldn't be read. Ones that match nothing are dropped.

        Raises:
            LibraryUnavailableError: Every lookup failed.
        """
        slots = asyncio.Semaphore(LOOKUPS_AT_ONCE)

        async def look_up(release: ReleaseName) -> Title | None:
            async with slots:
                return await self.title_for_release(release)

        found = await asyncio.gather(*map(look_up, releases), return_exceptions=True)
        # Without Shoko only the releases that need it are lost.
        unread = [f for f in found if isinstance(f, ShokoError)]
        if unread:
            logger.warning(f"{len(unread)} releases couldn't be recognized: {unread[0]}")
        failed = [
            f for f in found if isinstance(f, BaseException) and f not in unread
        ]
        for error in failed:
            if not isinstance(error, BACKEND_ERRORS):
                raise error
        if failed:
            logger.warning(f"{len(failed)} releases couldn't be looked up: {failed[0]}")
        titles = [
            (title, release.popularity)
            for title, release in zip(found, releases, strict=True)
            if isinstance(title, Title)
        ]
        if failed and not titles:
            raise LibraryUnavailableError(
                "Sonarr and Radarr couldn't look these up. Try again shortly."
            )
        unread_releases = [
            release
            for title, release in zip(found, releases, strict=True)
            if isinstance(title, BaseException)
        ]
        return titles, unread_releases

    async def title_for_release(self, release: ReleaseName) -> Title | None:
        """
        The title a release is of, or None if nothing matches it exactly.

        Raises one of BACKEND_ERRORS if Sonarr/Radarr couldn't be asked, or
        ShokoError if only Shoko could have said.
        """
        owned = (await self.snapshot()).title_of(release)
        if owned is not None:
            return owned

        key = (
            release.namespace, normal_name(release.name), release.year, release.unsure
        )
        cached = release_cache.get(key)
        if cached is None:
            # In a tuple, because "nothing matches" is worth remembering too.
            async with _reading:
                cached = (await asyncio.to_thread(self._match_release, release),)
            release_cache.set(key, cached, RELEASE_MATCH_TTL_SECONDS)
        title = cached[0]
        if title is not None:
            # Opening the title next shouldn't look it up again.
            lookup_cache.set(title.key, title, self.ttl_seconds)
        return title

    def _match_release(self, release: ReleaseName) -> Title | None:
        if release.external_id is not None:
            title = self._look_up((release.namespace, release.external_id))
            if title is not None:
                return title

        if release.namespace == NAMESPACE_MOVIE:
            found = self.radarr.search_movies(f"{release.name} {release.year}")
            titles = [title_from_movie(movie) for movie in found]
            return _first_match(titles, [release])

        title = None
        if not release.unsure:
            title, _ = self._match_series(release.name, [release])
        if title is None:
            names = ShokoClient().anime_titles(release.name)
            if names:
                known_as = [replace(release, name=name) for name in names]
                title, only = self._match_series(names[0], known_as)
                # Kept, so the release still matches while Shoko is down. Not when
                # another show fits too: the name would be stuck on a guess.
                if title is not None and only and normal_name(release.name) not in map(
                    normal_name, (title.title, *title.aliases)
                ):
                    title.aliases.append(release.name)
        return title

    def _match_series(
        self, term: str, releases: list[ReleaseName]
    ) -> tuple[Title | None, bool]:
        """The first show these releases name, and whether no other one does."""
        titles = [title_from_series(s) for s in self.sonarr.search_series(term)]
        first = _first_match(titles, releases)
        others = [t for t in titles if first and t.key != first.key]
        return first, _first_match(others, releases) is None

    async def with_episodes(self, entry: LibraryEntry) -> AvailabilitySnapshot:
        """
        An entry's availability with its episodes read, which is also what
        gives a series its quality, languages and arrival date.

        One Sonarr read per series, kept for AVAILABILITY_TTL_SECONDS or until
        the library is read again. Falls back to the library record alone if
        Sonarr doesn't answer. A film is returned as it is.
        """
        if entry.series is None:
            return entry.snapshot

        key = entry.title.key
        snapshot = self._cached_episodes(entry)
        if snapshot is not None:
            return snapshot

        async with lock_for(f"episodes {key}"), _reading:
            # Another page may have read them while this one waited.
            snapshot = self._cached_episodes(entry)
            if snapshot is not None:
                return snapshot
            ttl_seconds = self.title_ttl_seconds
            try:
                snapshot = await asyncio.to_thread(self._read_episodes, entry.series)
            except BACKEND_ERRORS as e:
                logger.warning(f"Episodes of '{entry.title.title}' couldn't be read: {e}")
                snapshot, ttl_seconds = entry.snapshot, FAILED_READ_TTL_SECONDS
            episode_cache.set(key, (entry.series, snapshot), ttl_seconds)
        return snapshot

    @staticmethod
    def _cached_episodes(entry: LibraryEntry) -> AvailabilitySnapshot | None:
        """What was read for this very library record. The counts come from it."""
        series, snapshot = episode_cache.get(entry.title.key) or (None, None)
        return snapshot if series is entry.series else None

    async def with_all_episodes(
        self, entries: list[LibraryEntry]
    ) -> list[AvailabilitySnapshot]:
        """``with_episodes`` for each entry, a few at a time."""
        slots = asyncio.Semaphore(LOOKUPS_AT_ONCE)

        async def read(entry: LibraryEntry) -> AvailabilitySnapshot:
            async with slots:
                return await self.with_episodes(entry)

        return await asyncio.gather(*map(read, entries))

    def _read_episodes(self, series: SeriesResult) -> AvailabilitySnapshot:
        snapshot = resolve_series(
            series,
            self.sonarr.get_episodes(series.id),
            self.sonarr.download_status_by_episode_id(series_ids=[series.id]),
        )
        # Only a show that shares its name is likely to have another's files.
        if snapshot.odd_length_seasons and not self.sonarr.has_namesake(series):
            snapshot.odd_length_seasons = []
        return snapshot


def _first_match(titles: list[Title], releases: list[ReleaseName]) -> Title | None:
    """The first title that any of these releases names."""
    return next(
        (t for t in titles if t.external_id and any(is_release_of(t, r) for r in releases)),
        None,
    )


def is_release_of(title: Title, release: ReleaseName) -> bool:
    """Whether a title has a release's name, and its year give or take one."""
    if title.namespace != release.namespace:
        return False
    if release.year and title.year and abs(release.year - title.year) > 1:
        return False
    wanted = normal_name(release.name)
    return any(normal_name(name) == wanted for name in (title.title, *title.aliases))
