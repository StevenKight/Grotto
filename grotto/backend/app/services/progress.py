"""
progress.py

How far each viewer got, and what they should watch next.

Three things come out of one small table. ``watch_progress`` drives the Resume
chip inside the player, the Continue watching row on Home and the category
pages, and the progress bar on a title card - and all three are the same fact
asked at different sizes.

The rules that matter are in one place here rather than spread over the routes:

- Below PROGRESS_MIN_SECONDS nothing is remembered. Opening something and
  closing it is not watching it.
- Past PROGRESS_COMPLETE_PCT it is watched, and stays watched. A film you
  finished does not come back to Continue watching because you reopened it for
  thirty seconds to show somebody a scene.
- A finished episode promotes the show to the next one, which is what
  Continue watching shows for a series.

Example:
    from app.services.progress import WatchProgressService

    service = WatchProgressService()
    await service.save(db, user_id=1, media_file_id=4, position_s=812, duration_s=5175)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    Episode,
    MediaFile,
    Title,
    TitleAvailability,
    UserPreferences,
    WatchProgress,
    utcnow,
)
from app.schemas.titles import TitleKind, TitleProgress
from app.services.availability import EpisodeStatus

# Season 0 is the specials bucket. It is never what "the next episode" means:
# finishing S1E8 should offer S2E1, not a making-of featurette.
SPECIALS_SEASON = 0


@dataclass
class NextEpisodeRef:
    """
    The episode after the one just watched, whether or not it is playable.

    ``status`` is what decides which card the player shows: a playable
    episode gets the autoplay countdown, and everything else gets the blocked
    card with Request or Notify me on it. So the reference is returned for an
    episode that doesn't exist on disk too - "it airs on Friday" is a useful
    thing to say, and silence isn't.
    """

    season: int
    number: int
    name: str | None
    still_path: str | None
    status: EpisodeStatus
    progress_pct: int | None
    air_date: Any | None


def episode_label(season: int | None, number: int | None) -> str | None:
    """"S2 · E4", or None for a film."""
    if season is None or number is None:
        return None
    return f"S{season} · E{number}"


def time_left_label(position_s: float, duration_s: float | None) -> str | None:
    """
    "24m left", as the still cards and the episode rows show it.

    Rounded to minutes, and never "0m left": under a minute reads as "1m",
    because a card saying zero looks finished when it isn't.
    """
    if not duration_s or duration_s <= 0:
        return None
    remaining = duration_s - position_s
    if remaining <= 0:
        return None
    minutes = max(1, round(remaining / 60))
    if minutes < 60:
        return f"{minutes}m left"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest}m left" if rest else f"{hours}h left"


class WatchProgressService:
    """Reads and writes watch progress."""

    def __init__(self) -> None:
        settings = get_settings()
        self.complete_pct = settings.PROGRESS_COMPLETE_PCT
        self.min_seconds = settings.PROGRESS_MIN_SECONDS
        self.rewatch_seconds = settings.PROGRESS_REWATCH_SECONDS
        self.continue_limit = settings.CONTINUE_WATCHING_LIMIT

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def save(
        self,
        db: AsyncSession,
        user_id: int,
        media_file: MediaFile,
        position_s: float,
        duration_s: float | None = None,
    ) -> WatchProgress | None:
        """
        Record where a viewer stopped.

        Called every ten seconds while playing and again on pause and close,
        so this is the hottest write in the app and deliberately a single
        upsert with no reads around it.

        Returns the row, or None when the position was too early to be worth
        remembering and nothing was written.
        """
        # The player's idea of the duration wins over the probe's: a remuxed
        # file occasionally reports a duration a second or two off what the
        # browser actually decodes, and the bar should match what the viewer
        # saw.
        length = duration_s or media_file.duration_s
        position = max(0.0, position_s)

        row = await db.scalar(
            select(WatchProgress).where(
                WatchProgress.user_id == user_id,
                WatchProgress.media_file_id == media_file.id,
            )
        )

        finished = bool(length) and position / length * 100 >= self.complete_pct

        # Too early to mean anything - unless there is already a row, in which
        # case the viewer has deliberately scrubbed back to the start and that
        # is worth keeping.
        if position < self.min_seconds and row is None and not finished:
            return None

        if row is None:
            row = WatchProgress(
                user_id=user_id,
                media_file_id=media_file.id,
                title_id=media_file.title_id,
                episode_id=media_file.episode_id,
                position_s=position,
                duration_s=length,
                completed=finished,
            )
            db.add(row)
        else:
            row.position_s = position
            if length:
                row.duration_s = length
            row.completed = self._completed_after(row.completed, finished, position)
            row.title_id = media_file.title_id
            row.episode_id = media_file.episode_id
            row.updated_at = utcnow()

        await db.flush()
        return row

    def _completed_after(
        self, was_completed: bool, finished: bool, position: float
    ) -> bool:
        """
        Whether a title is still "watched" after this save.

        Mostly sticky, and deliberately so: reopening a film you finished and
        closing it again should not drag it back into Continue watching.

        But not *permanently* sticky, which was a bug. Once marked watched, a
        title kept its mark forever - so pressing "Watch again" played it
        while recording nothing, and it could never return to Continue
        watching however much of it you watched. Being past
        PROGRESS_REWATCH_SECONDS and below the completion mark is a rewatch
        rather than a glance, and that clears the mark.
        """
        if finished:
            return True
        if was_completed:
            return position < self.rewatch_seconds
        return False

    async def restart(
        self, db: AsyncSession, user_id: int, media_file: MediaFile
    ) -> None:
        """
        Forget a file's progress, for "Start over".

        Deletes the row rather than zeroing it, so the title leaves Continue
        watching rather than sitting in it at 0%.
        """
        row = await db.scalar(
            select(WatchProgress).where(
                WatchProgress.user_id == user_id,
                WatchProgress.media_file_id == media_file.id,
            )
        )
        if row is not None:
            await db.delete(row)
            await db.flush()

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def for_file(
        self, db: AsyncSession, user_id: int, media_file_id: int
    ) -> WatchProgress | None:
        """One file's progress, for the player's resume position."""
        return await db.scalar(
            select(WatchProgress).where(
                WatchProgress.user_id == user_id,
                WatchProgress.media_file_id == media_file_id,
            )
        )

    async def resume_position(
        self, db: AsyncSession, user_id: int, media_file_id: int
    ) -> float:
        """
        Where playback should start.

        Zero for something finished: pressing Play on a film you watched means
        watching it again, not seeing the last ninety seconds of it.
        """
        row = await self.for_file(db, user_id, media_file_id)
        if row is None or row.completed:
            return 0.0
        return row.position_s

    async def by_title(
        self, db: AsyncSession, user_id: int
    ) -> dict[int, TitleProgress]:
        """
        The progress to show on each title's card, keyed by title id.

        One row per title, not per file: a card shows where you are in the
        *show*, which is the most recently touched episode of it. Completed
        files are read too, because "you finished S1E3" is what positions a
        series at S1E4 - the card then shows the next episode rather than a
        finished one.

        Loaded for the whole page at once, like the rest of the per-user card
        state (see app/services/user_state.py), so a grid of fifty cards is
        one query rather than fifty.
        """
        result = await db.execute(
            select(WatchProgress, MediaFile, Episode)
            .join(MediaFile, MediaFile.id == WatchProgress.media_file_id)
            .outerjoin(Episode, Episode.id == WatchProgress.episode_id)
            .where(WatchProgress.user_id == user_id)
            .order_by(WatchProgress.updated_at.desc())
        )

        progress: dict[int, TitleProgress] = {}
        for row, media_file, episode in result.all():
            # Ordered newest first, so the first row seen for a title is the
            # one to show and the rest are history.
            if row.title_id in progress:
                continue
            progress[row.title_id] = _title_progress(row, media_file, episode)
        return progress

    async def continue_watching(
        self, db: AsyncSession, user_id: int, kind: TitleKind | None = None
    ) -> list[tuple[Title, TitleAvailability, TitleProgress]]:
        """
        The Continue watching row: what this viewer is partway through.

        Most-recent first. Two things are left out, for the same reason:

        - A **finished film**. There is nothing to continue.
        - A **finished final episode** of a show, with nothing after it. The
          show is done; offering to continue it would be offering the credits.

        A finished episode with another one after it stays in, and the row
        shows that next episode - which is the whole point of the row for a
        series. Whether the next episode is actually on the server is left to
        the card: an episode still downloading is worth seeing in the row,
        because that is how you find out it is coming.
        """
        result = await db.execute(
            select(WatchProgress, MediaFile, Episode, Title, TitleAvailability)
            .join(MediaFile, MediaFile.id == WatchProgress.media_file_id)
            .outerjoin(Episode, Episode.id == WatchProgress.episode_id)
            .join(Title, Title.id == WatchProgress.title_id)
            .outerjoin(TitleAvailability, TitleAvailability.title_id == Title.id)
            .where(WatchProgress.user_id == user_id)
            .order_by(WatchProgress.updated_at.desc())
        )

        rows: list[tuple[Title, TitleAvailability, TitleProgress]] = []
        seen: set[int] = set()

        for progress_row, media_file, episode, title, availability in result.all():
            if title.id in seen or availability is None:
                continue
            if kind is not None and title.kind != kind.value:
                continue

            entry = _title_progress(progress_row, media_file, episode)

            if progress_row.completed:
                upcoming = await self.next_episode(
                    db, title, entry.season, entry.episode
                )
                if upcoming is None:
                    # Finished, with nothing after it.
                    seen.add(title.id)
                    continue
                entry = _advanced(entry, upcoming)

            seen.add(title.id)
            rows.append((title, availability, entry))
            if len(rows) >= self.continue_limit:
                break

        return rows

    # ------------------------------------------------------------------
    # Next episode
    # ------------------------------------------------------------------

    async def next_episode(
        self,
        db: AsyncSession,
        title: Title,
        season: int | None,
        number: int | None,
    ) -> NextEpisodeRef | None:
        """
        The episode after this one, or None at the end of the show.

        Read from the stored `episodes` rows, which the availability sync
        fills whenever a show is looked at - so this is a query rather than a
        Sonarr call. Ordered by (season, number) across season boundaries, so
        the last episode of a season leads into the first of the next.

        Specials are skipped in both directions: they are numbered season 0
        and would otherwise sort before every real episode, making "next
        after S1E1" a special.
        """
        if not title.is_series or season is None or number is None:
            return None

        row = await db.scalar(
            select(Episode)
            .where(
                Episode.title_id == title.id,
                Episode.season != SPECIALS_SEASON,
                # The tuple comparison, spelled out: a later season, or the
                # same season and a later number.
                (Episode.season > season)
                | ((Episode.season == season) & (Episode.number > number)),
            )
            .order_by(Episode.season, Episode.number)
            .limit(1)
        )
        if row is None:
            return None

        return NextEpisodeRef(
            season=row.season,
            number=row.number,
            name=row.name,
            still_path=row.still_path,
            status=EpisodeStatus(row.status),
            progress_pct=row.progress_pct,
            air_date=row.air_date,
        )


class PreferencesService:
    """Reads and writes the player settings a user wants remembered."""

    @staticmethod
    async def get(db: AsyncSession, user_id: int) -> UserPreferences | None:
        """This user's preferences, or None if they've never set any."""
        return await db.scalar(
            select(UserPreferences).where(UserPreferences.user_id == user_id)
        )

    @staticmethod
    async def set(
        db: AsyncSession, user_id: int, values: dict[str, Any]
    ) -> UserPreferences:
        """
        Update the preferences a caller named, leaving the rest alone.

        A partial update rather than a replace: the player saves the caption
        size the moment it changes, and that write shouldn't clear the audio
        language the viewer picked an hour ago. Keys the caller didn't send
        are not in ``values`` at all - which is how an explicit null, meaning
        "no preference", stays tellable apart from "didn't mention it".
        """
        row = await PreferencesService.get(db, user_id)
        if row is None:
            row = UserPreferences(user_id=user_id)
            db.add(row)

        for field, value in values.items():
            setattr(row, field, value)
        row.updated_at = utcnow()

        await db.flush()
        return row


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def _title_progress(
    row: WatchProgress, media_file: MediaFile, episode: Episode | None
) -> TitleProgress:
    """One progress row as a card reports it."""
    season = episode.season if episode is not None else None
    number = episode.number if episode is not None else None

    return TitleProgress(
        media_file_id=row.media_file_id,
        position_s=row.position_s,
        duration_s=row.duration_s or media_file.duration_s,
        percent=row.percent(),
        completed=row.completed,
        season=season,
        episode=number,
        episode_label=episode_label(season, number),
        episode_name=episode.name if episode is not None else None,
        still_path=episode.still_path if episode is not None else None,
        time_left_label=time_left_label(row.position_s, row.duration_s),
        up_next=False,
    )


def _advanced(entry: TitleProgress, upcoming: NextEpisodeRef) -> TitleProgress:
    """
    The same title, repositioned onto the next episode.

    What a show looks like in Continue watching once you've finished an
    episode: no progress bar, because you haven't started this one, and the
    card says "Up next" rather than a time remaining.
    """
    return TitleProgress(
        media_file_id=entry.media_file_id,
        position_s=0.0,
        duration_s=None,
        percent=0,
        completed=False,
        season=upcoming.season,
        episode=upcoming.number,
        episode_label=episode_label(upcoming.season, upcoming.number),
        episode_name=upcoming.name,
        still_path=upcoming.still_path,
        time_left_label=None,
        up_next=True,
    )
