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
    await service.save(db, 1, FileId.parse("movie-603-7"), position_s=812, duration_s=5175)
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import add_or_find
from app.db.models import (
    UserPreferences,
    WatchProgress,
    utcnow,
)
from app.schemas.titles import TitleKind, TitleProgress
from app.services.availability import AvailabilitySnapshot, EpisodeAvailability
from app.services.library import (
    LibraryEntry,
    LibrarySnapshot,
    ServerLibrary,
    Title,
    TitleKey,
    TitleNotFoundError,
)
from app.services.stream import FileId

# Season 0 is the specials bucket. It is never what "the next episode" means:
# finishing S1E8 should offer S2E1, not a making-of featurette.
SPECIALS_SEASON = 0


def episode_label(season: int, number: int) -> str:
    """"S2 · E4"."""
    return f"S{season} · E{number}"


def find_episode(
    episodes: list[EpisodeAvailability], season: int | None, number: int | None
) -> EpisodeAvailability | None:
    return next((e for e in episodes if (e.season, e.number) == (season, number)), None)


def next_episode(
    episodes: list[EpisodeAvailability], season: int, number: int
) -> EpisodeAvailability | None:
    """
    The episode after this one, or None at the end of the show.

    Returned whether or not it is playable: the player says different things
    about an episode that is ready, missing, or not out yet. ``episodes`` is in
    season order, so the last of a season leads into the first of the next.
    Specials are skipped.
    """
    return next(
        (
            e
            for e in episodes
            if e.season != SPECIALS_SEASON and (e.season, e.number) > (season, number)
        ),
        None,
    )


async def check_playable(library: ServerLibrary, file_id: FileId) -> None:
    """
    That the server has the film or episode a file id names, or can't say.

    Raises:
        TitleNotFoundError: It has no such thing.
    """
    snapshot = await library.snapshot()
    if not snapshot.was_read(file_id.namespace):
        return
    entry = snapshot.entries.get((file_id.namespace, file_id.external_id))
    if entry is not None:
        episodes = (await library.with_episodes(entry)).episodes
        if not episodes or find_episode(episodes, file_id.season, file_id.episode):
            return
    raise TitleNotFoundError(f"There is no file {file_id} here")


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
        file_id: FileId,
        position_s: float,
        duration_s: float | None = None,
    ) -> WatchProgress | None:
        """
        Record where a viewer stopped.

        Called every ten seconds while playing and again on pause and close,
        so this is the hottest write in the app.

        Returns the row, or None when the position was too early to be worth
        remembering and nothing was written.
        """
        position = max(0.0, position_s)
        row = await self.for_file(db, user_id, file_id)
        length = duration_s or (row.duration_s if row else None)

        finished = bool(length) and position / length * 100 >= self.complete_pct

        # Too early to mean anything - unless there is already a row, in which
        # case the viewer has deliberately scrubbed back to the start and that
        # is worth keeping.
        if position < self.min_seconds and row is None and not finished:
            return None

        if row is None:
            new = WatchProgress(
                user_id=user_id,
                namespace=file_id.namespace,
                external_id=file_id.external_id,
                season=file_id.season,
                episode=file_id.episode,
                position_s=position,
                duration_s=length,
                completed=finished,
            )
            row = await add_or_find(db, new, lambda: self.for_file(db, user_id, file_id))
            if row is new:
                return row

        # Already there, or another save made it first.
        row.position_s = position
        if length:
            row.duration_s = length
        row.completed = self._completed_after(row.completed, finished, position)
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
        self, db: AsyncSession, user_id: int, file_id: FileId
    ) -> None:
        """
        Forget a file's progress, for "Start over".

        Deletes the row rather than zeroing it, so the title leaves Continue
        watching rather than sitting in it at 0%.
        """
        row = await self.for_file(db, user_id, file_id)
        if row is not None:
            await db.delete(row)
            await db.flush()

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def for_file(
        self, db: AsyncSession, user_id: int, file_id: FileId
    ) -> WatchProgress | None:
        """Progress through the film or episode a file is a copy of."""
        return await db.scalar(
            select(WatchProgress).where(
                WatchProgress.user_id == user_id,
                WatchProgress.namespace == file_id.namespace,
                WatchProgress.external_id == file_id.external_id,
                WatchProgress.season == file_id.season,
                WatchProgress.episode == file_id.episode,
            )
        )

    async def resume_position(
        self, db: AsyncSession, user_id: int, file_id: FileId
    ) -> float:
        """
        Where playback should start.

        Zero for something finished: pressing Play on a film you watched means
        watching it again, not seeing the last ninety seconds of it.
        """
        row = await self.for_file(db, user_id, file_id)
        if row is None or row.completed:
            return 0.0
        return row.position_s

    @staticmethod
    async def _latest(db: AsyncSession, user_id: int) -> dict[TitleKey, WatchProgress]:
        """The most recent progress in each title, most recent title first."""
        rows = await db.scalars(
            select(WatchProgress)
            .where(WatchProgress.user_id == user_id)
            .order_by(WatchProgress.updated_at.desc())
        )
        latest: dict[TitleKey, WatchProgress] = {}
        for row in rows:
            latest.setdefault(row.title_key, row)
        return latest

    async def by_title(
        self, db: AsyncSession, user_id: int
    ) -> dict[TitleKey, TitleProgress]:
        """
        The progress to show on each title's card.

        One per title: a card shows where you are in the *show*, which is the
        most recently touched episode of it. Loaded for the whole page at once,
        like the rest of the per-user card state (see
        app/services/user_state.py).
        """
        latest = await self._latest(db, user_id)
        return {key: _title_progress(row) for key, row in latest.items()}

    async def episode_to_play(
        self,
        db: AsyncSession,
        user_id: int,
        key: TitleKey,
        episodes: list[EpisodeAvailability],
    ) -> EpisodeAvailability | None:
        """
        The episode Play opens on a show, of those on the server: the one after
        the last this viewer finished, else the last they watched, else the first.
        """
        choices = [e for e in episodes if e.season != SPECIALS_SEASON]
        row = (await self._latest(db, user_id)).get(key)
        if row is not None:
            choices.insert(0, find_episode(episodes, row.season, row.episode))
            if row.completed:
                choices.insert(0, next_episode(episodes, row.season, row.episode))
        return next((e for e in choices if e is not None and e.has_file), None)

    async def continue_watching(
        self,
        db: AsyncSession,
        user_id: int,
        library: ServerLibrary,
        snapshot: LibrarySnapshot,
        kind: TitleKind | None = None,
    ) -> list[tuple[Title, AvailabilitySnapshot, TitleProgress]]:
        """
        The Continue watching row: what this viewer is partway through.

        Most-recent first. Left out: a finished film, a show whose final
        episode is finished, and anything Sonarr/Radarr no longer has.

        A finished episode with another one after it stays in, and the row
        shows that next episode - which is the whole point of the row for a
        series. Whether the next episode is actually on the server is left to
        the card: an episode still downloading is worth seeing in the row,
        because that is how you find out it is coming.
        """
        started: list[tuple[LibraryEntry, WatchProgress]] = []
        for key, row in (await self._latest(db, user_id)).items():
            entry = snapshot.entries.get(key)
            if entry is None or (kind is not None and entry.title.kind != kind.value):
                continue
            if row.completed and not entry.title.is_series:
                continue
            started.append((entry, row))
        await db.commit()  # Not held while the episodes are read.

        # A show costs a Sonarr read for its episodes, so only as many as the
        # row needs are asked about, a rowful at a time.
        found: list[tuple[Title, AvailabilitySnapshot, TitleProgress]] = []
        for start in range(0, len(started), self.continue_limit):
            batch = started[start : start + self.continue_limit]
            details = await library.with_all_episodes([entry for entry, _ in batch])
            for (entry, row), detail in zip(batch, details, strict=True):
                progress = _positioned(row, detail.episodes)
                if progress is not None:
                    found.append((entry.title, entry.snapshot, progress))
            if len(found) >= self.continue_limit:
                break

        return found[: self.continue_limit]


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
            row = await add_or_find(
                db,
                UserPreferences(user_id=user_id),
                lambda: PreferencesService.get(db, user_id),
            )

        for field, value in values.items():
            setattr(row, field, value)
        row.updated_at = utcnow()

        await db.flush()
        return row


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def _title_progress(
    row: WatchProgress, episode: EpisodeAvailability | None = None
) -> TitleProgress:
    """One progress row as a card reports it."""
    # Films are stored as season 0, episode 0. A special is season 0 too, but
    # its episodes start at 1.
    is_episode = row.episode > 0
    return TitleProgress(
        position_s=row.position_s,
        duration_s=row.duration_s,
        percent=row.percent(),
        completed=row.completed,
        season=row.season if is_episode else None,
        episode=row.episode if is_episode else None,
        episode_label=episode_label(row.season, row.episode) if is_episode else None,
        episode_name=episode.name if episode else None,
        still_path=episode.still_path if episode else None,
        time_left_label=time_left_label(row.position_s, row.duration_s),
        up_next=False,
    )


def _positioned(
    row: WatchProgress, episodes: list[EpisodeAvailability]
) -> TitleProgress | None:
    """
    Where a title stands in Continue watching, or None if it is finished.

    A finished episode becomes the one after it, with no progress bar because
    it hasn't been started.
    """
    if not row.completed:
        return _title_progress(row, find_episode(episodes, row.season, row.episode))

    upcoming = next_episode(episodes, row.season, row.episode)
    if upcoming is None:
        return None
    return TitleProgress(
        position_s=0.0,
        percent=0,
        completed=False,
        season=upcoming.season,
        episode=upcoming.number,
        episode_label=episode_label(upcoming.season, upcoming.number),
        episode_name=upcoming.name,
        still_path=upcoming.still_path,
        up_next=True,
    )
