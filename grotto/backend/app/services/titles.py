"""
titles.py

Builds the title detail payload and the card every other surface shows.

Titles come from Sonarr and Radarr through app/services/library.py, and TMDB
fills in what they lack on the detail page and nowhere else. What the
database adds is about people: who asked for a title, saved it, rated it, or
watched some of it.

Example:
    from app.services.titles import TitleService

    service = TitleService()
    detail = await service.get_detail(db, ("movie", 603))
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    KIND_ANIME,
    KIND_MOVIE,
    KIND_SHOW,
    NAMESPACE_MOVIE,
    NAMESPACE_TV,
    WatchProgress,
)
from app.schemas.titles import (
    AnimeDetail,
    Availability,
    AvailabilityEntry,
    CastMember,
    CrewCredit,
    EpisodeDetail,
    IndexerCheckEntry,
    IndexerState,
    SeasonDetail,
    SeasonSummary,
    TitleCard,
    TitleDetail,
    TitleKind,
)
from app.services import known_titles
from app.services.availability import (
    AvailabilitySnapshot,
    AvailabilityStatus,
    EpisodeAvailability,
    EpisodeStatus,
)
from app.services.indexer_check import checks
from app.services.library import (
    LibrarySnapshot,
    LibraryUnavailableError,
    ServerLibrary,
    Title,
    TitleKey,
    TitleNotFoundError,
    anime_cache,
    is_release_of,
    with_request,
)
from app.services.popular import popular_so_far
from app.services.prowlarr import PROWLARR_ERRORS, ReleaseName, normal_name
from app.services.shoko import ShokoClient, ShokoError
from app.services.tmdb import (
    STILL_URL,
    TTL_SECONDS,
    TmdbClient,
    TmdbError,
    tmdb_cache,
    trailer_key,
)
from app.services.user_state import (
    EMPTY_USER_STATE,
    UserTitleState,
    load_user_state,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long AniDB's answer is reused, and how soon to ask again after a failure.
ANIME_TTL_SECONDS = 86400
ANIME_RETRY_SECONDS = 600

# One at a time: AniDB bans clients that ask for much at once.
_anime_lock = asyncio.Lock()

CAST_LIMIT = 12
# How many of TMDB's recommendations to search the indexers for. Prowlarr waits
# two seconds between searches of one indexer.
MAX_RECOMMENDED_SEARCHES = 10
# One page's searches at a time, since they would only wait for each other.
_recommended_lock = asyncio.Lock()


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

        (title, snapshot, age_seconds), tmdb = await asyncio.gather(
            self._read(key), _tmdb_payload(key)
        )
        await RequestService.reconcile(db, {key: snapshot}, age_seconds)
        requested = await RequestService.open_by_title(db)
        state = await self.user_state(db, user_id)
        await db.commit()

        return TitleDetail(
            **self.card_fields(title, with_request(snapshot, requested.get(key)), state),
            indexer_state=(await checks.states([key]))[key],
            imdb_id=title.imdb_id,
            overview=title.overview or tmdb.get("overview") or None,
            certification=title.certification,
            runtime=title.runtime,
            tagline=tmdb.get("tagline") or None,
            cast=_cast(tmdb),
            crew=_crew(tmdb),
            trailer_key=trailer_key(tmdb),
            audio_languages=snapshot.audio_languages,
            subtitle_languages=snapshot.subtitle_languages,
            seasons=_seasons(snapshot.episodes)
            or (_tmdb_seasons(tmdb) if await self._not_in_sonarr(key) else []),
        )

    async def get_anime(self, key: TitleKey) -> AnimeDetail | None:
        """
        What AniDB adds to an anime. None for anything else, and when Shoko
        can't say: the page is complete without it.

        Raises:
            TitleNotFoundError: There is no such title.
            LibraryUnavailableError: Sonarr/Radarr couldn't be asked.
        """
        title = await self.library.title(key)
        if title.kind != KIND_ANIME:
            return None
        cached = anime_cache.get(key)
        if cached is not None:
            return cached[0]
        async with _anime_lock:
            cached = anime_cache.get(key)
            if cached is None:
                ttl_seconds = ANIME_TTL_SECONDS
                try:
                    # In a tuple, because having nothing is worth remembering too.
                    cached = (await asyncio.to_thread(_read_anime, title),)
                except ShokoError as e:
                    logger.warning(f"'{title.title}' has no AniDB details: {e}")
                    cached, ttl_seconds = (None,), ANIME_RETRY_SECONDS
                anime_cache.set(key, cached, ttl_seconds)
        return cached[0]

    async def get_recommended(
        self,
        db: AsyncSession,
        key: TitleKey,
        user_id: int | None,
        *,
        search: bool,
        abandoned: Callable[[], Awaitable[bool]],
    ) -> list[TitleCard]:
        """
        What TMDB recommends that is on the server or on an indexer.

        Args:
            search: Whether to search the indexers for what isn't already
                known to be on one.
            abandoned: Says if nobody is waiting for the answer any more, which
                ends the searches.

        Raises:
            TitleNotFoundError: There is no such title.
        """
        from app.services.requests import RequestService

        entries = (await _tmdb_payload(key)).get("recommendations") or {}
        recommended = [_recommendation(key[0], e) for e in entries.get("results") or []]
        library = await self.library.snapshot()
        known = [
            entry.title
            for entry in library.entries.values()
            if entry.snapshot.status is not AvailabilityStatus.MISSING
        ] + popular_so_far()

        found: list[Title | None] = [_same_title(r, known) for r in recommended]
        if search:
            async with _recommended_lock:
                missing = [i for i, title in enumerate(found) if title is None]
                for i in missing[:MAX_RECOMMENDED_SEARCHES]:
                    if await abandoned():
                        break
                    try:
                        if await self.library.on_indexers(recommended[i]):
                            found[i] = await self._from_tmdb(recommended[i])
                    except PROWLARR_ERRORS as e:
                        logger.warning(f"Prowlarr couldn't be asked for recommendations: {e}")
                        break

        titles = {t.key: t for t in found if t is not None and t.key != key}
        requested = await RequestService.open_by_title(db)
        state = await self.user_state(db, user_id)
        states = await checks.states(list(titles))
        return [
            TitleCard(
                **self.card_fields(
                    title, with_request(library.availability(k), requested.get(k)), state
                ),
                indexer_state=states[k],
            )
            for k, title in titles.items()
        ]

    async def _from_tmdb(self, recommended: Title) -> Title | None:
        """Sonarr's or Radarr's record of a title TMDB recommends, kept for a day."""
        cached = tmdb_cache.get(recommended.key)
        if cached is not None:
            return cached
        external_id: int | None = recommended.external_id
        try:
            if recommended.is_series:
                external_id = await asyncio.to_thread(
                    TmdbClient().tvdb_id, recommended.external_id
                )
            if external_id is None:
                return None
            title = await self.library.title((recommended.namespace, external_id))
        except (TmdbError, TitleNotFoundError, LibraryUnavailableError) as e:
            logger.warning(f"'{recommended.title}' couldn't be looked up: {e}")
            return None
        tmdb_cache.set(recommended.key, title, TTL_SECONDS)
        return title

    async def _read(self, key: TitleKey) -> tuple[Title, AvailabilitySnapshot, float]:
        """A title, where it stands with its episodes read, and how old that is."""
        library = await self.library.recent_snapshot()
        title = await self.library.title(key)
        snapshot = library.availability(key)
        entry = library.entries.get(key)
        if entry is not None and snapshot.reachable:
            snapshot = await self.library.with_episodes(entry)
        return title, snapshot, library.age_seconds

    async def _not_in_sonarr(self, key: TitleKey) -> bool:
        """
        Whether Sonarr is known not to have a show. TMDB can't tell which
        episodes are here, so it only describes shows that have none.
        """
        library = await self.library.snapshot()
        return library.was_read(key[0]) and key not in library.entries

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

    async def indexer_check(
        self,
        db: AsyncSession,
        keys: list[TitleKey],
        term: str | None = None,
        opened: TitleKey | None = None,
    ) -> list[IndexerCheckEntry]:
        """
        Whether the indexers have these titles, queueing the ones nobody knows.

        Ones the server has, is downloading or was asked for are never checked,
        and report as unknown.
        """
        from app.services.requests import RequestService

        library = await self.library.snapshot()
        requested = await RequestService.open_by_title(db)
        await db.commit()

        wanted = [
            key
            for key in dict.fromkeys(keys)
            if with_request(library.availability(key), requested.get(key)).status
            is AvailabilityStatus.MISSING
        ]
        titles = await self._titles(library, wanted)
        states = await checks.ask([titles[k] for k in wanted if k in titles], term, opened)
        return [
            IndexerCheckEntry(
                title_id="-".join(map(str, key)),
                state=states.get(key, IndexerState.UNKNOWN),
            )
            for key in keys
        ]

    async def _titles(
        self, library: LibrarySnapshot, keys: list[TitleKey]
    ) -> dict[TitleKey, Title]:
        """Each title's names, from wherever is quickest. Ones nothing knows are left out."""
        titles = {t.key: t for t in popular_so_far()}
        titles |= await known_titles.get(keys)
        titles |= {k: library.entries[k].title for k in keys if k in library.entries}

        async def look_up(key: TitleKey) -> Title | None:
            try:
                return await self.library.title(key)
            except (TitleNotFoundError, LibraryUnavailableError):
                return None

        looked_up = await asyncio.gather(*(look_up(k) for k in keys if k not in titles))
        found = [title for title in looked_up if title]
        # So that what the check says has somewhere to go.
        await known_titles.save(found)
        return titles | {t.key: t for t in found}

    async def get_season(
        self,
        db: AsyncSession,
        key: TitleKey,
        season_number: int,
        user_id: int | None = None,
    ) -> SeasonDetail:
        """
        One season's episodes, as Sonarr reports them, or TMDB for a show that
        isn't in Sonarr.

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
        if not snapshot.episodes and key[0] == NAMESPACE_TV:
            if not await self._not_in_sonarr(key):
                raise LibraryUnavailableError(
                    "Sonarr couldn't list these episodes. Try again shortly."
                )
            episodes = await _tmdb_episodes(key[1], season_number)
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


def _read_anime(title: Title) -> AnimeDetail | None:
    shoko = ShokoClient()
    anime = shoko.anime_details(
        title.title, title.aliases, title.year, is_film=not title.is_series
    )
    if anime is None:
        return None

    names = [
        t["Name"]
        for t in anime.get("Titles") or []
        if t.get("Type") == "Main" or (t["Language"], t.get("Type")) == ("ja", "Official")
    ]
    rating = anime.get("Rating") or {}
    out_of = rating.get("MaxValue") or 10
    return AnimeDetail(
        anidb_id=anime["ID"],
        other_titles=[
            n for n in dict.fromkeys(names) if normal_name(n) != normal_name(title.title)
        ],
        rating=rating["Value"] * 10 / out_of if rating.get("Value") else None,
        votes=rating.get("Votes") or 0,
        aired_from=anime.get("AirDate"),
        aired_to=anime.get("EndDate"),
        episode_count=anime.get("EpisodeCount"),
        cast=[
            CastMember(
                name=role["Staff"]["Name"],
                character=(role.get("Character") or {}).get("Name"),
            )
            for role in (shoko.cast(anime["ShokoID"]) if anime.get("ShokoID") else [])
        ],
    )


# ---------------------------------------------------------------------------
# TMDB
# ---------------------------------------------------------------------------


async def _tmdb_payload(key: TitleKey) -> dict[str, Any]:
    """TMDB's record of a title, or an empty one: the page works without it."""
    tmdb = TmdbClient()
    if not tmdb.api_key:
        return {}
    read = tmdb.movie if key[0] == NAMESPACE_MOVIE else tmdb.show
    try:
        return await asyncio.to_thread(read, key[1])
    except TmdbError as e:
        logger.warning(f"{key[0]}-{key[1]} has no TMDB details: {e}")
        return {}


def _cast(tmdb: dict[str, Any]) -> list[CastMember]:
    return [
        CastMember(name=person["name"], character=person.get("character") or None)
        for person in ((tmdb.get("credits") or {}).get("cast") or [])[:CAST_LIMIT]
    ]


def _crew(tmdb: dict[str, Any]) -> list[CrewCredit]:
    """The one line the page has for crew: a show's creators or a film's directors."""
    if tmdb.get("created_by"):
        return [CrewCredit(name=p["name"], job="Creator") for p in tmdb["created_by"]]
    return [
        CrewCredit(name=person["name"], job="Director")
        for person in (tmdb.get("credits") or {}).get("crew") or []
        if person.get("job") == "Director"
    ]


def _tmdb_seasons(tmdb: dict[str, Any]) -> list[SeasonSummary]:
    return [
        SeasonSummary(
            season_number=season["season_number"],
            name=f"Season {season['season_number']}",
            episode_count=season.get("episode_count") or 0,
            air_date=season.get("air_date") or None,
        )
        for season in tmdb.get("seasons") or []
        if season["season_number"] != 0 and season.get("episode_count")
    ]


async def _tmdb_episodes(tvdb_id: int, season_number: int) -> list[EpisodeDetail]:
    try:
        season = await asyncio.to_thread(TmdbClient().season, tvdb_id, season_number)
    except TmdbError as e:
        logger.warning(f"Season {season_number} of tv-{tvdb_id} isn't on TMDB: {e}")
        return []
    today = datetime.now(UTC).date()
    episodes = []
    for episode in season.get("episodes") or []:
        aired = date.fromisoformat(episode["air_date"]) if episode.get("air_date") else None
        still = episode.get("still_path")
        episodes.append(
            EpisodeDetail(
                season=season_number,
                number=episode["episode_number"],
                name=episode.get("name") or None,
                overview=episode.get("overview") or None,
                air_date=aired,
                runtime=episode.get("runtime"),
                still_path=STILL_URL + still if still else None,
                status=EpisodeStatus.MISSING
                if aired and aired <= today
                else EpisodeStatus.UPCOMING,
            )
        )
    return episodes


def _recommendation(namespace: str, entry: dict[str, Any]) -> Title:
    """
    A recommendation as far as TMDB describes it, to match releases against.
    Its id is TMDB's, even for a show.
    """
    names = [
        entry.get(field) or ""
        for field in ("title", "name", "original_title", "original_name")
    ]
    names = [name for name in names if name]
    aired = entry.get("release_date") or entry.get("first_air_date") or ""
    return Title(
        namespace=namespace,
        external_id=entry["id"],
        kind=KIND_MOVIE if namespace == NAMESPACE_MOVIE else KIND_SHOW,
        title=names[0] if names else "",
        aliases=names[1:],
        year=int(aired[:4]) if aired else None,
    )


def _same_title(recommended: Title, known: list[Title]) -> Title | None:
    """The one of these a recommendation is. Shows have no id in common."""
    wanted = ReleaseName(recommended.namespace, recommended.title, recommended.year)
    for title in known:
        if recommended.is_series:
            if is_release_of(title, wanted):
                return title
        elif title.key == recommended.key:
            return title
    return None
