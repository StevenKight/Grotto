"""
titles.py

Builds the title detail payload: the stored `titles` row joined with where the
title stands on this server.

Nothing here fetches metadata. A title Grotto has no row for is not found, and
a row says whatever it said when it was written. Its availability snapshot is
refreshed from Sonarr/Radarr whenever the stored one has gone stale
(AVAILABILITY_TTL_SECONDS), so opening the same title twice in a minute costs
no calls at all.

There is deliberately no background sweep. Nothing here runs unless someone is
looking at a title. A grid of fifty badges can't be filled one title at a
time, so the browse surfaces answer every card from one shared library
snapshot instead (see app/services/library.py); the write-through cache below
is what they persist through.

Example:
    from app.services.titles import TitleService

    service = TitleService()
    detail = await service.get_detail(db, tmdb_id=603, kind=TitleKind.MOVIE)
"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    KIND_ANIME,
    NAMESPACE_MOVIE,
    NAMESPACE_TV,
    Episode,
    Title,
    TitleAvailability,
    WatchProgress,
    utcnow,
)
from app.schemas.titles import (
    Availability,
    AvailabilityEntry,
    EpisodeDetail,
    SeasonDetail,
    SeasonSummary,
    TitleDetail,
    TitleKind,
    TitleRef,
)
from app.services.availability import (
    AvailabilityService,
    AvailabilitySnapshot,
    AvailabilityStatus,
    EpisodeStatus,
    first_ready_at,
)
from app.services.library import BACKEND_ERRORS, ServerLibrary
from app.services.user_state import (
    EMPTY_USER_STATE,
    UserTitleState,
    load_user_state,
)


class TitleNotFoundError(Exception):
    """Raised when Grotto has no title with the requested id and kind."""


class TitleService:
    """Reads a title's metadata and availability, caching both."""

    def __init__(
        self,
        availability: AvailabilityService | None = None,
        library: ServerLibrary | None = None,
    ) -> None:
        self._availability = availability
        self._library = library
        settings = get_settings()
        self.availability_ttl = settings.AVAILABILITY_TTL_SECONDS

    @property
    def availability(self) -> AvailabilityService:
        if self._availability is None:
            self._availability = AvailabilityService()
        return self._availability

    @property
    def library(self) -> ServerLibrary:
        if self._library is None:
            self._library = ServerLibrary()
        return self._library

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------

    async def resolve_title(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind
    ) -> Title:
        """
        The stored `titles` row for a (tmdb_id, kind) pair.

        Movies and shows are looked up by namespace, because TMDB numbers the
        two separately. Anime can be either, so it is looked up by kind.

        Raises:
            TitleNotFoundError: Grotto has no such title.
        """
        match = {
            TitleKind.MOVIE: Title.tmdb_namespace == NAMESPACE_MOVIE,
            TitleKind.SHOW: Title.tmdb_namespace == NAMESPACE_TV,
            TitleKind.ANIME: Title.kind == KIND_ANIME,
        }[kind]
        title = await db.scalar(select(Title).where(Title.tmdb_id == tmdb_id, match))
        # shortcut: no `titles` row is a 404 (was a TMDB fetch), create rows from Sonarr/Radarr lookups with search
        if title is None:
            raise TitleNotFoundError(f"Grotto has no {kind.value} with id {tmdb_id}")
        return title

    # ------------------------------------------------------------------
    # Detail
    # ------------------------------------------------------------------

    async def get_detail(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind, user_id: int | None = None
    ) -> TitleDetail:
        """
        The whole detail page for one title.

        Args:
            user_id: Whose list and ratings to report. Omitted, the title
                comes back unsaved and unrated.

        Raises:
            TitleNotFoundError: Grotto has no such title.
        """
        title = await self.resolve_title(db, tmdb_id, kind)
        availability = await self._sync_availability(db, title)
        state = await self.user_state(db, user_id)
        seasons = await self._seasons(db, title) if title.tmdb_namespace == NAMESPACE_TV else []
        await db.commit()

        # shortcut: cast, crew, tagline, trailer, similar are empty (were TMDB), fill when TMDB returns for details
        return TitleDetail(
            **self.card_fields(title, availability, state),
            tvdb_id=title.tvdb_id,
            imdb_id=title.imdb_id,
            overview=title.overview,
            certification=title.certification,
            runtime=title.runtime,
            cast=[],
            crew=[],
            audio_languages=list(availability.audio_languages or []),
            subtitle_languages=list(availability.subtitle_languages or []),
            seasons=seasons,
            similar=[],
        )

    async def _seasons(self, db: AsyncSession, title: Title) -> list[SeasonSummary]:
        """
        The seasons the picker offers, from the stored episodes.

        Season 0 is the specials bucket. It's dropped because a picker that
        opens on "Specials" is wrong far more often than it's right.
        """
        by_season: dict[int, list[Episode]] = {}
        for episode in await self._all_stored_episodes(db, title.id):
            if episode.season != 0:
                by_season.setdefault(episode.season, []).append(episode)

        return [
            SeasonSummary(
                season_number=number,
                name=f"Season {number}",
                episode_count=len(episodes),
                air_date=min((e.air_date for e in episodes if e.air_date), default=None),
            )
            for number, episodes in sorted(by_season.items())
        ]

    async def availability_for(
        self, db: AsyncSession, refs: list[TitleRef]
    ) -> list[AvailabilityEntry]:
        """
        Where each of these titles stands right now, read rather than cached.

        What the UI polls while something is downloading. Everything else in
        here is happy with a snapshot up to a minute old; a progress bar isn't,
        which is why this is the one caller that asks the library to read again
        (see ServerLibrary.fresh_snapshot).

        One library read answers the whole batch, so polling three downloads
        costs the same as polling one. The fresh snapshot is written through to
        `title_availability` as well, so closing a detail page and landing back
        on a card shows the same number rather than an older one.

        Titles Grotto has no row for are dropped: the caller is redrawing badges it
        already has, and one bad id shouldn't cost it the rest.
        """
        if not refs:
            return []

        library = await self.library.fresh_snapshot()
        # Imported here rather than at module scope: the request service
        # resolves titles through this one, so the dependency only runs the
        # other way at call time.
        from app.services.requests import RequestService

        pending = await RequestService.pending_title_ids(db)

        entries: list[AvailabilityEntry] = []
        # Collected rather than settled per title, so one pass of the request
        # bookkeeping covers the whole batch.
        snapshots: dict[int, AvailabilitySnapshot] = {}

        for ref in refs:
            try:
                title = await self.resolve_title(db, ref.tmdb_id, ref.kind)
            except TitleNotFoundError:
                continue

            snapshot = library.snapshot_for(
                title.tmdb_namespace,
                title.tmdb_id,
                title.title,
                title.year,
                has_pending_request=title.id in pending,
            )
            row = await self.store_snapshot(
                db,
                title,
                snapshot,
                (await self.stored_availability(db, [title.id])).get(title.id),
            )
            snapshots[title.id] = snapshot

            entries.append(
                AvailabilityEntry(
                    tmdb_id=title.tmdb_id,
                    kind=TitleKind(title.kind),
                    availability=_availability_of(row),
                )
            )

        # This read is fresh, so it can be trusted to say a title has gone and
        # not merely that the snapshot in hand predates it.
        await RequestService.reconcile(db, snapshots)

        await db.commit()
        return entries

    async def get_season(
        self,
        db: AsyncSession,
        tmdb_id: int,
        kind: TitleKind,
        season_number: int,
        user_id: int | None = None,
    ) -> SeasonDetail:
        """
        One season's episodes, as Sonarr last reported them.

        Args:
            user_id: Whose watch progress to mark the rows with. Omitted, the
                episodes come back unwatched, which is right for the places
                with no user to ask about.

        Raises:
            TitleNotFoundError: Grotto has no such title or season.
        """
        title = await self.resolve_title(db, tmdb_id, kind)
        if title.tmdb_namespace != NAMESPACE_TV:
            raise TitleNotFoundError("Movies have no seasons")

        # A shared link can land here before the detail page has read the
        # episodes from Sonarr.
        await self._sync_availability(db, title)
        stored = await self._stored_episodes(db, title.id, season_number)
        if not stored:
            raise TitleNotFoundError(
                f"Grotto has no season {season_number} for series {tmdb_id}"
            )

        # shortcut: new episodes have no name, synopsis or still (were TMDB), store Sonarr's when reading them
        episodes = [
            EpisodeDetail(
                season=season_number,
                number=number,
                name=row.name,
                overview=row.overview,
                air_date=row.air_date,
                runtime=row.runtime,
                still_path=row.still_path,
                status=EpisodeStatus(row.status),
                progress_pct=row.progress_pct,
            )
            for number, row in sorted(stored.items())
        ]

        await self._mark_watched(db, title.id, season_number, episodes, user_id)
        await db.commit()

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
        title_id: int,
        season_number: int,
        episodes: list[EpisodeDetail],
        user_id: int | None,
    ) -> None:
        """
        Write this viewer's progress onto a season's episode rows.

        One query for the whole season rather than one per row. The episode
        list is where "Watched" and "24m left" appear, which is the difference
        between a season you are partway through and one you haven't started.
        """
        if user_id is None or not episodes:
            return

        # Imported here rather than at module scope: the progress service
        # reads this module's schemas, so the dependency only runs the other
        # way at call time.
        from app.services.progress import time_left_label

        result = await db.execute(
            select(Episode.number, WatchProgress)
            .join(WatchProgress, WatchProgress.episode_id == Episode.id)
            .where(
                Episode.title_id == title_id,
                Episode.season == season_number,
                WatchProgress.user_id == user_id,
            )
        )
        watched = {number: row for number, row in result.all()}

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
    # Cache writes
    # ------------------------------------------------------------------

    async def _sync_availability(self, db: AsyncSession, title: Title) -> TitleAvailability:
        """
        Return the title's availability, re-reading Sonarr/Radarr if the
        stored snapshot has aged out.
        """
        row = await db.scalar(
            select(TitleAvailability).where(TitleAvailability.title_id == title.id)
        )
        if row is not None and row.is_fresh(self.availability_ttl):
            # A library read stores a series without its episodes, and the
            # season picker is built from those, so that row isn't enough.
            if (
                title.tmdb_namespace != NAMESPACE_TV
                or row.source_id is None
                or await self._all_stored_episodes(db, title.id)
            ):
                return row

        # Imported here rather than at module scope: the request service
        # resolves titles through this one, so the dependency only runs the
        # other way at call time.
        from app.services.requests import RequestService

        # Rule 3 of the status order: a request Grotto holds but hasn't sent
        # on yet reads as `requested`, so the badge changes the moment somebody
        # presses the button rather than once Sonarr catches up.
        pending = await RequestService.pending_title_ids(db)
        snapshot = await self._read_availability(
            title, has_pending_request=title.id in pending
        )
        row = await self.store_snapshot(db, title, snapshot, row)

        if title.is_series and snapshot.episodes:
            await self._store_episode_availability(db, title.id, snapshot)

        # A requested title that has turned up - or that has since been pulled
        # out of Sonarr/Radarr - closes its requests out, which is what the
        # arrival notifications in a later slice will read. This read is the
        # title's own rather than a shared snapshot, so it can be trusted to
        # say which.
        await RequestService.reconcile(db, {title.id: snapshot})

        return row

    async def _read_availability(
        self, title: Title, *, has_pending_request: bool = False
    ) -> AvailabilitySnapshot:
        """
        Read Sonarr or Radarr for one title, off the event loop.

        Both clients are synchronous, so this hands them to a worker thread
        rather than blocking everything else the server is serving.
        """

        def _read() -> AvailabilitySnapshot:
            if title.is_series:
                return self.availability.for_series(
                    title.tvdb_id, has_pending_request=has_pending_request
                )
            return self.availability.for_movie(
                title.tmdb_id, has_pending_request=has_pending_request
            )

        try:
            return await asyncio.to_thread(_read)
        except BACKEND_ERRORS:
            # A backend that's down or unconfigured means we don't know, and
            # the honest answer is the one that offers a Request button -
            # unless somebody has already pressed it, in which case saying
            # "not on your server" would invite them to press it again.
            # `reachable` is what keeps that guess from being read as a fact
            # about the title by anything that acts on one.
            return AvailabilitySnapshot(
                status=AvailabilityStatus.REQUESTED
                if has_pending_request
                else AvailabilityStatus.MISSING,
                reachable=False,
            )

    async def store_snapshot(
        self,
        db: AsyncSession,
        title: Title,
        snapshot: AvailabilitySnapshot,
        row: TitleAvailability | None,
    ) -> TitleAvailability:
        """Write a snapshot over the stored one, preserving the arrival date."""
        now = utcnow()
        created = False
        if row is None:
            row, created = await get_or_create(
                db,
                TitleAvailability,
                defaults={"status": snapshot.status.value, "monitored": snapshot.monitored},
                title_id=title.id,
            )

        # A row we just created has no previous status to compare against,
        # which is the difference between "it became ready" and "it was
        # already ready the first time we looked".
        previous_status = None if created else row.status
        row.available_at = first_ready_at(previous_status, snapshot, row.available_at, now)
        row.source = snapshot.source
        row.source_id = snapshot.source_id
        row.status = snapshot.status.value
        row.episodes_have = snapshot.episodes_have
        row.episodes_total = snapshot.episodes_total
        row.progress_pct = snapshot.progress_pct
        # Sonarr reports a file's quality and languages per *episode*, so a
        # library read - which is per series - never carries them; only opening
        # a title, which reads its episodes, learns them. Keep what we already
        # know rather than letting a browse page's refresh erase it, because
        # nothing would ever put it back until someone opened the title again.
        if snapshot.quality or not row.quality:
            row.quality = snapshot.quality
        if snapshot.audio_languages or not row.audio_languages:
            row.audio_languages = list(snapshot.audio_languages)
        if snapshot.subtitle_languages or not row.subtitle_languages:
            row.subtitle_languages = list(snapshot.subtitle_languages)
        row.monitored = snapshot.monitored
        row.synced_at = now

        await db.flush()
        return row

    async def _store_episode_availability(
        self, db: AsyncSession, title_id: int, snapshot: AvailabilitySnapshot
    ) -> None:
        """
        Write what Sonarr says about each episode.

        Only the availability half of an episode row is written here. A name,
        synopsis, or still that is already stored is left alone.
        """
        stored = {
            (row.season, row.number): row
            for row in await self._all_stored_episodes(db, title_id)
        }
        now = utcnow()

        for episode in snapshot.episodes:
            row = stored.get((episode.season, episode.number))
            if row is None:
                row, _ = await get_or_create(
                    db,
                    Episode,
                    defaults={"status": episode.status.value, "has_file": episode.has_file},
                    title_id=title_id,
                    season=episode.season,
                    number=episode.number,
                )
            row.sonarr_episode_id = episode.sonarr_episode_id
            row.has_file = episode.has_file
            row.status = episode.status.value
            row.progress_pct = episode.progress_pct
            if episode.air_date is not None:
                row.air_date = episode.air_date
            row.synced_at = now

        await db.flush()

    async def _all_stored_episodes(self, db: AsyncSession, title_id: int) -> list[Episode]:
        result = await db.scalars(select(Episode).where(Episode.title_id == title_id))
        return list(result)

    async def _stored_episodes(
        self, db: AsyncSession, title_id: int, season: int
    ) -> dict[int, Episode]:
        result = await db.scalars(
            select(Episode).where(Episode.title_id == title_id, Episode.season == season)
        )
        return {row.number: row for row in result}

    # ------------------------------------------------------------------
    # Loading what is stored
    # ------------------------------------------------------------------

    @staticmethod
    async def user_state(db: AsyncSession, user_id: int | None) -> UserTitleState:
        """
        One user's list and ratings, loaded once and shared by every card on
        the page.

        Without a user it is the empty state, which is what makes the user
        argument optional everywhere else.
        """
        if user_id is None:
            return EMPTY_USER_STATE
        return await load_user_state(db, user_id)

    async def stored_titles(
        self, db: AsyncSession, tmdb_ids: set[int]
    ) -> dict[tuple[int, str], Title]:
        """Cached titles for a set of TMDB ids, keyed by (id, namespace)."""
        if not tmdb_ids:
            return {}
        result = await db.scalars(select(Title).where(Title.tmdb_id.in_(tmdb_ids)))
        return {(row.tmdb_id, row.tmdb_namespace): row for row in result}

    async def stored_availability(
        self, db: AsyncSession, title_ids: list[int]
    ) -> dict[int, TitleAvailability]:
        """Stored availability snapshots, keyed by title id."""
        if not title_ids:
            return {}
        result = await db.scalars(
            select(TitleAvailability).where(TitleAvailability.title_id.in_(title_ids))
        )
        return {row.title_id: row for row in result}

    # ------------------------------------------------------------------
    # Stored titles -> cards
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------

    @staticmethod
    def card_fields(
        title: Title,
        availability: TitleAvailability,
        state: UserTitleState | None = None,
    ) -> dict[str, Any]:
        """
        The TitleCard fields, shared by cards and the detail payload.

        Args:
            state: The signed-in user's list and ratings, loaded once for the
                whole page (see app/services/user_state.py). Without it the
                card says "not on your list, not rated", which is right for
                the places that genuinely have no user.
        """
        user_state = state or EMPTY_USER_STATE
        return {
            **user_state.card_fields(title.id),
            "tmdb_id": title.tmdb_id,
            "kind": TitleKind(title.kind),
            "title": title.title,
            "year": title.year,
            "poster_path": title.poster_path,
            "backdrop_path": title.backdrop_path,
            "genres": list(title.genres or []),
            "rating": title.tmdb_rating,
            "availability": _availability_of(availability),
        }


# ---------------------------------------------------------------------------
# Cache write helpers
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
    nothing - loses a race that this cache runs constantly. Two requests for
    the same uncached title both select nothing and both insert, and the
    second one violates the unique constraint. That isn't an exotic case:
    React fires every request twice in development, two people can open the
    same title at once, and a browse grid upserts dozens of titles in
    parallel.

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


# ---------------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------------


def availability_of(row: TitleAvailability | None) -> Availability:
    """
    The stored availability row as the API reports it.

    A missing row reads as `missing` rather than raising: a title nobody has
    looked at yet has no snapshot, and "not on your server" is both the honest
    answer and the one that offers a Request button.
    """
    if row is None:
        return Availability(status=AvailabilityStatus.MISSING)
    return Availability(
        status=AvailabilityStatus(row.status),
        episodes_have=row.episodes_have,
        episodes_total=row.episodes_total,
        progress_pct=row.progress_pct,
        quality=row.quality,
        available_at=row.available_at,
    )


# The old private name, kept because this module uses it in a dozen places.
_availability_of = availability_of
