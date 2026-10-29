"""
titles.py

Builds the title detail payload: TMDB metadata joined with where the title
stands on this server.

This is the write-through cache the UI reads. A title is stored in `titles`
the first time anyone touches it, and its availability snapshot is refreshed
from Sonarr/Radarr whenever the stored one has gone stale
(AVAILABILITY_TTL_SECONDS). Opening the same title twice in a minute costs
one TMDB cache hit and no calls at all.

There is deliberately no background sweep yet. Nothing here runs unless
someone is looking at a title, which is enough while the detail page is the
only surface. The browse slice adds a scheduled sync, because a grid of fifty
badges can't be filled one title at a time.

Example:
    from app.services.titles import TitleService

    service = TitleService()
    detail = await service.get_detail(db, tmdb_id=603, kind=TitleKind.MOVIE)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
from typing import Any

from requests import RequestException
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
    utcnow,
)
from app.schemas.titles import (
    Availability,
    CastMember,
    CrewCredit,
    EpisodeDetail,
    SeasonDetail,
    SeasonSummary,
    TitleCard,
    TitleDetail,
    TitleKind,
)
from app.services.availability import (
    AvailabilityService,
    AvailabilitySnapshot,
    AvailabilityStatus,
    EpisodeStatus,
    first_ready_at,
    resolve_movie,
    resolve_series,
)
from app.services.radarr import MovieResult, RadarrClient, RadarrError
from app.services.sonarr import SeriesResult, SonarrClient, SonarrError
from app.services.tmdb import (
    TmdbClient,
    TmdbNotFoundError,
    certification_of,
    external_ids,
    genre_names,
    is_anime,
    runtime_of,
    title_of,
    trailer_key,
    year_of,
)

# How many "More like this" titles the detail page shows.
SIMILAR_LIMIT = 12
# How many names the cast list carries. The design shows four and then "more".
CAST_LIMIT = 12

# Crew jobs worth naming on the detail page. The design shows exactly one line
# ("Directed by Lena Marsh" / "Created by Dana Pryce"), so this stays short.
MOVIE_CREW_JOBS = ("Director",)

# Everything that can go wrong reaching Sonarr or Radarr: their own errors, a
# connection that never opened, and a client that was never configured with a
# key. None of them should take a detail page down - the metadata is still
# worth showing, and the title just reads as not on the server.
BACKEND_ERRORS = (SonarrError, RadarrError, RequestException, ValueError)


class TitleNotFoundError(Exception):
    """Raised when TMDB has no title with the requested id and kind."""


@dataclass
class _LibraryIndex:
    """
    The Sonarr and Radarr libraries, indexed for availability lookups.

    Built once per request and reused for every title on the page. The main
    title is always resolved exactly, by TMDB id into Radarr or TVDB id into
    Sonarr. This index exists for the recommendations, where resolving each
    one exactly would mean a TMDB external_ids call per card.

    Movies index cleanly: Radarr stores the TMDB id. Sonarr is keyed by TVDB
    id, and only newer versions carry a tmdbId as well, so shows fall back to
    matching on title and year. That fallback can miss a remake sharing a
    title and year with its original, which is the right trade for a row of
    suggestions: a wrong badge on a recommendation is recoverable, and
    opening the title resolves it exactly.
    """

    movies_by_tmdb: dict[int, MovieResult]
    series_by_tmdb: dict[int, SeriesResult]
    series_by_title_year: dict[tuple[str, int | None], SeriesResult]

    @classmethod
    def build(cls, sonarr: SonarrClient, radarr: RadarrClient) -> _LibraryIndex:
        movies_by_tmdb: dict[int, MovieResult] = {}
        series_by_tmdb: dict[int, SeriesResult] = {}
        series_by_title_year: dict[tuple[str, int | None], SeriesResult] = {}

        # A library that can't be reached shouldn't take the page down with
        # it: the titles it would have matched fall through to "not on
        # server", which is what the user sees today anyway.
        try:
            for movie in radarr.get_library_movies():
                movies_by_tmdb[movie.tmdb_id] = movie
        except BACKEND_ERRORS:
            pass

        try:
            for series in sonarr.get_library_series():
                tmdb_id = series.raw.get("tmdbId")
                if tmdb_id:
                    series_by_tmdb[tmdb_id] = series
                series_by_title_year[(series.title.casefold(), series.year)] = series
        except BACKEND_ERRORS:
            pass

        return cls(movies_by_tmdb, series_by_tmdb, series_by_title_year)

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


class TitleService:
    """Reads a title's metadata and availability, caching both."""

    def __init__(
        self,
        tmdb: TmdbClient | None = None,
        availability: AvailabilityService | None = None,
    ) -> None:
        self._tmdb = tmdb
        self._availability = availability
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

    # ------------------------------------------------------------------
    # Detail
    # ------------------------------------------------------------------

    async def get_detail(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind
    ) -> TitleDetail:
        """
        The whole detail page for one title.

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

        title = await self._upsert_title(db, payload, namespace)
        availability = await self._sync_availability(db, title)

        recommendations = (payload.get("recommendations") or {}).get("results") or []
        similar = await self._cards_for_recommendations(db, recommendations[:SIMILAR_LIMIT])

        await db.commit()

        return TitleDetail(
            **self._card_fields(title, availability),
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

    async def get_season(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind, season_number: int
    ) -> SeasonDetail:
        """
        One season's episodes: TMDB's names, stills, and air dates joined with
        Sonarr's view of what is actually on disk.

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
            title = await self._upsert_title(db, show, NAMESPACE_TV)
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
        await db.commit()

        return SeasonDetail(
            season_number=season_number,
            name=payload.get("name") or f"Season {season_number}",
            overview=payload.get("overview") or None,
            episodes_have=sum(1 for e in episodes if e.status is EpisodeStatus.READY),
            episodes_total=len(episodes),
            episodes=episodes,
        )

    # ------------------------------------------------------------------
    # Cache writes
    # ------------------------------------------------------------------

    async def _upsert_title(
        self, db: AsyncSession, payload: dict[str, Any], namespace: str
    ) -> Title:
        """Store or refresh a title's TMDB metadata."""
        ids = external_ids(payload)
        fields = {
            # Sonarr's own series type can override the TMDB anime rule, but
            # reading it costs a library call before we know the kind. The
            # TMDB rule stands alone here; the browse slice reads the library
            # anyway and is where the override belongs.
            "kind": _kind_for(payload, namespace, None),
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

        snapshot = await self._read_availability(title)
        row = await self._store_snapshot(db, title, snapshot, row)

        if title.is_series and snapshot.episodes:
            await self._store_episode_availability(db, title.id, snapshot)

        return row

    async def _read_availability(self, title: Title) -> AvailabilitySnapshot:
        """
        Read Sonarr or Radarr for one title, off the event loop.

        Both clients are synchronous, so this hands them to a worker thread
        rather than blocking everything else the server is serving.
        """

        def _read() -> AvailabilitySnapshot:
            if title.is_series:
                return self.availability.for_series(title.tvdb_id)
            return self.availability.for_movie(title.tmdb_id)

        try:
            return await asyncio.to_thread(_read)
        except BACKEND_ERRORS:
            # A backend that's down or unconfigured means we don't know, and
            # the honest answer is the one that offers a Request button.
            return AvailabilitySnapshot(status=AvailabilityStatus.MISSING)

    async def _store_snapshot(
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
        row.quality = snapshot.quality
        row.audio_languages = list(snapshot.audio_languages)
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

    async def _cards_for_recommendations(
        self, db: AsyncSession, entries: list[dict[str, Any]]
    ) -> list[TitleCard]:
        """
        Cards for "More like this", with availability from the cache where it
        is fresh and one library read where it isn't.
        """
        if not entries:
            return []

        wanted: list[tuple[dict[str, Any], str]] = []
        for entry in entries:
            if entry.get("id") is None:
                continue
            namespace = NAMESPACE_TV if entry.get("media_type") == "tv" else None
            if namespace is None:
                # The recommendations of a movie are movies and those of a
                # show are shows; TMDB only sets media_type on mixed lists.
                namespace = NAMESPACE_TV if entry.get("name") else NAMESPACE_MOVIE
            wanted.append((entry, namespace))

        titles = await self._stored_titles(db, {entry["id"] for entry, _ in wanted})
        snapshots = await self._stored_availability(db, [t.id for t in titles.values()])

        def is_fresh(title: Title | None) -> bool:
            if title is None:
                return False
            row = snapshots.get(title.id)
            return row is not None and row.is_fresh(self.availability_ttl)

        # One library read covers every stale card on the page, so a cold
        # cache costs two calls rather than two per recommendation.
        needs_read = any(not is_fresh(titles.get((e["id"], ns))) for e, ns in wanted)
        index = await self._build_library_index() if needs_read else None

        cards: list[TitleCard] = []
        for entry, namespace in wanted:
            title = titles.get((entry["id"], namespace))
            if title is None:
                title = await self._upsert_list_entry(db, entry, namespace)
                titles[(entry["id"], namespace)] = title

            row = snapshots.get(title.id)
            if index is not None and not (row is not None and row.is_fresh(self.availability_ttl)):
                snapshot = index.snapshot_for(
                    namespace, title.tmdb_id, title.title, title.year
                )
                row = await self._store_snapshot(db, title, snapshot, row)
                snapshots[title.id] = row

            if row is None:
                continue
            cards.append(TitleCard(**self._card_fields(title, row)))

        return cards

    async def _build_library_index(self) -> _LibraryIndex:
        def _build() -> _LibraryIndex:
            return _LibraryIndex.build(self.availability.sonarr, self.availability.radarr)

        try:
            return await asyncio.to_thread(_build)
        except BACKEND_ERRORS:
            return _LibraryIndex({}, {}, {})

    async def _stored_titles(
        self, db: AsyncSession, tmdb_ids: set[int]
    ) -> dict[tuple[int, str], Title]:
        """Cached titles for a set of TMDB ids, keyed by (id, namespace)."""
        if not tmdb_ids:
            return {}
        result = await db.scalars(select(Title).where(Title.tmdb_id.in_(tmdb_ids)))
        return {(row.tmdb_id, row.tmdb_namespace): row for row in result}

    async def _stored_availability(
        self, db: AsyncSession, title_ids: list[int]
    ) -> dict[int, TitleAvailability]:
        """Stored availability snapshots, keyed by title id."""
        if not title_ids:
            return {}
        result = await db.scalars(
            select(TitleAvailability).where(TitleAvailability.title_id.in_(title_ids))
        )
        return {row.title_id: row for row in result}

    async def _upsert_list_entry(
        self, db: AsyncSession, entry: dict[str, Any], namespace: str
    ) -> Title:
        """
        Store a title we've only seen as a list entry.

        List entries carry genre ids rather than names and no external ids,
        so the row is thinner than one built from a detail payload. Opening
        the title fills in the rest.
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
                "genres": genre_names(entry),
                "tmdb_rating": entry.get("vote_average"),
                "overview": entry.get("overview") or None,
                "tmdb_fetched_at": utcnow(),
            },
            tmdb_id=entry["id"],
            tmdb_namespace=namespace,
        )
        return title

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------

    @staticmethod
    def _card_fields(title: Title, availability: TitleAvailability) -> dict[str, Any]:
        """The TitleCard fields, shared by cards and the detail payload."""
        return {
            "tmdb_id": title.tmdb_id,
            "kind": TitleKind(title.kind),
            "title": title.title,
            "year": title.year,
            "poster_path": title.poster_path,
            "backdrop_path": title.backdrop_path,
            "genres": list(title.genres or []),
            "rating": title.tmdb_rating,
            "availability": Availability(
                status=AvailabilityStatus(availability.status),
                episodes_have=availability.episodes_have,
                episodes_total=availability.episodes_total,
                progress_pct=availability.progress_pct,
                quality=availability.quality,
                available_at=availability.available_at,
            ),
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
