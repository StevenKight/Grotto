"""
browse.py

Builds the three browse surfaces: Home, a category page's Featured view, and
Browse all.

All three are the same join seen from different angles. What the server has
comes from one Sonarr/Radarr snapshot (app/services/library.py); what exists
at all comes from TMDB's discovery lists; the metadata on every card comes
from TMDB and is cached in `titles` by the write-through cache in
app/services/titles.py. Nothing here invents a card shape - everything is a
TitleCard, so one React component renders the lot.

Two deliberate limits, because TMDB's catalogue has no end and a home server's
library does:

- **Browse all is your library first, then TMDB.** A global ordering across
  both would mean materialising all of TMDB to sort it, so the grid shows the
  titles you have in the chosen order, then the ones you don't in the same
  order. Which also happens to be the order you want them in.
- **Hydration is capped per request.** A library title needs one TMDB call the
  first time Grotto sees it, and the `titles` row then lasts forever. The cap
  (BROWSE_HYDRATE_LIMIT) bounds the first browse against a large library
  rather than the steady state: the grid fills in over the first few loads and
  is permanently warm after that.

Example:
    from app.services.browse import BrowseService

    service = BrowseService()
    home = await service.home(db)
    print([row.title for row in home.rows])
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    NAMESPACE_MOVIE,
    NAMESPACE_TV,
    Request,
    Title,
    TitleAvailability,
)
from app.schemas.browse import (
    BrowseAudio,
    BrowseAvailability,
    BrowsePage,
    BrowseSort,
    HeroKicker,
    HeroSlide,
    RowsPage,
    TitleRow,
)
from app.schemas.titles import TitleCard, TitleKind
from app.services.availability import AvailabilityStatus
from app.services.library import LibraryEntry, LibrarySnapshot, ServerLibrary
from app.services.progress import WatchProgressService
from app.services.requests import RequestService
from app.services.titles import TitleService
from app.services.tmdb import (
    ANIMATION_GENRE_ID,
    ANIME_LANGUAGE,
    DISCOVER_MIN_VOTES,
    RATED_MIN_VOTES,
    TmdbClient,
    TmdbError,
    is_anime,
    list_entry_namespace,
)
from app.services.user_state import RatingService, UserTitleState

# How many cards a rail holds. More than fits on screen, so there is always
# something to scroll to, and few enough that a row isn't a page of its own.
ROW_LIMIT = 12
# Genre rails on a Featured view, by how much of that genre the server has.
FEATURED_GENRE_ROWS = 3
# How recently an anime must have aired to count as "this season".
AIRING_WINDOW_DAYS = 90
# How many TMDB calls may be in flight at once while hydrating. TMDB allows
# far more; this is about not holding 60 sockets open for one page load.
HYDRATE_CONCURRENCY = 8

# Which TMDB namespaces a category page draws its library titles from. Anime
# reads both: an anime film is a movie and an anime series is a series, and
# the page shows them together.
KIND_NAMESPACES: dict[TitleKind, tuple[str, ...]] = {
    TitleKind.MOVIE: (NAMESPACE_MOVIE,),
    TitleKind.SHOW: (NAMESPACE_TV,),
    TitleKind.ANIME: (NAMESPACE_MOVIE, NAMESPACE_TV),
}

# Which namespace a category page's TMDB discovery reads. Anime films are rare
# enough that the anime page discovers series only; anime films already on the
# server still show up, because those come from the library.
KIND_DISCOVER_NAMESPACE: dict[TitleKind, str] = {
    TitleKind.MOVIE: NAMESPACE_MOVIE,
    TitleKind.SHOW: NAMESPACE_TV,
    TitleKind.ANIME: NAMESPACE_TV,
}

# Grotto's sort orders expressed in TMDB's vocabulary. "Recently added" has no
# TMDB equivalent - it is about this server - so for titles the server doesn't
# have it falls back to what people are watching now.
DISCOVER_SORT: dict[tuple[str, BrowseSort], str] = {
    (NAMESPACE_MOVIE, BrowseSort.ADDED): "popularity.desc",
    (NAMESPACE_MOVIE, BrowseSort.RATING): "vote_average.desc",
    (NAMESPACE_MOVIE, BrowseSort.YEAR): "primary_release_date.desc",
    (NAMESPACE_MOVIE, BrowseSort.AZ): "title.asc",
    (NAMESPACE_TV, BrowseSort.ADDED): "popularity.desc",
    (NAMESPACE_TV, BrowseSort.RATING): "vote_average.desc",
    (NAMESPACE_TV, BrowseSort.YEAR): "first_air_date.desc",
    (NAMESPACE_TV, BrowseSort.AZ): "name.asc",
}

# Which statuses each availability chip covers.
CHIP_STATUSES: dict[BrowseAvailability, tuple[AvailabilityStatus, ...]] = {
    BrowseAvailability.ON_SERVER: (
        AvailabilityStatus.READY,
        AvailabilityStatus.PARTIAL,
    ),
    BrowseAvailability.COMING_SOON: (
        AvailabilityStatus.DOWNLOADING,
        AvailabilityStatus.REQUESTED,
        AvailabilityStatus.SEARCHING,
    ),
    BrowseAvailability.NOT_ON_SERVER: (
        AvailabilityStatus.MISSING,
        AvailabilityStatus.UNAVAILABLE,
    ),
}

# What counts as a dub. Sonarr reports mediaInfo languages as plain names.
ORIGINAL_AUDIO = {"japanese", "ja", "jpn"}

# The label a category page shows and says in its hero kicker.
KIND_LABELS: dict[TitleKind, str] = {
    TitleKind.MOVIE: "movies",
    TitleKind.SHOW: "shows",
    TitleKind.ANIME: "anime",
}


@dataclass
class _Resolved:
    """
    A library entry joined with its cached TMDB metadata.

    Only entries that have been hydrated get one of these, which is what makes
    "hydrated yet?" the same question as "can this be shown, filtered, and
    sorted?".
    """

    entry: LibraryEntry
    title: Title
    availability: TitleAvailability

    def card(self, state: UserTitleState) -> TitleCard:
        """This title as a card, told who is looking at it."""
        return TitleCard(
            **TitleService.card_fields(self.title, self.availability, state)
        )


class BrowseService:
    """Builds Home, the Featured views, and the Browse all grid."""

    def __init__(
        self,
        tmdb: TmdbClient | None = None,
        titles: TitleService | None = None,
        library: ServerLibrary | None = None,
    ) -> None:
        self._tmdb = tmdb
        self._titles = titles
        self._library = library
        settings = get_settings()
        self.page_size = settings.BROWSE_PAGE_SIZE
        self.hydrate_limit = settings.BROWSE_HYDRATE_LIMIT
        self.discover_max_pages = settings.BROWSE_DISCOVER_MAX_PAGES

    @property
    def tmdb(self) -> TmdbClient:
        if self._tmdb is None:
            self._tmdb = TmdbClient()
        return self._tmdb

    @property
    def titles(self) -> TitleService:
        if self._titles is None:
            self._titles = TitleService(tmdb=self._tmdb, library=self._library)
        return self._titles

    @property
    def library(self) -> ServerLibrary:
        if self._library is None:
            self._library = ServerLibrary()
        return self._library

    # ------------------------------------------------------------------
    # Home
    # ------------------------------------------------------------------

    async def home(self, db: AsyncSession, user_id: int | None = None) -> RowsPage:
        """
        Home: a hero over Continue watching, Your requests, Trending,
        Because you loved, and New on Grotto.

        The client hides any row with nothing in it, so a viewer who hasn't
        watched, requested, or rated anything still gets a finished-looking
        page rather than three empty headings.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        on_server = await self._resolve(db, _by_added(_on_server(library.entries)))
        trending = await self._trending_cards(db, "all", library, state=state)
        requested = await self._requested_cards(db, user_id, library, state)
        loved_title, loved = await self._loved_cards(db, user_id, library, state)
        watching = await self._continue_cards(db, user_id, state)

        rows = [
            TitleRow(
                id="continue", title="Continue watching", still=True, items=watching
            ),
            TitleRow(
                id="requests",
                title="Your requests",
                link_label="Manage",
                items=requested,
            ),
            TitleRow(
                id="trending",
                title="Trending this week",
                subtitle="From TMDB",
                items=trending[:ROW_LIMIT],
            ),
            TitleRow(
                id="loved",
                title=(
                    f"Because you loved {loved_title}"
                    if loved_title
                    else "Because you loved"
                ),
                items=loved,
            ),
            TitleRow(
                id="new",
                title="New on Grotto",
                availability=BrowseAvailability.ON_SERVER,
                items=[r.card(state) for r in on_server[:ROW_LIMIT]],
            ),
        ]

        hero = await self._home_hero(db, on_server, trending, state)
        await db.commit()
        return RowsPage(hero=hero, rows=rows)

    async def _continue_cards(
        self,
        db: AsyncSession,
        user_id: int | None,
        state: UserTitleState,
        kind: TitleKind | None = None,
    ) -> list[TitleCard]:
        """
        The Continue watching row: what this viewer is partway through.

        Built from `watch_progress` rather than from the library, so the order
        is "when did you last watch this" rather than anything about the
        server. The availability on each card is whatever was last stored: a
        row about what you were watching has no business triggering a
        Sonarr/Radarr read, and the title was on the server a moment ago by
        definition.

        The progress on each card comes from the row that put it here rather
        than from the shared user state, because the two can differ: once an
        episode is finished, the row shows the *next* episode and the card's
        progress has to say so.
        """
        if user_id is None:
            return []

        rows = await WatchProgressService().continue_watching(db, user_id, kind=kind)
        return [
            TitleCard(
                **{
                    **TitleService.card_fields(title, availability, state),
                    "progress": progress,
                }
            )
            for title, availability, progress in rows
        ]

    async def _requested_cards(
        self,
        db: AsyncSession,
        user_id: int | None,
        library: LibrarySnapshot,
        state: UserTitleState,
    ) -> list[TitleCard]:
        """
        What this user has asked for and not yet got, newest first.

        Only their own: unlike availability, which is a fact about the server,
        "Your requests" is the row you check to see whether the thing *you*
        asked for is on its way.

        This is also where requests get swept. Everywhere else settles a
        request as a side effect of reading its title, which only happens while
        the title still looks like it is coming - so a request whose title had
        already been written off was never looked at again and stayed in this
        row for good. The row that shows them is the one place guaranteed to
        see every one, so it checks them against the library itself.
        """
        if user_id is None:
            return []

        requests = await RequestService.open_for_user(db, user_id)
        if not requests:
            return []

        titles = await self._request_titles(db, requests)
        await RequestService.reconcile(
            db,
            {
                title.id: library.snapshot_for(
                    title.tmdb_namespace, title.tmdb_id, title.title, title.year
                )
                for title in titles.values()
            },
            # The snapshot is shared and can be minutes old, which reconcile
            # needs to know before it believes an absence.
            evidence_age_seconds=library.age_seconds,
        )

        # Re-read, because the sweep may well have closed some of these out,
        # and a row that still listed them would be the whole bug again.
        requests = await RequestService.open_for_user(db, user_id)
        titles = await self._request_titles(db, requests)
        rows = await self.titles.stored_availability(db, list(titles))

        cards: list[TitleCard] = []
        for title_id in titles:
            title, row = titles[title_id], rows.get(title_id)
            if row is not None:
                cards.append(TitleCard(**TitleService.card_fields(title, row, state)))
        return cards

    async def _request_titles(
        self, db: AsyncSession, requests: list[Request]
    ) -> dict[int, Title]:
        """
        The titles a list of requests names, newest request first.

        Several requests can name the same title - a season, then another
        season - and it should still be one card.
        """
        title_ids: list[int] = []
        for request in requests:
            if request.title_id not in title_ids:
                title_ids.append(request.title_id)

        found = {
            title.id: title
            for title in await db.scalars(
                select(Title).where(Title.id.in_(title_ids[:ROW_LIMIT]))
            )
        }
        # Rebuilt in request order: the query above doesn't preserve it, and
        # the row is newest first.
        return {
            title_id: found[title_id]
            for title_id in title_ids[:ROW_LIMIT]
            if title_id in found
        }

    async def _loved_cards(
        self,
        db: AsyncSession,
        user_id: int | None,
        library: LibrarySnapshot,
        state: UserTitleState,
    ) -> tuple[str | None, list[TitleCard]]:
        """
        "Because you loved X": TMDB's recommendations for the title this user
        rated most highly.

        Returns the title's name for the heading alongside the cards, because
        a row called "Because you loved" with no X is a row that shouldn't be
        on the page - and the client drops it when the items are empty.
        """
        if user_id is None:
            return None, []

        loved = await RatingService.top_loved(db, user_id)
        if loved is None:
            return None, []

        try:
            if loved.tmdb_namespace == NAMESPACE_MOVIE:
                payload = await self.tmdb.get_movie(loved.tmdb_id)
            else:
                payload = await self.tmdb.get_show(loved.tmdb_id)
        except TmdbError:
            # One row short is better than a failed Home.
            return None, []

        entries = (payload.get("recommendations") or {}).get("results") or []
        cards = await self._cards_for_entries(
            db, entries[:ROW_LIMIT], library, state=state
        )
        return loved.title, cards

    async def _home_hero(
        self,
        db: AsyncSession,
        on_server: list[_Resolved],
        trending: list[TitleCard],
        state: UserTitleState,
    ) -> list[HeroSlide]:
        """
        Three slides: something that just landed, the best thing here, and
        something worth asking for.

        Every kicker is true today and stays true as later slices land - the
        prototype's "Your request is ready" and "New episode" need requests
        and watch progress, and these are the same statements without them.
        """
        slides: list[HeroSlide] = []
        used: set[int] = set()

        newest = on_server[0] if on_server else None
        if newest is not None:
            used.add(newest.title.id)
            slides.append(
                await self._slide(db, newest, "Just added", HeroKicker.CHECK, state)
            )

        top_rated = max(
            (r for r in on_server if r.title.id not in used),
            key=lambda r: r.title.tmdb_rating or 0,
            default=None,
        )
        if top_rated is not None:
            used.add(top_rated.title.id)
            slides.append(
                await self._slide(
                    db, top_rated, "Top rated on your server", HeroKicker.SPARKLE, state
                )
            )

        missing = next((c for c in trending if _is_off_server(c)), None)
        if missing is not None:
            slides.append(
                await self._slide_from_card(
                    db,
                    missing,
                    "Trending · not on your server",
                    HeroKicker.SPARKLE,
                    state,
                )
            )

        return slides

    # ------------------------------------------------------------------
    # Featured
    # ------------------------------------------------------------------

    async def featured(
        self, db: AsyncSession, kind: TitleKind, user_id: int | None = None
    ) -> RowsPage:
        """
        A category page's Featured view: a hero over what's new here, what's
        on its way, what's trending, the server's three strongest genres, and
        what's popular that the server hasn't got.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        entries = self._entries_for_kind(library, kind)
        resolved = await self._resolve(db, _by_added(entries), kind=kind)

        on_server = [r for r in resolved if r.entry.is_on_server]
        coming = [r for r in resolved if r.entry.is_coming_soon]

        rows: list[TitleRow] = [
            TitleRow(
                id=f"{kind.value}-continue",
                title="Continue watching",
                still=True,
                items=await self._continue_cards(db, user_id, state, kind=kind),
            ),
            await self._new_row(db, kind, on_server, library, state),
            TitleRow(
                id=f"{kind.value}-coming",
                title="Coming soon to your server",
                subtitle="Requested and downloading",
                availability=BrowseAvailability.COMING_SOON,
                items=[r.card(state) for r in coming[:ROW_LIMIT]],
            ),
            TitleRow(
                id=f"{kind.value}-trending",
                title="Trending this week",
                subtitle="From TMDB",
                items=await self._trending_cards(
                    db, KIND_DISCOVER_NAMESPACE[kind], library, kind=kind, state=state
                ),
            ),
            *self._genre_rows(kind, on_server, state),
            TitleRow(
                id=f"{kind.value}-popular-missing",
                title="Popular, not on your server yet",
                subtitle="Request in one click",
                availability=BrowseAvailability.NOT_ON_SERVER,
                items=await self._popular_missing(db, kind, library, state),
            ),
        ]

        hero = await self._featured_hero(db, kind, on_server, rows[-1].items, state)
        await db.commit()
        return RowsPage(hero=hero, rows=rows)

    async def _new_row(
        self,
        db: AsyncSession,
        kind: TitleKind,
        on_server: list[_Resolved],
        library: LibrarySnapshot,
        state: UserTitleState,
    ) -> TitleRow:
        """
        What's new, which means something different per category.

        Films arrive; series gain episodes; anime runs in seasons, so the
        anime page shows what is airing right now whether or not the server
        has it - that being the row you actually use to pick up a new series.
        """
        if kind is TitleKind.ANIME:
            return TitleRow(
                id=f"{kind.value}-season",
                title="Airing this season",
                subtitle="New episodes weekly",
                items=await self._airing_anime(db, library, state),
            )

        title = "New episodes on Grotto" if kind is TitleKind.SHOW else "New on Grotto"
        return TitleRow(
            id=f"{kind.value}-new",
            title=title,
            availability=BrowseAvailability.ON_SERVER,
            items=[r.card(state) for r in on_server[:ROW_LIMIT]],
        )

    def _genre_rows(
        self, kind: TitleKind, on_server: list[_Resolved], state: UserTitleState
    ) -> list[TitleRow]:
        """
        A rail for each of the server's three strongest genres, best first.

        Ranked by how many titles of that genre the server actually has, so
        the rows reflect this library rather than TMDB's taxonomy.
        """
        counts: dict[str, int] = {}
        for resolved in on_server:
            for genre in resolved.title.genres or []:
                counts[genre] = counts.get(genre, 0) + 1

        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        rows: list[TitleRow] = []
        for genre, _ in ranked[:FEATURED_GENRE_ROWS]:
            items = sorted(
                (r for r in on_server if genre in (r.title.genres or [])),
                key=lambda r: r.title.tmdb_rating or 0,
                reverse=True,
            )
            rows.append(
                TitleRow(
                    id=f"{kind.value}-genre-{_slug(genre)}",
                    title=genre,
                    link_label=f"See all {genre.lower()}",
                    genre=genre,
                    items=[r.card(state) for r in items[:ROW_LIMIT]],
                )
            )
        return rows

    async def _featured_hero(
        self,
        db: AsyncSession,
        kind: TitleKind,
        on_server: list[_Resolved],
        missing: list[TitleCard],
        state: UserTitleState,
    ) -> list[HeroSlide]:
        """The best thing here, the newest thing here, and one to request."""
        slides: list[HeroSlide] = []
        used: set[int] = set()
        label = KIND_LABELS[kind]
        series = kind is not TitleKind.MOVIE

        top_rated = max(
            on_server, key=lambda r: r.title.tmdb_rating or 0, default=None
        )
        if top_rated is not None:
            used.add(top_rated.title.id)
            kicker = (
                "Top rated anime on your server"
                if kind is TitleKind.ANIME
                else f"Top rated {label} on your server"
            )
            slides.append(
                await self._slide(db, top_rated, kicker, HeroKicker.SPARKLE, state)
            )

        newest = next((r for r in on_server if r.title.id not in used), None)
        if newest is not None:
            slides.append(
                await self._slide(
                    db,
                    newest,
                    "New episodes" if series else "Just added",
                    HeroKicker.CHECK,
                    state,
                )
            )

        if missing:
            slides.append(
                await self._slide_from_card(
                    db,
                    missing[0],
                    "Trending · not on your server",
                    HeroKicker.SPARKLE,
                    state,
                )
            )

        return slides

    # ------------------------------------------------------------------
    # Browse all
    # ------------------------------------------------------------------

    async def browse(
        self,
        db: AsyncSession,
        kind: TitleKind,
        *,
        availability: BrowseAvailability = BrowseAvailability.ALL,
        genre: str | None = None,
        sort: BrowseSort = BrowseSort.ADDED,
        audio: BrowseAudio = BrowseAudio.ANY,
        page: int = 1,
        user_id: int | None = None,
    ) -> BrowsePage:
        """
        One page of the Browse all grid: your library in the chosen order,
        then titles you don't have in the same order.

        Raises:
            TmdbError: TMDB couldn't be reached and the page needed it.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        genre_map = await self._genre_map(KIND_DISCOVER_NAMESPACE[kind])
        genre_names = sorted(genre_map.values())

        mine, pending = await self._library_page(
            db, kind, library, availability=availability, genre=genre, sort=sort, audio=audio
        )

        offset = (page - 1) * self.page_size
        items = [r.card(state) for r in mine[offset : offset + self.page_size]]
        has_more = len(mine) > offset + self.page_size or pending

        # The discover half is only read when the library half has run out,
        # so page 1 of a well-stocked server costs no TMDB list calls at all.
        #
        # It is skipped entirely for the two chips that mean "on this server",
        # and for the dub filter: whether a title is dubbed is a fact about
        # the file on disk, so a title the server hasn't got can't satisfy it.
        # Appending TMDB's titles anyway would answer "dubbed only" with
        # titles Grotto knows nothing about the audio of.
        if (
            len(items) < self.page_size
            and audio is not BrowseAudio.DUB
            and availability
            in (BrowseAvailability.ALL, BrowseAvailability.NOT_ON_SERVER)
        ):
            discover_offset = max(0, offset - len(mine))
            wanted = self.page_size - len(items)
            entries, more = await self._discover(
                kind,
                genre=genre,
                genre_map=genre_map,
                sort=sort,
                need=discover_offset + wanted + 1,
                exclude=library.tmdb_ids(KIND_DISCOVER_NAMESPACE[kind]),
            )
            window = entries[discover_offset : discover_offset + wanted]
            items += await self._cards_for_entries(db, window, library, state=state)
            has_more = has_more or more or len(entries) > discover_offset + wanted

        await db.commit()
        return BrowsePage(
            items=items, page=page, has_more=has_more, genres=genre_names
        )

    async def _library_page(
        self,
        db: AsyncSession,
        kind: TitleKind,
        library: LibrarySnapshot,
        *,
        availability: BrowseAvailability,
        genre: str | None,
        sort: BrowseSort,
        audio: BrowseAudio,
    ) -> tuple[list[_Resolved], bool]:
        """
        The library half of the grid, filtered and sorted.

        Returns the matching titles and whether any library entry is still
        waiting to be hydrated - which keeps Load more available while the
        grid is still filling in on a cold cache.
        """
        entries = [
            e
            for e in self._entries_for_kind(library, kind)
            if _chip_matches(e.snapshot.status, availability)
        ]
        resolved, pending = await self._resolve_with_pending(
            db, _by_added(entries), kind=kind
        )

        if genre:
            resolved = [r for r in resolved if genre in (r.title.genres or [])]
        if audio is BrowseAudio.DUB:
            resolved = [r for r in resolved if _is_dubbed(r.availability)]

        return _sorted(resolved, sort), pending

    async def _discover(
        self,
        kind: TitleKind,
        *,
        genre: str | None,
        genre_map: dict[int, str],
        sort: BrowseSort,
        need: int,
        exclude: set[int],
        extra: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """
        Walk TMDB discover until `need` usable entries have been collected.

        Pages are always walked from the first, so the stream is the same
        sequence however deep the grid has paged - a filtered-out entry
        can't shift everything after it. The repeats come out of the list
        cache, so paging deeper costs the pages it hasn't seen and nothing
        for the ones it has.
        """
        namespace = KIND_DISCOVER_NAMESPACE[kind]
        params: dict[str, Any] = {"sort_by": DISCOVER_SORT[(namespace, sort)], **(extra or {})}

        genre_ids = []
        if kind is TitleKind.ANIME:
            genre_ids.append(str(ANIMATION_GENRE_ID))
            params["with_original_language"] = ANIME_LANGUAGE
        if genre:
            wanted = next((i for i, name in genre_map.items() if name == genre), None)
            if wanted is None:
                # A genre TMDB doesn't have can only match nothing.
                return [], False
            genre_ids.append(str(wanted))
        if genre_ids:
            # Comma is AND in discover, which is what anime + a genre means.
            params["with_genres"] = ",".join(genre_ids)

        params["vote_count.gte"] = (
            RATED_MIN_VOTES if sort is BrowseSort.RATING else DISCOVER_MIN_VOTES
        )
        if sort is BrowseSort.YEAR:
            # Without this the top of "newest release" is announcements with
            # a date and nothing else.
            key = "primary_release_date.lte" if namespace == NAMESPACE_MOVIE else "first_air_date.lte"
            params.setdefault(key, date.today().isoformat())

        collected: list[dict[str, Any]] = []
        seen: set[int] = set()
        page = 1
        total_pages = 1

        while len(collected) < need and page <= min(self.discover_max_pages, total_pages):
            results, total_pages = await self.tmdb.discover(namespace, page=page, **params)
            for entry in results:
                tmdb_id = entry.get("id")
                if tmdb_id is None or tmdb_id in seen or tmdb_id in exclude:
                    continue
                if not self._entry_matches_kind(entry, kind, namespace):
                    continue
                seen.add(tmdb_id)
                collected.append(entry)
            if not results:
                break
            page += 1

        more = len(collected) > need or page <= min(self.discover_max_pages, total_pages)
        return collected, more

    # ------------------------------------------------------------------
    # Rows built from TMDB lists
    # ------------------------------------------------------------------

    async def _trending_cards(
        self,
        db: AsyncSession,
        media_type: str,
        library: LibrarySnapshot,
        kind: TitleKind | None = None,
        state: UserTitleState | None = None,
    ) -> list[TitleCard]:
        """TMDB's trending list as cards, with this server's availability on them."""
        results = await self.tmdb.trending(media_type)
        entries = [
            e
            for e in results
            if e.get("id") is not None
            and e.get("media_type") != "person"
            and (kind is None or self._entry_matches_kind(e, kind, list_entry_namespace(e)))
        ]
        return await self._cards_for_entries(
            db, entries[:ROW_LIMIT], library, state=state
        )

    async def _popular_missing(
        self,
        db: AsyncSession,
        kind: TitleKind,
        library: LibrarySnapshot,
        state: UserTitleState,
    ) -> list[TitleCard]:
        """Well-liked titles of this kind that the server hasn't got."""
        genre_map = await self._genre_map(KIND_DISCOVER_NAMESPACE[kind])
        entries, _ = await self._discover(
            kind,
            genre=None,
            genre_map=genre_map,
            sort=BrowseSort.ADDED,
            need=ROW_LIMIT,
            exclude=library.tmdb_ids(KIND_DISCOVER_NAMESPACE[kind]),
        )
        return await self._cards_for_entries(
            db, entries[:ROW_LIMIT], library, state=state
        )

    async def _airing_anime(
        self, db: AsyncSession, library: LibrarySnapshot, state: UserTitleState
    ) -> list[TitleCard]:
        """Anime with an episode in the last few months, popular first."""
        genre_map = await self._genre_map(NAMESPACE_TV)
        since = (date.today() - timedelta(days=AIRING_WINDOW_DAYS)).isoformat()
        entries, _ = await self._discover(
            TitleKind.ANIME,
            genre=None,
            genre_map=genre_map,
            sort=BrowseSort.ADDED,
            need=ROW_LIMIT,
            exclude=set(),
            extra={"air_date.gte": since, "air_date.lte": date.today().isoformat()},
        )
        return await self._cards_for_entries(
            db, entries[:ROW_LIMIT], library, state=state
        )

    async def _cards_for_entries(
        self,
        db: AsyncSession,
        entries: list[dict[str, Any]],
        library: LibrarySnapshot,
        state: UserTitleState | None = None,
    ) -> list[TitleCard]:
        """
        Cards for TMDB list entries, via the shared mapping in
        app/services/titles.py - the same one the search results are built
        from, so a trending row and a search hit can't disagree about a title.
        """
        return await self.titles.cards_for_entries(db, entries, library, state=state)

    async def _genre_map(self, namespace: str) -> dict[int, str]:
        """TMDB's genres for a namespace, or nothing if TMDB is unreachable."""
        return await self.titles.genre_map(namespace)

    # ------------------------------------------------------------------
    # Library entries -> cards
    # ------------------------------------------------------------------

    def _entries_for_kind(
        self, library: LibrarySnapshot, kind: TitleKind
    ) -> list[LibraryEntry]:
        """
        The library entries a category page could show.

        Narrowed by namespace, and by Sonarr's series type where it has one,
        before anything is hydrated - there is no point spending a TMDB call
        on a title this page is going to drop. The rest is settled after
        hydration, when the title's real kind is known.
        """
        namespaces = KIND_NAMESPACES[kind]
        entries: list[LibraryEntry] = []
        for entry in library.entries:
            if entry.tmdb_id is None or entry.namespace not in namespaces:
                continue
            marked_anime = (entry.series_type or "").lower() == "anime"
            if marked_anime and kind is TitleKind.SHOW:
                continue
            entries.append(entry)
        return entries

    def _entry_matches_kind(
        self, entry: dict[str, Any], kind: TitleKind, namespace: str
    ) -> bool:
        """Whether a TMDB list entry belongs on a given category page."""
        anime = is_anime(entry)
        if kind is TitleKind.ANIME:
            return anime
        if kind is TitleKind.SHOW:
            return namespace == NAMESPACE_TV and not anime
        return namespace == NAMESPACE_MOVIE and not anime

    async def _resolve(
        self, db: AsyncSession, entries: list[LibraryEntry], kind: TitleKind | None = None
    ) -> list[_Resolved]:
        resolved, _ = await self._resolve_with_pending(db, entries, kind=kind)
        return resolved

    async def _resolve_with_pending(
        self,
        db: AsyncSession,
        entries: list[LibraryEntry],
        kind: TitleKind | None = None,
    ) -> tuple[list[_Resolved], bool]:
        """
        Join library entries to their cached TMDB metadata, hydrating what
        isn't cached yet up to the per-request cap.

        `entries` is walked in order, so the caller decides what gets hydrated
        first when the cap bites. Returns the entries it could resolve, in
        that same order, and whether any were left unhydrated.
        """
        if not entries:
            return [], False

        stored = await self.titles.stored_titles(db, {e.tmdb_id for e in entries})
        unhydrated = [e for e in entries if (e.tmdb_id, e.namespace) not in stored]
        pending = len(unhydrated) > self.hydrate_limit

        if unhydrated:
            hydrated = await self._hydrate(db, unhydrated[: self.hydrate_limit])
            stored.update(hydrated)

        rows = await self.titles.stored_availability(
            db, [t.id for t in stored.values()]
        )

        resolved: list[_Resolved] = []
        for entry in entries:
            title = stored.get((entry.tmdb_id, entry.namespace))
            if title is None:
                continue
            if kind is not None and title.kind != kind.value:
                continue
            row = rows.get(title.id)
            if row is None or not row.is_fresh(self.titles.availability_ttl):
                row = await self.titles.store_snapshot(db, title, entry.snapshot, row)
                rows[title.id] = row
            resolved.append(_Resolved(entry=entry, title=title, availability=row))

        return resolved, pending

    async def _hydrate(
        self, db: AsyncSession, entries: list[LibraryEntry]
    ) -> dict[tuple[int, str], Title]:
        """
        Fetch TMDB metadata for library titles Grotto hasn't seen before.

        One summary call each, several at a time. The payloads are fetched
        concurrently and written one at a time, because the TMDB client is
        happy with concurrency and the database session is not.
        """
        limiter = asyncio.Semaphore(HYDRATE_CONCURRENCY)

        async def fetch(entry: LibraryEntry) -> tuple[LibraryEntry, dict[str, Any] | None]:
            async with limiter:
                try:
                    if entry.namespace == NAMESPACE_MOVIE:
                        return entry, await self.tmdb.get_movie_summary(entry.tmdb_id)
                    return entry, await self.tmdb.get_show_summary(entry.tmdb_id)
                except TmdbError:
                    # A title TMDB can't answer for is one card missing from a
                    # grid, not a failed page.
                    return entry, None

        async with self.tmdb:
            payloads = await asyncio.gather(*(fetch(e) for e in entries))

        hydrated: dict[tuple[int, str], Title] = {}
        for entry, payload in payloads:
            if payload is None:
                continue
            title = await self.titles.upsert_title(
                db, payload, entry.namespace, series_type=entry.series_type
            )
            hydrated[(entry.tmdb_id, entry.namespace)] = title
        return hydrated

    # ------------------------------------------------------------------
    # Hero slides
    # ------------------------------------------------------------------

    async def _slide(
        self,
        db: AsyncSession,
        resolved: _Resolved,
        kicker: str,
        icon: HeroKicker,
        state: UserTitleState,
    ) -> HeroSlide:
        """A hero slide for a title the server has."""
        return await self._build_slide(
            db,
            resolved.title,
            resolved.availability,
            kicker,
            icon,
            state,
            series_type=resolved.entry.series_type,
        )

    async def _slide_from_card(
        self,
        db: AsyncSession,
        card: TitleCard,
        kicker: str,
        icon: HeroKicker,
        state: UserTitleState,
    ) -> HeroSlide:
        """
        A hero slide for a title that only came from a TMDB list.

        A list entry has no certification or runtime, and the hero shows both,
        so this is the one place a browse surface pays for a summary call on a
        title the server doesn't have. Three slides, cached for a day.
        """
        namespace = NAMESPACE_MOVIE if card.kind is TitleKind.MOVIE else NAMESPACE_TV
        stored = await self.titles.stored_titles(db, {card.tmdb_id})
        title = stored.get((card.tmdb_id, namespace))
        rows = await self.titles.stored_availability(db, [title.id]) if title else {}
        availability = rows.get(title.id) if title else None
        if title is None or availability is None:
            # Nothing cached to build on, so fall back to what the card knows.
            return HeroSlide(
                **card.model_dump(), kicker=kicker, kicker_icon=icon
            )
        return await self._build_slide(db, title, availability, kicker, icon, state)

    async def _build_slide(
        self,
        db: AsyncSession,
        title: Title,
        availability: TitleAvailability,
        kicker: str,
        icon: HeroKicker,
        state: UserTitleState,
        series_type: str | None = None,
    ) -> HeroSlide:
        """
        Fill in the fields only the hero shows, then build the slide.

        The summary call is normally a cache hit: a title the server has was
        hydrated on the way here.
        """
        season_count: int | None = None
        try:
            if title.tmdb_namespace == NAMESPACE_MOVIE:
                payload = await self.tmdb.get_movie_summary(title.tmdb_id)
            else:
                payload = await self.tmdb.get_show_summary(title.tmdb_id)
                season_count = payload.get("number_of_seasons")
            title = await self.titles.upsert_title(
                db, payload, title.tmdb_namespace, series_type=series_type
            )
        except TmdbError:
            # The slide is still worth showing with what's cached.
            pass

        return HeroSlide(
            **TitleService.card_fields(title, availability, state),
            kicker=kicker,
            kicker_icon=icon,
            overview=title.overview,
            certification=title.certification,
            runtime=title.runtime,
            season_count=season_count,
        )


# ---------------------------------------------------------------------------
# Filtering and sorting
# ---------------------------------------------------------------------------


def _on_server(entries: list[LibraryEntry]) -> list[LibraryEntry]:
    return [e for e in entries if e.is_on_server]


def _by_added(entries: list[LibraryEntry]) -> list[LibraryEntry]:
    """
    Newest on the server first, undated last.

    Also the order hydration walks, so the first browse against a cold cache
    fills in the titles someone is most likely to be looking for.
    """
    return sorted(
        entries,
        key=lambda e: (e.added_at is not None, e.added_at or datetime.min),
        reverse=True,
    )


def _chip_matches(status: AvailabilityStatus, chip: BrowseAvailability) -> bool:
    """Whether a status belongs under an availability chip."""
    if chip is BrowseAvailability.ALL:
        return True
    return status in CHIP_STATUSES[chip]


def _is_off_server(card: TitleCard) -> bool:
    return card.availability.status in CHIP_STATUSES[BrowseAvailability.NOT_ON_SERVER]


def _is_dubbed(availability: TitleAvailability) -> bool:
    """
    Whether the file on the server has a dub.

    Reads the audio languages Sonarr reports, which is what Grotto knows until
    the streaming slice probes the files itself. A title with no audio info -
    anything not on the server - is not claimed as dubbed.
    """
    return any(
        (lang or "").strip().lower() not in ORIGINAL_AUDIO
        for lang in availability.audio_languages or []
    )


def _sorted(resolved: list[_Resolved], sort: BrowseSort) -> list[_Resolved]:
    """
    Apply a sort order, always putting titles with nothing to sort on last.

    A title TMDB has no rating or year for shouldn't lead "highest rated" just
    because None sorts low.
    """
    if sort is BrowseSort.RATING:
        return sorted(
            resolved,
            key=lambda r: (r.title.tmdb_rating is not None, r.title.tmdb_rating or 0),
            reverse=True,
        )
    if sort is BrowseSort.YEAR:
        return sorted(
            resolved,
            key=lambda r: (r.title.year is not None, r.title.year or 0),
            reverse=True,
        )
    if sort is BrowseSort.AZ:
        return sorted(resolved, key=lambda r: (r.title.title or "").casefold())
    # ADDED: the entries already arrive newest-first.
    return resolved


def _slug(value: str) -> str:
    """A row id fragment for a genre name."""
    return "".join(c if c.isalnum() else "-" for c in value.lower()).strip("-")
