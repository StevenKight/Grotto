"""
titles.py

Builds the title detail payload: TMDB metadata joined with where the title
stands on this server.

This is the write-through cache the UI reads. A title is stored in `titles`
the first time anyone touches it, and its availability snapshot is refreshed
from Sonarr/Radarr whenever the stored one has gone stale
(AVAILABILITY_TTL_SECONDS). Opening the same title twice in a minute costs
one TMDB cache hit and no calls at all.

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
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    KIND_ANIME,
    KIND_MOVIE,
    KIND_SHOW,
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
    CastMember,
    CrewCredit,
    EpisodeDetail,
    SeasonDetail,
    SeasonSummary,
    TitleCard,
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
from app.services.library import BACKEND_ERRORS, LibrarySnapshot, ServerLibrary
from app.services.tmdb import (
    TmdbClient,
    TmdbError,
    TmdbNotFoundError,
    certification_of,
    external_ids,
    genre_names,
    genre_names_from_ids,
    is_anime,
    list_entry_namespace,
    runtime_of,
    title_of,
    trailer_key,
    year_of,
)
from app.services.user_state import (
    EMPTY_USER_STATE,
    UserTitleState,
    load_user_state,
)

# How many "More like this" titles the detail page shows.
SIMILAR_LIMIT = 12
# How many names the cast list carries. The design shows four and then "more".
CAST_LIMIT = 12

# Crew jobs worth naming on the detail page. The design shows exactly one line
# ("Directed by Lena Marsh" / "Created by Dana Pryce"), so this stays short.
MOVIE_CREW_JOBS = ("Director",)


class TitleNotFoundError(Exception):
    """Raised when TMDB has no title with the requested id and kind."""


class TitleService:
    """Reads a title's metadata and availability, caching both."""

    def __init__(
        self,
        tmdb: TmdbClient | None = None,
        availability: AvailabilityService | None = None,
        library: ServerLibrary | None = None,
    ) -> None:
        self._tmdb = tmdb
        self._availability = availability
        self._library = library
        settings = get_settings()
        self.availability_ttl = settings.AVAILABILITY_TTL_SECONDS

    @property
    def tmdb(self) -> TmdbClient:
        if self._tmdb is None:
            self._tmdb = TmdbClient()
        return self._tmdb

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
    # Namespace resolution
    # ------------------------------------------------------------------

    async def resolve_namespace(self, db: AsyncSession, tmdb_id: int, kind: TitleKind) -> str:
        """
        Work out which TMDB endpoint a (tmdb_id, kind) pair refers to.

        Movies and shows map straight onto a namespace. Anime doesn't: an
        anime film is in the movie namespace and an anime series is in the TV
        namespace, and the kind alone can't say which. Grotto stores the
        namespace on every title it has seen, so the cached row answers it;
        a title nobody has opened yet is assumed to be a series, which is
        what the overwhelming majority of anime is, and the caller falls back
        to the movie namespace if TMDB 404s.
        """
        if kind is TitleKind.MOVIE:
            return NAMESPACE_MOVIE
        if kind is TitleKind.SHOW:
            return NAMESPACE_TV

        cached = await db.scalar(
            select(Title).where(Title.tmdb_id == tmdb_id, Title.kind == KIND_ANIME)
        )
        return cached.tmdb_namespace if cached else NAMESPACE_TV

    async def _fetch_payload(self, tmdb_id: int, namespace: str) -> tuple[dict[str, Any], str]:
        """
        Fetch a TMDB detail payload from one namespace.

        Returns the payload alongside the namespace it came from, so the
        caller can tell which one answered after retrying an anime guess.
        """
        try:
            if namespace == NAMESPACE_MOVIE:
                return await self.tmdb.get_movie(tmdb_id), NAMESPACE_MOVIE
            return await self.tmdb.get_show(tmdb_id), NAMESPACE_TV
        except TmdbNotFoundError:
            raise TitleNotFoundError(
                f"TMDB has no {namespace} with id {tmdb_id}"
            ) from None

    async def resolve_title(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind
    ) -> Title:
        """
        The cached `titles` row for a (tmdb_id, kind) pair, fetching it from
        TMDB if Grotto has never seen it.

        What the per-user routes need: adding something to My list, rating it,
        or requesting it all key off `title_id`, and the user can do any of
        those from a card without ever having opened the title. The full
        detail payload would be wasted on them, so this takes the summary
        route - except for shows, which need the TVDB id from external_ids
        before Sonarr can be reached at all.

        Raises:
            TitleNotFoundError: TMDB has no such title.
            TmdbError: TMDB couldn't be reached.
        """
        namespace = await self.resolve_namespace(db, tmdb_id, kind)

        cached = await db.scalar(
            select(Title).where(
                Title.tmdb_id == tmdb_id, Title.tmdb_namespace == namespace
            )
        )
        # A show hydrated from a list entry has no TVDB id, and without one
        # there is nothing to request against, so it is worth the detail call.
        if cached is not None and not (cached.is_series and cached.tvdb_id is None):
            return cached

        try:
            payload, namespace = await self._fetch_payload(tmdb_id, namespace)
        except TitleNotFoundError:
            if kind is not TitleKind.ANIME or namespace != NAMESPACE_TV:
                raise
            payload, namespace = await self._fetch_payload(tmdb_id, NAMESPACE_MOVIE)

        return await self.upsert_title(db, payload, namespace)

    # ------------------------------------------------------------------
    # Detail
    # ------------------------------------------------------------------

    async def get_detail(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind, user_id: int | None = None
    ) -> TitleDetail:
        """
        The whole detail page for one title.

        Args:
            user_id: Whose list and ratings to report on this title and on
                "More like this". Omitted, the cards come back unsaved and
                unrated.

        Raises:
            TitleNotFoundError: TMDB has no such title.
            TmdbError: TMDB couldn't be reached.
        """
        namespace = await self.resolve_namespace(db, tmdb_id, kind)

        try:
            payload, namespace = await self._fetch_payload(tmdb_id, namespace)
        except TitleNotFoundError:
            # An anime id guessed as a series and not found is probably a
            # film. Nothing else is worth a second call.
            if kind is not TitleKind.ANIME or namespace != NAMESPACE_TV:
                raise
            payload, namespace = await self._fetch_payload(tmdb_id, NAMESPACE_MOVIE)

        title = await self.upsert_title(db, payload, namespace)
        availability = await self._sync_availability(db, title)

        recommendations = (payload.get("recommendations") or {}).get("results") or []
        resolved = await self._resolve_recommendations(
            db, recommendations[:SIMILAR_LIMIT]
        )

        # One load covering the page's own title and every card on it.
        state = await self.user_state(db, user_id)
        similar = [TitleCard(**self.card_fields(t, row, state)) for t, row in resolved]

        await db.commit()

        return TitleDetail(
            **self.card_fields(title, availability, state),
            tvdb_id=title.tvdb_id,
            imdb_id=title.imdb_id,
            overview=title.overview,
            certification=title.certification,
            runtime=title.runtime,
            tagline=payload.get("tagline") or None,
            cast=_cast_from(payload),
            crew=_crew_from(payload, namespace),
            trailer_key=trailer_key(payload),
            audio_languages=list(availability.audio_languages or []),
            subtitle_languages=list(availability.subtitle_languages or []),
            seasons=_seasons_from(payload) if namespace == NAMESPACE_TV else [],
            similar=similar,
        )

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

        Titles TMDB can't place are dropped: the caller is redrawing badges it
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
            except (TitleNotFoundError, TmdbError):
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
        One season's episodes: TMDB's names, stills, and air dates joined with
        Sonarr's view of what is actually on disk.

        Args:
            user_id: Whose watch progress to mark the rows with. Omitted, the
                episodes come back unwatched, which is right for the places
                with no user to ask about.

        Raises:
            TitleNotFoundError: TMDB has no such title or season.
        """
        if kind is TitleKind.MOVIE:
            raise TitleNotFoundError("Movies have no seasons")

        namespace = await self.resolve_namespace(db, tmdb_id, kind)
        if namespace != NAMESPACE_TV:
            raise TitleNotFoundError(f"TMDB title {tmdb_id} is not a series")

        try:
            payload = await self.tmdb.get_season(tmdb_id, season_number)
        except TmdbNotFoundError:
            raise TitleNotFoundError(
                f"TMDB has no season {season_number} for series {tmdb_id}"
            ) from None

        title = await db.scalar(
            select(Title).where(
                Title.tmdb_id == tmdb_id, Title.tmdb_namespace == NAMESPACE_TV
            )
        )
        if title is None:
            # The season endpoint is reached from an open detail page, so the
            # title is normally cached already. Fetching it keeps a direct
            # link or a reloaded page working.
            show = await self.tmdb.get_show(tmdb_id)
            title = await self.upsert_title(db, show, NAMESPACE_TV)
            await self._sync_availability(db, title)

        stored = await self._stored_episodes(db, title.id, season_number)
        episodes: list[EpisodeDetail] = []

        for entry in payload.get("episodes") or []:
            number = entry.get("episode_number")
            if number is None:
                continue
            record = stored.get(number)
            air_date = _parse_date(entry.get("air_date"))
            episodes.append(
                EpisodeDetail(
                    season=season_number,
                    number=number,
                    name=entry.get("name"),
                    overview=entry.get("overview") or None,
                    air_date=air_date,
                    runtime=entry.get("runtime"),
                    still_path=entry.get("still_path"),
                    status=_episode_status(record, air_date),
                    progress_pct=record.progress_pct if record else None,
                )
            )

        await self._fill_episode_metadata(db, title.id, episodes)
        await self._mark_watched(db, title.id, season_number, episodes, user_id)
        await db.commit()

        return SeasonDetail(
            season_number=season_number,
            name=payload.get("name") or f"Season {season_number}",
            overview=payload.get("overview") or None,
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

    async def upsert_title(
        self,
        db: AsyncSession,
        payload: dict[str, Any],
        namespace: str,
        series_type: str | None = None,
    ) -> Title:
        """
        Store or refresh a title's TMDB metadata.

        Args:
            series_type: Sonarr's series type, when the caller has already
                read the library and knows it. It overrides the TMDB anime
                rule, because somebody set it by hand for the cases TMDB gets
                wrong. The detail page passes None rather than spending a
                library call before it knows the kind; the browse surfaces
                have the snapshot in hand and pass it.
        """
        ids = external_ids(payload)
        fields = {
            "kind": _kind_for(payload, namespace, series_type),
            "tvdb_id": ids.get("tvdb_id") or None,
            "imdb_id": ids.get("imdb_id") or None,
            "title": title_of(payload),
            "year": year_of(payload),
            "poster_path": payload.get("poster_path"),
            "backdrop_path": payload.get("backdrop_path"),
            "genres": genre_names(payload),
            "tmdb_rating": payload.get("vote_average"),
            "certification": certification_of(
                payload,
                "movie" if namespace == NAMESPACE_MOVIE else "tv",
                self.tmdb.region,
            ),
            "runtime": runtime_of(payload),
            "overview": payload.get("overview") or None,
            "tmdb_fetched_at": utcnow(),
        }

        # The same values seed a new row and refresh an existing one, so a
        # title that was cached from a thin list entry fills out properly
        # the first time someone opens it.
        title, created = await get_or_create(
            db, Title, defaults=fields, tmdb_id=payload["id"], tmdb_namespace=namespace
        )
        if not created:
            for key, value in fields.items():
                setattr(title, key, value)
            await db.flush()

        return title

    async def _sync_availability(self, db: AsyncSession, title: Title) -> TitleAvailability:
        """
        Return the title's availability, re-reading Sonarr/Radarr if the
        stored snapshot has aged out.
        """
        row = await db.scalar(
            select(TitleAvailability).where(TitleAvailability.title_id == title.id)
        )
        if row is not None and row.is_fresh(self.availability_ttl):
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

        Only the availability half of an episode row is written here. The
        name, synopsis, still, and air date are TMDB's, and arrive when a
        season is actually opened.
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

    async def _fill_episode_metadata(
        self, db: AsyncSession, title_id: int, episodes: list[EpisodeDetail]
    ) -> None:
        """Store TMDB's half of an episode row the first time a season is opened."""
        stored = {
            (row.season, row.number): row
            for row in await self._all_stored_episodes(db, title_id)
        }
        now = utcnow()

        for episode in episodes:
            row = stored.get((episode.season, episode.number))
            if row is None:
                row, _ = await get_or_create(
                    db,
                    Episode,
                    defaults={"status": episode.status.value, "has_file": False},
                    title_id=title_id,
                    season=episode.season,
                    number=episode.number,
                )
            row.name = episode.name
            row.overview = episode.overview
            row.air_date = episode.air_date
            row.runtime = episode.runtime
            row.still_path = episode.still_path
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
    # Recommendations
    # ------------------------------------------------------------------

    async def _resolve_recommendations(
        self, db: AsyncSession, entries: list[dict[str, Any]]
    ) -> list[tuple[Title, TitleAvailability]]:
        """
        "More like this", with availability from the cache where it is fresh
        and one library read where it isn't.

        Returns the rows rather than finished cards, so the caller can load
        the viewer's list and ratings for these titles and its own in a single
        query instead of one per card.
        """
        if not entries:
            return []

        wanted: list[tuple[dict[str, Any], str]] = [
            (entry, list_entry_namespace(entry))
            for entry in entries
            if entry.get("id") is not None
        ]

        titles = await self.stored_titles(db, {entry["id"] for entry, _ in wanted})
        snapshots = await self.stored_availability(db, [t.id for t in titles.values()])

        def is_fresh(title: Title | None) -> bool:
            if title is None:
                return False
            row = snapshots.get(title.id)
            return row is not None and row.is_fresh(self.availability_ttl)

        # One library read covers every stale card on the page, so a cold
        # cache costs two calls rather than two per recommendation.
        needs_read = any(not is_fresh(titles.get((e["id"], ns))) for e, ns in wanted)
        library = await self.library.snapshot() if needs_read else None

        resolved: list[tuple[Title, TitleAvailability]] = []
        for entry, namespace in wanted:
            title = titles.get((entry["id"], namespace))
            if title is None:
                title = await self.upsert_list_entry(db, entry, namespace)
                titles[(entry["id"], namespace)] = title

            row = snapshots.get(title.id)
            if library is not None and not (
                row is not None and row.is_fresh(self.availability_ttl)
            ):
                snapshot = library.snapshot_for(
                    namespace, title.tmdb_id, title.title, title.year
                )
                row = await self.store_snapshot(db, title, snapshot, row)
                snapshots[title.id] = row

            if row is None:
                continue
            resolved.append((title, row))

        return resolved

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

    async def upsert_list_entry(
        self,
        db: AsyncSession,
        entry: dict[str, Any],
        namespace: str,
        genres: list[str] | None = None,
    ) -> Title:
        """
        Store a title we've only seen as a list entry.

        List entries carry genre ids rather than names and no external ids,
        so the row is thinner than one built from a detail payload. Opening
        the title fills in the rest.

        Args:
            genres: Genre *names*, when the caller has TMDB's genre map and
                has already translated the entry's ids. Without it the row
                gets no genres, because the ids alone mean nothing on a card.
        """
        title, _ = await get_or_create(
            db,
            Title,
            defaults={
                "kind": _kind_for(entry, namespace, None),
                "title": title_of(entry),
                "year": year_of(entry),
                "poster_path": entry.get("poster_path"),
                "backdrop_path": entry.get("backdrop_path"),
                "genres": genres if genres is not None else genre_names(entry),
                "tmdb_rating": entry.get("vote_average"),
                "overview": entry.get("overview") or None,
                "tmdb_fetched_at": utcnow(),
            },
            tmdb_id=entry["id"],
            tmdb_namespace=namespace,
        )
        return title

    # ------------------------------------------------------------------
    # TMDB list entries -> cards
    # ------------------------------------------------------------------

    async def genre_map(self, namespace: str) -> dict[int, str]:
        """TMDB's genres for a namespace, or nothing if TMDB is unreachable."""
        try:
            return await self.tmdb.genres(namespace)
        except TmdbError:
            return {}

    async def cards_for_entries(
        self,
        db: AsyncSession,
        entries: list[dict[str, Any]],
        library: LibrarySnapshot,
        state: UserTitleState | None = None,
    ) -> list[TitleCard]:
        """
        Cards for TMDB list entries - a discovery row, a search result page, a
        person's credits.

        A list entry already carries everything a card draws, so none of these
        costs a detail call. Only the genre *names* have to be looked up,
        because lists carry ids - and that lookup is one cached call per
        namespace, however many entries there are.

        Availability comes from the caller's library snapshot rather than a
        lookup per title, which is what keeps a page of fifty results to one
        Sonarr/Radarr read (see app/services/library.py).

        A snapshot the cache already holds and still considers fresh wins over
        the library's view of the same title, because the library snapshot can
        be up to LIBRARY_TTL_SECONDS old while a stored row is at most
        AVAILABILITY_TTL_SECONDS old. Writing it anyway is what made a download
        that had just been watched to 100% on the detail page fall back to the
        percentage the last library read happened to catch.

        A title somebody has an open request for is also never written *down*
        to missing from here, however stale its row. A request deliberately
        backdates the row it writes so the next real read refreshes it, and
        this is not a real read - it is a snapshot that can predate the add.
        Letting it win left the title reading "Not on server" with a request
        still open behind it, which is a card that can't recover: nothing
        would call it transient again, so nothing would ever look it up and
        settle the request either way. Only the per-title read and the
        availability poll are allowed to reach that conclusion.
        """
        cards: list[TitleCard] = []
        maps: dict[str, dict[int, str]] = {}

        # Imported here rather than at module scope: the request service
        # resolves titles through this one, so the dependency only runs the
        # other way at call time.
        from app.services.requests import RequestService

        awaited = await RequestService.open_title_ids(db)

        for entry in entries:
            namespace = list_entry_namespace(entry)
            if namespace not in maps:
                maps[namespace] = await self.genre_map(namespace)

            title = await self.upsert_list_entry(
                db, entry, namespace, genres=genre_names_from_ids(entry, maps[namespace])
            )
            row = (await self.stored_availability(db, [title.id])).get(title.id)
            if row is None or not row.is_fresh(self.availability_ttl):
                snapshot = library.snapshot_for(
                    namespace, title.tmdb_id, title.title, title.year
                )
                if not (row is not None and title.id in awaited and snapshot.is_off_server):
                    row = await self.store_snapshot(db, title, snapshot, row)
            cards.append(TitleCard(**self.card_fields(title, row, state)))

        return cards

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


def _kind_for(payload: dict[str, Any], namespace: str, sonarr_series_type: str | None) -> str:
    """Which category page a title belongs on."""
    if is_anime(payload, sonarr_series_type):
        return KIND_ANIME
    return KIND_MOVIE if namespace == NAMESPACE_MOVIE else KIND_SHOW


def _parse_date(raw: str | None) -> date | None:
    """TMDB dates are YYYY-MM-DD, and empty strings when unknown."""
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _episode_status(record: Episode | None, air_date: date | None) -> EpisodeStatus:
    """
    An episode's state, preferring what Sonarr last told us.

    With nothing stored - a show that isn't in Sonarr at all - the air date is
    all we have, and it still separates "hasn't aired" from "missing", which
    is the difference between a Notify me button and a Request one.
    """
    if record is not None:
        return EpisodeStatus(record.status)
    if air_date is not None and air_date > date.today():
        return EpisodeStatus.UPCOMING
    return EpisodeStatus.MISSING


def _cast_from(payload: dict[str, Any]) -> list[CastMember]:
    """Top-billed cast, in TMDB's order."""
    cast = (payload.get("credits") or {}).get("cast") or []
    return [
        CastMember(
            name=person["name"],
            character=person.get("character") or None,
            profile_path=person.get("profile_path"),
        )
        for person in cast[:CAST_LIMIT]
        if person.get("name")
    ]


def _crew_from(payload: dict[str, Any], namespace: str) -> list[CrewCredit]:
    """
    The one crew line the design shows: a film's director, a show's creator.
    """
    if namespace == NAMESPACE_TV:
        return [
            CrewCredit(name=person["name"], job="Creator")
            for person in payload.get("created_by") or []
            if person.get("name")
        ]

    crew = (payload.get("credits") or {}).get("crew") or []
    seen: set[str] = set()
    credits: list[CrewCredit] = []
    for person in crew:
        if person.get("job") not in MOVIE_CREW_JOBS or not person.get("name"):
            continue
        if person["name"] in seen:
            continue
        seen.add(person["name"])
        credits.append(CrewCredit(name=person["name"], job=person["job"]))
    return credits


def _seasons_from(payload: dict[str, Any]) -> list[SeasonSummary]:
    """
    The seasons the picker offers.

    Season 0 is TMDB's specials bucket. It's dropped because Sonarr counts it
    separately too, and a picker that opens on "Specials" is wrong far more
    often than it's right.
    """
    seasons: list[SeasonSummary] = []
    for season in payload.get("seasons") or []:
        number = season.get("season_number")
        if number is None or number == 0:
            continue
        seasons.append(
            SeasonSummary(
                season_number=number,
                name=season.get("name") or f"Season {number}",
                episode_count=season.get("episode_count") or 0,
                air_date=_parse_date(season.get("air_date")),
                poster_path=season.get("poster_path"),
            )
        )
    return seasons
