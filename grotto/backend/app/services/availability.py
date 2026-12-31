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

Nothing here makes a call or touches the database. It takes raw Sonarr/Radarr
records and returns a snapshot; app/services/library.py is what reads them.

Example:
    from app.services.availability import resolve_movie

    snapshot = resolve_movie(radarr.find_in_library_by_tmdb_id(603))
    print(snapshot.status, snapshot.quality)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

from app.services.radarr import DownloadStatus, MovieResult
from app.services.sonarr import SeriesResult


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
    """

    READY = "ready"
    PARTIAL = "partial"
    DOWNLOADING = "downloading"
    REQUESTED = "requested"
    SEARCHING = "searching"
    MISSING = "missing"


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
    """One episode, as Sonarr sees it."""

    season: int
    number: int
    has_file: bool
    air_date: date | None
    monitored: bool
    status: EpisodeStatus
    progress_pct: int | None
    name: str | None = None
    overview: str | None = None
    runtime: int | None = None
    still_path: str | None = None


@dataclass
class AvailabilitySnapshot:
    """
    Where a whole title stands, at one moment.

    ``episodes`` is empty for movies and for shows that aren't in Sonarr.
    """

    status: AvailabilityStatus
    source: str | None = None
    episodes_have: int | None = None
    episodes_total: int | None = None
    progress_pct: int | None = None
    quality: str | None = None
    audio_languages: list[str] = field(default_factory=list)
    subtitle_languages: list[str] = field(default_factory=list)
    monitored: bool = False
    # When the file arrived. For a show, the first of its files, which only a
    # read that includes its episodes knows.
    # shortcut: a quality upgrade re-dates a film, keep our own arrival date if that misleads
    available_at: datetime | None = None
    episodes: list[EpisodeAvailability] = field(default_factory=list)
    # Seasons whose files are far too long or short to be this show's.
    odd_length_seasons: list[int] = field(default_factory=list)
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
        return self.reachable and self.status is AvailabilityStatus.MISSING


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


def parse_timestamp(raw: Any) -> datetime | None:
    """
    A Sonarr/Radarr ISO timestamp, naive in UTC like every datetime Grotto
    stores, so comparisons don't mix aware and naive values.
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


def resolve_movie(movie: MovieResult | None) -> AvailabilitySnapshot:
    """
    Apply the status rules to a movie.

    In order:
        1. Not in Radarr -> missing.
        2. Has the file -> ready. A queue entry over it is an upgrade: the old
           file still plays, so the status stays and a percentage is added.
        3. A queue entry -> downloading, with a percentage.
        4. Monitored, no file, nothing queued -> searching.
        5. Otherwise -> missing.

    An open Grotto request is laid over a missing result afterwards; see
    app/services/library.py's with_request.

    An entry that has all its bytes and a file on disk is history rather than
    progress - Radarr keeps it while it imports and for a spell afterwards - so
    it adds no percentage (see has_handed_over).

    Args:
        movie: The Radarr library record, or None when Radarr doesn't have it.
    """
    if movie is None:
        return AvailabilitySnapshot(status=AvailabilityStatus.MISSING)

    file_record = movie.raw.get("movieFile")
    has_file = bool(movie.raw.get("hasFile"))
    audio, subtitles = _media_languages(file_record)
    snapshot = AvailabilitySnapshot(
        status=AvailabilityStatus.MISSING,
        source="radarr",
        quality=_quality_name(file_record),
        audio_languages=audio,
        subtitle_languages=subtitles,
        monitored=movie.monitored,
        available_at=parse_timestamp((file_record or {}).get("dateAdded")),
    )

    if has_file:
        snapshot.status = AvailabilityStatus.READY
        if movie.download_status is not None and not has_handed_over(movie.download_status):
            snapshot.progress_pct = download_percent(movie.download_status)
        return snapshot

    if movie.download_status is not None:
        snapshot.status = AvailabilityStatus.DOWNLOADING
        snapshot.progress_pct = download_percent(movie.download_status)
        return snapshot

    if movie.monitored:
        snapshot.status = AvailabilityStatus.SEARCHING
        return snapshot

    return snapshot


def resolve_series(
    series: SeriesResult | None,
    episode_records: list[dict[str, Any]] | None = None,
    queue_by_episode_id: dict[int, DownloadStatus] | None = None,
) -> AvailabilitySnapshot:
    """
    Apply the status rules to a show.

    In order:
        1. Not in Sonarr -> missing.
        2. Any episode downloading -> downloading, with that episode's
           percentage. Without per-episode records, the series' own queue
           entry stands in - unless it has already handed its file over for a
           series that is complete, which is a download that is over rather
           than one in progress (see has_handed_over).
        3. Every aired episode has a file -> ready.
        4. Some episodes have files -> partial.
        5. Monitored, no files, nothing queued -> searching.
        6. Otherwise -> missing.

    Args:
        series: The Sonarr library record, or None when Sonarr doesn't have it.
        episode_records: Raw Sonarr episode records for the series.
        queue_by_episode_id: Queue entries keyed by episode id, so several
            episodes downloading at once each keep their own progress.
    """
    episode_records = episode_records or []
    queue_by_episode_id = queue_by_episode_id or {}

    if series is None:
        return AvailabilitySnapshot(status=AvailabilityStatus.MISSING)

    episodes = _resolve_episodes(episode_records, queue_by_episode_id)

    # Specials and unaired episodes don't count towards "3 / 8 eps". Sonarr's
    # own counts also drop an unmonitored episode with no file, so the records
    # are counted when there are any.
    if episodes:
        counted = [
            e
            for e in episodes
            if e.season and (e.has_file or e.status is not EpisodeStatus.UPCOMING)
        ]
        have = sum(1 for e in counted if e.has_file)
        total = len(counted)
    else:
        have, total = _card_counts(series.raw)
        # shortcut: a card misses single unmonitored episodes in a monitored
        # season, and counts unaired ones in an unmonitored season. Sonarr's
        # season counts can't tell; reading every show's episodes would.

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
        episodes_have=have,
        episodes_total=total,
        quality=quality,
        audio_languages=audio,
        subtitle_languages=subtitles,
        monitored=series.monitored,
        available_at=min(
            (
                added
                for record in episode_records
                if (added := parse_timestamp((record.get("episodeFile") or {}).get("dateAdded")))
            ),
            default=None,
        ),
        episodes=episodes,
        odd_length_seasons=_odd_length_seasons(series.runtime, episode_records),
    )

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
        # has_handed_over.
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


def _card_counts(series: dict[str, Any]) -> tuple[int, int]:
    """
    A show's episodes on disk and in all, specials aside, from the library read.

    Sonarr's totals for the show include specials and its episodeCount skips
    unmonitored episodes, so the seasons are added up where it reports them.
    """
    seasons = [
        (s.get("monitored"), s["statistics"])
        for s in series.get("seasons") or []
        if s.get("seasonNumber") and s.get("statistics")
    ]
    if not seasons:
        counts = series.get("statistics") or {}
        return counts.get("episodeFileCount") or 0, counts.get("episodeCount") or 0
    return (
        sum(counts.get("episodeFileCount", 0) for _, counts in seasons),
        sum(
            counts.get("episodeCount" if monitored else "totalEpisodeCount", 0)
            for monitored, counts in seasons
        ),
    )


def _odd_length_seasons(
    runtime: int | None, episode_records: list[dict[str, Any]]
) -> list[int]:
    """
    The seasons, specials aside, where most files are over one and a half times
    or under half as long as the episodes in them should be.
    """
    if not runtime:
        return []
    # A file can hold several episodes, and is on the record of each.
    files: dict[tuple[int, int, str], int] = {}
    for record in episode_records:
        file = record.get("episodeFile") or {}
        length = (file.get("mediaInfo") or {}).get("runTime")
        if length and record.get("seasonNumber"):
            key = (record["seasonNumber"], file["id"], length)
            files[key] = files.get(key, 0) + 1

    odd: dict[int, list[bool]] = {}
    for (season, _, length), episodes in files.items():
        ratio = _minutes(length) / (runtime * episodes)
        odd.setdefault(season, []).append(not 0.5 <= ratio <= 1.5)
    return sorted(season for season, found in odd.items() if sum(found) > len(found) / 2)


def _minutes(run_time: str) -> float:
    """Sonarr's "1:07:57" or "24:36" in minutes."""
    seconds = 0
    for part in run_time.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds / 60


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
        # Without a date it is only announced, as TMDB's episodes are read too.
        elif air_date is None or air_date > today:
            status = EpisodeStatus.UPCOMING
            progress = None
        else:
            status = EpisodeStatus.MISSING
            progress = None

        episodes.append(
            EpisodeAvailability(
                season=record.get("seasonNumber", 0),
                number=record.get("episodeNumber", 0),
                has_file=has_file,
                air_date=air_date,
                monitored=bool(record.get("monitored")),
                status=status,
                progress_pct=progress,
                name=record.get("title"),
                overview=record.get("overview"),
                runtime=record.get("runtime") or None,
                still_path=next(
                    (i["remoteUrl"] for i in record.get("images") or [] if i.get("remoteUrl")),
                    None,
                ),
            )
        )

    episodes.sort(key=lambda e: (e.season, e.number))
    return episodes
