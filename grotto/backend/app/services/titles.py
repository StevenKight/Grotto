"""
titles.py

Builds the title detail payload and the card every other surface shows.

Titles come from Sonarr and Radarr through app/services/library.py. What the
database adds is about people: who asked for a title, saved it, rated it, or
watched some of it.

Example:
    from app.services.titles import TitleService

    service = TitleService()
    detail = await service.get_detail(db, ("movie", 603))
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import WatchProgress
from app.schemas.titles import (
    Availability,
    AvailabilityEntry,
    EpisodeDetail,
    SeasonDetail,
    SeasonSummary,
    TitleDetail,
    TitleKind,
)
from app.services.availability import (
    AvailabilitySnapshot,
    EpisodeAvailability,
    EpisodeStatus,
)
from app.services.library import (
    ServerLibrary,
    Title,
    TitleKey,
    TitleNotFoundError,
    with_request,
)
from app.services.user_state import (
    EMPTY_USER_STATE,
    UserTitleState,
    load_user_state,
)


class TitleService:
    """Reads a title's details, episodes and availability."""

    def __init__(self, library: ServerLibrary | None = None) -> None:
        self._library = library

    @property
    def library(self) -> ServerLibrary:
        if self._library is None:
            self._library = ServerLibrary()
        return self._library

    # ------------------------------------------------------------------
    # Detail
    # ------------------------------------------------------------------

    async def get_detail(
        self, db: AsyncSession, key: TitleKey, user_id: int | None = None
    ) -> TitleDetail:
        """
        The whole detail page for one title.

        Args:
            user_id: Whose list and ratings to report. Omitted, the title
                comes back unsaved and unrated.

        Raises:
            TitleNotFoundError: There is no such title.
            LibraryUnavailableError: Sonarr/Radarr couldn't be asked.
        """
        # Imported here rather than at module scope: the request service
        # imports this one, so the dependency only runs the other way at call
        # time.
        from app.services.requests import RequestService

        title, snapshot, age_seconds = await self._read(key)
        await RequestService.reconcile(db, {key: snapshot}, age_seconds)
        requested = await RequestService.open_by_title(db)
        state = await self.user_state(db, user_id)
        await db.commit()

        # shortcut: cast, crew, tagline, trailer, similar are empty (were TMDB), fill when TMDB returns for details
        return TitleDetail(
            **self.card_fields(title, with_request(snapshot, requested.get(key)), state),
            imdb_id=title.imdb_id,
            overview=title.overview,
            certification=title.certification,
            runtime=title.runtime,
            cast=[],
            crew=[],
            audio_languages=snapshot.audio_languages,
            subtitle_languages=snapshot.subtitle_languages,
            seasons=_seasons(snapshot.episodes),
            similar=[],
        )

    async def _read(self, key: TitleKey) -> tuple[Title, AvailabilitySnapshot, float]:
        """A title, where it stands with its episodes read, and how old that is."""
        library = await self.library.recent_snapshot()
        title = await self.library.title(key)
        snapshot = library.availability(key)
        entry = library.entries.get(key)
        if entry is not None and snapshot.reachable:
            snapshot = await self.library.with_episodes(entry)
        return title, snapshot, library.age_seconds

    async def availability_for(
        self, db: AsyncSession, keys: list[TitleKey]
    ) -> list[AvailabilityEntry]:
        """
        Where each of these titles stands right now, read rather than cached.

        What the UI polls while something is downloading, so it is the one
        caller that asks the library to read again. One read answers the whole
        batch.
        """
        if not keys:
            return []

        from app.services.requests import RequestService

        library = await self.library.fresh_snapshot()
        snapshots = {key: library.availability(key) for key in keys}
        await RequestService.reconcile(db, snapshots, library.age_seconds)
        requested = await RequestService.open_by_title(db)
        await db.commit()

        return [
            AvailabilityEntry(
                title_id="-".join(map(str, key)),
                availability=availability_of(with_request(snapshot, requested.get(key))),
            )
            for key, snapshot in snapshots.items()
        ]

    async def get_season(
        self,
        db: AsyncSession,
        key: TitleKey,
        season_number: int,
        user_id: int | None = None,
    ) -> SeasonDetail:
        """
        One season's episodes, as Sonarr reports them.

        Args:
            user_id: Whose watch progress to mark the rows with. Omitted, the
                episodes come back unwatched.

        Raises:
            TitleNotFoundError: There is no such title or season.
            LibraryUnavailableError: Sonarr couldn't be asked.
        """
        _, snapshot, _ = await self._read(key)
        episodes = [
            EpisodeDetail(
                season=e.season,
                number=e.number,
                name=e.name,
                overview=e.overview,
                air_date=e.air_date,
                runtime=e.runtime,
                still_path=e.still_path,
                status=e.status,
                progress_pct=e.progress_pct,
            )
            for e in snapshot.episodes
            if e.season == season_number
        ]
        if not episodes:
            raise TitleNotFoundError(f"There is no season {season_number} here")

        await self._mark_watched(db, key, season_number, episodes, user_id)

        return SeasonDetail(
            season_number=season_number,
            name=f"Season {season_number}",
            episodes_have=sum(1 for e in episodes if e.status is EpisodeStatus.READY),
            episodes_total=len(episodes),
            episodes=episodes,
        )

    @staticmethod
    async def _mark_watched(
        db: AsyncSession,
        key: TitleKey,
        season_number: int,
        episodes: list[EpisodeDetail],
        user_id: int | None,
    ) -> None:
        """
        Write this viewer's progress onto a season's episodes, in one query.
        """
        if user_id is None:
            return

        # Imported here rather than at module scope: the progress service
        # reads this module's schemas, so the dependency only runs the other
        # way at call time.
        from app.services.progress import time_left_label

        rows = await db.scalars(
            select(WatchProgress).where(
                WatchProgress.user_id == user_id,
                WatchProgress.namespace == key[0],
                WatchProgress.external_id == key[1],
                WatchProgress.season == season_number,
            )
        )
        watched = {row.episode: row for row in rows}

        for episode in episodes:
            row = watched.get(episode.number)
            if row is None:
                continue
            episode.watched = row.completed
            episode.watch_percent = row.percent()
            episode.time_left_label = (
                None if row.completed else time_left_label(row.position_s, row.duration_s)
            )

    # ------------------------------------------------------------------
    # Cards
    # ------------------------------------------------------------------

    @staticmethod
    async def user_state(db: AsyncSession, user_id: int | None) -> UserTitleState:
        """
        One user's list and ratings, loaded once and shared by every card on
        the page. Without a user it is the empty state.
        """
        if user_id is None:
            return EMPTY_USER_STATE
        return await load_user_state(db, user_id)

    @staticmethod
    def card_fields(
        title: Title,
        availability: AvailabilitySnapshot,
        state: UserTitleState = EMPTY_USER_STATE,
    ) -> dict[str, Any]:
        """
        The TitleCard fields, shared by cards and the detail payload.

        Args:
            state: The signed-in user's list and ratings, loaded once for the
                whole page (see app/services/user_state.py).
        """
        return {
            **state.card_fields(title.key),
            "title_id": title.title_id,
            "kind": TitleKind(title.kind),
            "title": title.title,
            "year": title.year,
            "poster_path": title.poster_path,
            "backdrop_path": title.backdrop_path,
            "genres": title.genres,
            "rating": title.rating,
            "availability": availability_of(availability),
        }


# ---------------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------------


def _seasons(episodes: list[EpisodeAvailability]) -> list[SeasonSummary]:
    """
    The seasons the picker offers.

    Season 0 is the specials bucket. It's dropped because a picker that opens
    on "Specials" is wrong far more often than it's right.
    """
    by_season: dict[int, list[EpisodeAvailability]] = {}
    for episode in episodes:
        if episode.season != 0:
            by_season.setdefault(episode.season, []).append(episode)

    return [
        SeasonSummary(
            season_number=number,
            name=f"Season {number}",
            episode_count=len(members),
            air_date=min((e.air_date for e in members if e.air_date), default=None),
        )
        for number, members in sorted(by_season.items())
    ]


def availability_of(snapshot: AvailabilitySnapshot) -> Availability:
    """A snapshot as the API reports it."""
    return Availability(
        status=snapshot.status,
        episodes_have=snapshot.episodes_have,
        episodes_total=snapshot.episodes_total,
        progress_pct=snapshot.progress_pct,
        quality=snapshot.quality,
        available_at=snapshot.available_at,
    )


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


async def get_or_create(
    db: AsyncSession,
    model: type[Any],
    defaults: dict[str, Any] | None = None,
    **keys: Any,
) -> tuple[Any, bool]:
    """
    Fetch a row by its natural key, inserting it if it isn't there yet.
    Returns the row and whether this call is the one that created it.

    The obvious version of this - select, and insert when the select finds
    nothing - loses a race. Two requests for the same new row both select
    nothing and both insert, and the second one violates the unique
    constraint. That isn't an exotic case: React fires every request twice in
    development, and two people can press Play on the same film at once.

    So the insert is attempted inside a savepoint. If someone else got there
    first, the savepoint rolls back on its own - leaving the surrounding
    transaction intact, which a plain failed flush would not - and the row
    they inserted is returned instead. Losing the race is a normal outcome
    here, not an error: both callers wanted the row to exist, and it does.

    `defaults` seeds the columns that can't be null, so the insert is valid
    on its own; the caller still overwrites them afterwards.
    """
    statement = select(model).filter_by(**keys)

    row = await db.scalar(statement)
    if row is not None:
        return row, False

    row = model(**keys, **(defaults or {}))
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
        return row, True
    except IntegrityError:
        # Rolling the savepoint back has already dropped the pending row
        # from the session, so there is nothing to clean up by hand.
        existing = await db.scalar(statement)
        if existing is None:
            # The conflict wasn't this key, so it isn't ours to absorb.
            raise
        return existing, False
