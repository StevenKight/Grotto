"""
availability.py

Works out where a title stands on the server.

Sonarr and Radarr are the source of truth for availability: they report
whether a file exists, what's downloading, and what's being watched for.
This module turns their answers into the single status every badge, filter,
and button in the UI reads, so "Ready" means the same thing everywhere.

The status rules are applied in a fixed order (see ``resolve_movie`` and
``resolve_series``); the order is what makes them unambiguous, since a title
can satisfy several at once.

Nothing here touches the database or TMDB. It takes raw Sonarr/Radarr records
and returns a snapshot; app/services/titles.py is what persists one.

Example:
    from app.services.availability import AvailabilityService

    service = AvailabilityService()
    snapshot = service.for_movie(tmdb_id=603)
    print(snapshot.status, snapshot.quality)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from app.services.radarr import DownloadStatus, MovieResult, RadarrClient
from app.services.sonarr import SeriesResult, SonarrClient


class AvailabilityStatus(StrEnum):
    """
    The one availability vocabulary, shared by every surface in the app.

    Values:
        READY: Everything is on the server.
        PARTIAL: Some episodes are on the server.
        DOWNLOADING: A download is in progress.
        REQUESTED: Someone asked for it and it hasn't been sent on yet.
        SEARCHING: Monitored, with nothing found to grab yet.
        MISSING: Not on the server, but it could be requested.
        UNAVAILABLE: Not on the server and it can't be requested.
    """

    READY = "ready"
    PARTIAL = "partial"
    DOWNLOADING = "downloading"
    REQUESTED = "requested"
    SEARCHING = "searching"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


class EpisodeStatus(StrEnum):
    """
    Where a single episode stands.

    Narrower than AvailabilityStatus on purpose: an episode is never
    "partial", and it can be waiting to air, which a title never is. The
    watched / in-progress states the design also shows on an episode row come
    from the viewer's own progress, which the streaming slice adds.
    """

    READY = "ready"
    DOWNLOADING = "downloading"
    MISSING = "missing"
    UPCOMING = "upcoming"


@dataclass
class EpisodeAvailability:
    """One episode's state, as Sonarr sees it."""

    season: int
    number: int
    sonarr_episode_id: int | None
    has_file: bool
    air_date: date | None
    monitored: bool
    status: EpisodeStatus
    progress_pct: int | None


@dataclass
class AvailabilitySnapshot:
    """
    Where a whole title stands, at one moment.

    ``episodes`` is empty for movies and for shows that aren't in Sonarr.
    """

    status: AvailabilityStatus
    source: str | None = None
    source_id: int | None = None
    episodes_have: int | None = None
    episodes_total: int | None = None
    progress_pct: int | None = None
    quality: str | None = None
    audio_languages: list[str] = field(default_factory=list)
    subtitle_languages: list[str] = field(default_factory=list)
    monitored: bool = False
    episodes: list[EpisodeAvailability] = field(default_factory=list)
    reachable: bool = True
    """
    Whether the backend that owns this title actually answered.

    A snapshot built after Sonarr or Radarr refused to talk reads `missing`,
    because the honest thing to show is a Request button. But "we asked and
    it isn't there" and "we couldn't ask" are not the same fact, and anything
    drawing a *conclusion* from an absence has to tell them apart - closing
    somebody's requests out because Radarr was restarting would be a
    spectacular way to lose them.
    """

    @property
    def is_on_server(self) -> bool:
        """True when at least one file exists."""
        return self.status in (AvailabilityStatus.READY, AvailabilityStatus.PARTIAL)

    @property
    def is_off_server(self) -> bool:
        """
        True when the backend was asked and does not have this title.

        Deliberately not `not is_on_server`: a download in progress is neither,
        and an unreachable backend is an unknown rather than an absence.
        """
        return self.reachable and self.status in (
            AvailabilityStatus.MISSING,
            AvailabilityStatus.UNAVAILABLE,
        )


# ---------------------------------------------------------------------------
# Reading Sonarr / Radarr records
# ---------------------------------------------------------------------------


# Sonarr/Radarr trackedDownloadState values that mean the transfer is over and
# the file is on its way into the library. The queue entry outlives the
# download itself by design, so these are how a caller tells "still coming" from
# "already here".
HANDED_OVER_STATES = frozenset({"importpending", "importing", "imported"})


def has_handed_over(status: DownloadStatus) -> bool:
    """
    Whether a queue entry has all its bytes and nothing left to transfer.

    Sonarr and Radarr keep a finished download in the queue while they move it
    into the library and for a while after it has landed. Paired with a file on
    disk, such an entry describes a download that is over, which is what stops
    a watchable title from reading as "Downloading 100%".

    Either signal is enough: the tracked state says so outright once importing
    starts, and a zero remainder says so a moment earlier.
    """
    if (status.tracked_download_state or "").casefold() in HANDED_OVER_STATES:
        return True
    remaining = status.size_remaining
    return (status.size or 0) > 0 and remaining is not None and remaining <= 0


def download_percent(status: DownloadStatus | None) -> int | None:
    """
    How far along a queue entry is, 0-100.

    Sonarr and Radarr report a total size and how much is left rather than a
    percentage. An entry with no size yet (it was only just grabbed) counts
    as 0 rather than as unknown, because the UI needs a number to draw.
    """
    if status is None:
        return None
    size = status.size or 0
    if size <= 0:
        return 0
    remaining = status.size_remaining
    if remaining is None:
        return 0
    done = max(0.0, size - remaining)
    return max(0, min(100, round(done / size * 100)))


def _quality_name(file_record: dict[str, Any] | None) -> str | None:
    """The human quality label out of a Sonarr/Radarr file record."""
    if not file_record:
        return None
    quality = (file_record.get("quality") or {}).get("quality") or {}
    return quality.get("name")


def _split_languages(raw: str | None) -> list[str]:
    """
    Split Sonarr/Radarr's mediaInfo language string into a list.

    Both report these as a single delimited string, e.g. "English / Japanese".
    """
    if not raw:
        return []
    return [part.strip() for part in raw.replace(",", "/").split("/") if part.strip()]


def _media_languages(file_record: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Audio and subtitle languages out of a file record's mediaInfo."""
    if not file_record:
        return [], []
    media_info = file_record.get("mediaInfo") or {}
    return (
        _split_languages(media_info.get("audioLanguages")),
        _split_languages(media_info.get("subtitles")),
    )


def _parse_air_date(raw: str | None) -> date | None:
    """Sonarr's airDate is a plain YYYY-MM-DD, or absent for unscheduled episodes."""
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The status rules
# ---------------------------------------------------------------------------


def resolve_movie(
    movie: MovieResult | None,
    *,
    has_pending_request: bool = False,
) -> AvailabilitySnapshot:
    """
    Apply the status rules to a movie.

    In order:
        1. Not in Radarr -> missing. (A movie always has a TMDB id, which is
           all Radarr needs, so there is no unavailable case for movies.)
        2. A Grotto request is pending but not yet sent -> requested.
        3. A queue entry, unless it has already handed its file over ->
           downloading, with a percentage.
        4. Has the file -> ready.
        5. Monitored, no file, nothing queued -> searching.
        6. Otherwise -> missing.

    Rule 3's exception is the reason a finished download used to sit at
    "Downloading 100%" for a while after it was watchable: Radarr keeps the
    queue entry while it imports the file and for a spell afterwards, and the
    rules read the queue before the file. An entry that has all its bytes
    *and* a file on disk to show for it is history rather than progress. An
    upgrade still downloading over an existing file is not, and still reads as
    downloading - which is the point of the order.

    Args:
        movie: The Radarr library record, or None when Radarr doesn't have it.
        has_pending_request: Whether Grotto holds a request it hasn't
            dispatched. Always False until the requests slice lands; the
            parameter exists so the rule keeps its place in the order.
    """
    if movie is None:
        return AvailabilitySnapshot(
            status=AvailabilityStatus.REQUESTED
            if has_pending_request
            else AvailabilityStatus.MISSING
        )

    file_record = movie.raw.get("movieFile")
    has_file = bool(movie.raw.get("hasFile"))
    audio, subtitles = _media_languages(file_record)
    snapshot = AvailabilitySnapshot(
        status=AvailabilityStatus.MISSING,
        source="radarr",
        source_id=movie.id,
        quality=_quality_name(file_record),
        audio_languages=audio,
        subtitle_languages=subtitles,
        monitored=movie.monitored,
    )

    if has_pending_request:
        snapshot.status = AvailabilityStatus.REQUESTED
        return snapshot

    if movie.download_status is not None and not (
        has_file and has_handed_over(movie.download_status)
    ):
        snapshot.status = AvailabilityStatus.DOWNLOADING
        snapshot.progress_pct = download_percent(movie.download_status)
        return snapshot

    if has_file:
        snapshot.status = AvailabilityStatus.READY
        return snapshot

    if movie.monitored:
        snapshot.status = AvailabilityStatus.SEARCHING
        return snapshot

    return snapshot


def resolve_series(
    series: SeriesResult | None,
    episode_records: list[dict[str, Any]] | None = None,
    queue_by_episode_id: dict[int, DownloadStatus] | None = None,
    *,
    tvdb_id: int | None = None,
    has_pending_request: bool = False,
) -> AvailabilitySnapshot:
    """
    Apply the status rules to a show.

    In order:
        1. Not in Sonarr and no TVDB id -> unavailable. Sonarr is reached by
           TVDB id, so a show TMDB has no TVDB id for can't be requested.
        2. Not in Sonarr -> missing.
        3. A Grotto request is pending but not yet sent -> requested.
        4. Any episode downloading -> downloading, with that episode's
           percentage. Without per-episode records, the series' own queue
           entry stands in - unless it has already handed its file over for a
           series that is complete, which is a download that is over rather
           than one in progress (see has_handed_over).
        5. Every aired episode has a file -> ready.
        6. Some episodes have files -> partial.
        7. Monitored, no files, nothing queued -> searching.
        8. Otherwise -> missing.

    Args:
        series: The Sonarr library record, or None when Sonarr doesn't have it.
        episode_records: Raw Sonarr episode records for the series.
        queue_by_episode_id: Queue entries keyed by episode id, so several
            episodes downloading at once each keep their own progress.
        tvdb_id: TMDB's TVDB id for the show, used only by rule 1.
        has_pending_request: See resolve_movie. Always False for now.
    """
    episode_records = episode_records or []
    queue_by_episode_id = queue_by_episode_id or {}

    if series is None:
        if has_pending_request:
            return AvailabilitySnapshot(status=AvailabilityStatus.REQUESTED)
        if not tvdb_id:
            return AvailabilitySnapshot(status=AvailabilityStatus.UNAVAILABLE)
        return AvailabilitySnapshot(status=AvailabilityStatus.MISSING)

    episodes = _resolve_episodes(episode_records, queue_by_episode_id)
    statistics = series.raw.get("statistics") or {}

    # Sonarr's own counts are authoritative when it reports them: they already
    # exclude specials and unaired episodes, which is what "3 / 8 eps" means
    # to someone reading a card.
    have = statistics.get("episodeFileCount")
    total = statistics.get("episodeCount")
    if have is None or total is None:
        aired = [e for e in episodes if e.status is not EpisodeStatus.UPCOMING]
        have = sum(1 for e in aired if e.has_file)
        total = len(aired)

    audio: list[str] = []
    subtitles: list[str] = []
    quality: str | None = None
    for record in episode_records:
        file_record = record.get("episodeFile")
        if file_record:
            quality = _quality_name(file_record)
            audio, subtitles = _media_languages(file_record)
            break

    snapshot = AvailabilitySnapshot(
        status=AvailabilityStatus.MISSING,
        source="sonarr",
        source_id=series.id,
        episodes_have=have,
        episodes_total=total,
        quality=quality,
        audio_languages=audio,
        subtitle_languages=subtitles,
        monitored=series.monitored,
        episodes=episodes,
    )

    if has_pending_request:
        snapshot.status = AvailabilityStatus.REQUESTED
        return snapshot

    downloading = [e for e in episodes if e.status is EpisodeStatus.DOWNLOADING]
    if downloading:
        snapshot.status = AvailabilityStatus.DOWNLOADING
        # The episode furthest along is the one worth reporting: it's the one
        # about to become watchable.
        snapshot.progress_pct = max(e.progress_pct or 0 for e in downloading)
        return snapshot

    complete = bool(total) and have >= total

    if (
        not episodes
        and series.download_status is not None
        # A queue entry that has handed its file over, for a series Sonarr
        # already counts as complete, describes a download that is over. See
        # has_handed_over, and resolve_movie's rule 3.
        and not (complete and has_handed_over(series.download_status))
    ):
        # Cards are built from the library read alone, without the
        # per-episode call, so the series' own queue entry is all there is.
        snapshot.status = AvailabilityStatus.DOWNLOADING
        snapshot.progress_pct = download_percent(series.download_status)
        return snapshot

    if complete:
        snapshot.status = AvailabilityStatus.READY
        return snapshot

    if have:
        snapshot.status = AvailabilityStatus.PARTIAL
        return snapshot

    if series.monitored:
        snapshot.status = AvailabilityStatus.SEARCHING
        return snapshot

    return snapshot


def _resolve_episodes(
    episode_records: list[dict[str, Any]],
    queue_by_episode_id: dict[int, DownloadStatus],
) -> list[EpisodeAvailability]:
    """Turn Sonarr's episode records into per-episode states, in season order."""
    episodes: list[EpisodeAvailability] = []
    today = date.today()

    for record in episode_records:
        episode_id = record.get("id")
        air_date = _parse_air_date(record.get("airDate"))
        has_file = bool(record.get("hasFile"))
        queue_entry = queue_by_episode_id.get(episode_id) if episode_id is not None else None

        if has_file:
            status = EpisodeStatus.READY
            progress = None
        elif queue_entry is not None:
            status = EpisodeStatus.DOWNLOADING
            progress = download_percent(queue_entry)
        elif air_date is not None and air_date > today:
            status = EpisodeStatus.UPCOMING
            progress = None
        else:
            status = EpisodeStatus.MISSING
            progress = None

        episodes.append(
            EpisodeAvailability(
                season=record.get("seasonNumber", 0),
                number=record.get("episodeNumber", 0),
                sonarr_episode_id=episode_id,
                has_file=has_file,
                air_date=air_date,
                monitored=bool(record.get("monitored")),
                status=status,
                progress_pct=progress,
            )
        )

    episodes.sort(key=lambda e: (e.season, e.number))
    return episodes


def first_ready_at(
    previous_status: str | None,
    snapshot: AvailabilitySnapshot,
    previous_available_at: datetime | None,
    now: datetime,
) -> datetime | None:
    """
    When this title first became watchable.

    Only the transition into ready or partial stamps a date, and only once.
    Nothing recomputes it, because "Arrived yesterday" and the arrival
    notifications are about the moment it happened, which no later read can
    recover.

    Args:
        previous_status: The last status Grotto stored, or None if it has
            never looked at this title before.
    """
    if previous_available_at is not None:
        return previous_available_at
    if not snapshot.is_on_server:
        return None
    if previous_status is None:
        # First time we've ever looked. A title that is already on the
        # server didn't arrive just now - it was there before Grotto was
        # watching - and dating it today would put every existing title at
        # the top of "recently arrived" the day the server is set up.
        return None
    if previous_status in (AvailabilityStatus.READY.value, AvailabilityStatus.PARTIAL.value):
        # Already on the server last time we looked, so there is no arrival
        # moment to record.
        return None
    return now


# ---------------------------------------------------------------------------
# Talking to Sonarr and Radarr
# ---------------------------------------------------------------------------


class AvailabilityService:
    """
    Reads Sonarr and Radarr and returns a snapshot.

    The clients it wraps are synchronous, so callers in async code should run
    these through a thread (see app/services/titles.py).
    """

    def __init__(
        self,
        sonarr: SonarrClient | None = None,
        radarr: RadarrClient | None = None,
    ) -> None:
        self._sonarr = sonarr
        self._radarr = radarr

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

    def for_movie(self, tmdb_id: int, *, has_pending_request: bool = False) -> AvailabilitySnapshot:
        """Snapshot a movie by its TMDB id."""
        movie = self.radarr.find_in_library_by_tmdb_id(tmdb_id)
        return resolve_movie(movie, has_pending_request=has_pending_request)

    def for_series(
        self, tvdb_id: int | None, *, has_pending_request: bool = False
    ) -> AvailabilitySnapshot:
        """
        Snapshot a show by its TVDB id.

        A show with no TVDB id can't be in Sonarr and can't be sent there, so
        it short-circuits to unavailable without a call.
        """
        if not tvdb_id:
            return resolve_series(
                None, tvdb_id=None, has_pending_request=has_pending_request
            )

        series = self.sonarr.find_in_library_by_tvdb_id(tvdb_id)
        if series is None:
            return resolve_series(
                None, tvdb_id=tvdb_id, has_pending_request=has_pending_request
            )

        episode_records = self.sonarr.get_episodes(series.id)
        queue = self.sonarr.download_status_by_episode_id(series_ids=[series.id])
        return resolve_series(
            series,
            episode_records,
            queue,
            tvdb_id=tvdb_id,
            has_pending_request=has_pending_request,
        )
