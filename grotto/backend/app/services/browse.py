"""
browse.py

Builds the three browse surfaces: Home, a category page's Featured view, and
Browse all.

All three are views over one Sonarr/Radarr snapshot (app/services/library.py)
and what is popular on Prowlarr's indexers, with the viewer's own list, ratings
and progress laid over them. Nothing here
invents a card shape - everything is a TitleCard, so one React component
renders the lot.

Example:
    from app.services.browse import BrowseService

    service = BrowseService()
    home = await service.home(db)
    print([row.title for row in home.rows])
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Request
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
from app.services.availability import AvailabilitySnapshot, AvailabilityStatus
from app.services.library import (
    LibraryEntry,
    LibrarySnapshot,
    LibraryUnavailableError,
    ServerLibrary,
    Title,
    TitleKey,
    search_cache,
    with_request,
)
from app.services.progress import WatchProgressService
from app.services.prowlarr import PROWLARR_ERRORS, ReleaseName, ReleaseNames
from app.services.requests import RequestService
from app.services.titles import TitleService
from app.services.user_state import UserTitleState
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How many of the indexers' current titles the pages are built from.
POPULAR_LIMIT = 100
# How long that list is reused, and how soon to ask again when it failed.
POPULAR_TTL_SECONDS = 1800
POPULAR_RETRY_SECONDS = 60
# How many popular titles a hero shows after the server's own.
POPULAR_SLIDES = 3

# How many cards a rail holds. More than fits on screen, so there is always
# something to scroll to, and few enough that a row isn't a page of its own.
ROW_LIMIT = 12
# Genre rails on a Featured view, by how much of that genre the server has.
FEATURED_GENRE_ROWS = 3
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


# One list feeds every page, so pages loading together wait for one search.
_popular_lock = asyncio.Lock()


class BrowseService:
    """Builds Home, the Featured views, and the Browse all grid."""

    def __init__(
        self,
        titles: TitleService | None = None,
        library: ServerLibrary | None = None,
    ) -> None:
        self._titles = titles
        self._library = library
        self.page_size = get_settings().BROWSE_PAGE_SIZE

    @property
    def titles(self) -> TitleService:
        if self._titles is None:
            self._titles = TitleService(library=self._library)
        return self._titles

    @property
    def library(self) -> ServerLibrary:
        if self._library is None:
            self._library = ServerLibrary()
        return self._library

    # ------------------------------------------------------------------
    # Home
    # ------------------------------------------------------------------

    async def home(
        self, db: AsyncSession, user_id: int | None = None, indexers: bool = True
    ) -> RowsPage:
        """
        Home: a hero over Continue watching, Your requests, what's popular on
        the indexers, and New on Grotto.

        Without ``indexers`` the popular rows are empty and nothing waits on
        Prowlarr.

        The client hides any row with nothing in it, so a viewer who hasn't
        watched or requested anything still gets a finished-looking page
        rather than two empty headings.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        on_server = [e for e in self._entries(library, {}) if _is_on_server(e)]
        requested = await self._requested_cards(db, user_id, library, state)
        watching = await self._continue_cards(db, user_id, library, state)
        popular = await self._popular(db, library) if indexers else []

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
            *(
                TitleRow(
                    id=f"popular-{kind.value}",
                    title=f"Popular {KIND_LABELS[kind]}",
                    items=[
                        _card(e, state) for e in popular if e.title.kind == kind.value
                    ][:ROW_LIMIT],
                )
                for kind in TitleKind
            ),
            TitleRow(
                id="new",
                title="New on Grotto",
                availability=BrowseAvailability.ON_SERVER,
                items=[_card(e, state) for e in on_server[:ROW_LIMIT]],
            ),
        ]

        hero: list[HeroSlide] = []
        if on_server:
            newest = on_server[0]
            hero.append(_slide(newest, "Just added", HeroKicker.CHECK, state))
            top_rated = _top_rated(on_server[1:])
            if top_rated is not None:
                hero.append(
                    _slide(
                        top_rated, "Top rated on your server", HeroKicker.SPARKLE, state
                    )
                )
        hero += _popular_slides(popular, state)

        await db.commit()
        return RowsPage(hero=hero, rows=rows)

    async def _continue_cards(
        self,
        db: AsyncSession,
        user_id: int | None,
        library: LibrarySnapshot,
        state: UserTitleState,
        kind: TitleKind | None = None,
    ) -> list[TitleCard]:
        """
        The Continue watching row: what this viewer is partway through.

        Built from `watch_progress` rather than from the library, so the order
        is "when did you last watch this" rather than anything about the
        server.

        The progress on each card comes from the row that put it here rather
        than from the shared user state, because the two can differ: once an
        episode is finished, the row shows the *next* episode and the card's
        progress has to say so.
        """
        if user_id is None:
            return []

        rows = await WatchProgressService().continue_watching(
            db, user_id, self.library, library, kind=kind
        )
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

        await RequestService.reconcile(
            db,
            {r.title_key: library.availability(r.title_key) for r in requests},
            # The snapshot is shared and can be minutes old, which reconcile
            # needs to know before it believes an absence.
            evidence_age_seconds=library.age_seconds,
        )

        # Re-read, because the sweep may well have closed some of these out,
        # and a row that still listed them would be the whole bug again.
        # Several requests can name the same title - a season, then another
        # season - and it should still be one card.
        by_title: dict[TitleKey, Request] = {}
        for request in await RequestService.open_for_user(db, user_id):
            by_title.setdefault(request.title_key, request)

        requested = await RequestService.open_by_title(db)
        cards: list[TitleCard] = []
        for key, request in list(by_title.items())[:ROW_LIMIT]:
            entry = library.entries.get(key)
            # shortcut: no poster until Sonarr/Radarr has the title, store its URL when the row needs it
            title = entry.title if entry else Title(
                namespace=request.namespace,
                external_id=request.external_id,
                kind=request.kind,
                title=request.title,
                year=request.year,
            )
            snapshot = with_request(library.availability(key), requested.get(key))
            cards.append(TitleCard(**TitleService.card_fields(title, snapshot, state)))
        return cards

    # ------------------------------------------------------------------
    # Featured
    # ------------------------------------------------------------------

    async def featured(
        self,
        db: AsyncSession,
        kind: TitleKind,
        user_id: int | None = None,
        indexers: bool = True,
    ) -> RowsPage:
        """
        A category page's Featured view: a hero over what's popular on the
        indexers, what's new here, what's on its way, and the three strongest
        genres across all of it.

        Without ``indexers`` it is the server's own titles alone.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        entries = self._entries(library, await RequestService.open_by_title(db), kind)

        on_server = [e for e in entries if _is_on_server(e)]
        coming = [
            e for e in entries if _chip_matches(e.snapshot, BrowseAvailability.COMING_SOON)
        ]

        popular = await self._popular(db, library, kind) if indexers else []
        here = {e.title.key for e in on_server}

        rows: list[TitleRow] = [
            TitleRow(
                id=f"{kind.value}-continue",
                title="Continue watching",
                still=True,
                items=await self._continue_cards(
                    db, user_id, library, state, kind=kind
                ),
            ),
            TitleRow(
                id=f"{kind.value}-popular",
                title="Popular right now",
                subtitle="From your indexers",
                items=[_card(e, state) for e in popular[:ROW_LIMIT]],
            ),
            TitleRow(
                id=f"{kind.value}-new",
                title=(
                    "New episodes on Grotto"
                    if kind is TitleKind.SHOW
                    else "New on Grotto"
                ),
                availability=BrowseAvailability.ON_SERVER,
                items=[_card(e, state) for e in on_server[:ROW_LIMIT]],
            ),
            TitleRow(
                id=f"{kind.value}-coming",
                title="Coming soon to your server",
                subtitle="Requested and downloading",
                availability=BrowseAvailability.COMING_SOON,
                items=[_card(e, state) for e in coming[:ROW_LIMIT]],
            ),
            *self._genre_rows(
                kind, on_server + [e for e in popular if e.title.key not in here], state
            ),
        ]

        hero = self._featured_hero(kind, on_server, state)
        hero += _popular_slides(popular, state)
        await db.commit()
        return RowsPage(hero=hero, rows=rows)

    def _genre_rows(
        self, kind: TitleKind, entries: list[LibraryEntry], state: UserTitleState
    ) -> list[TitleRow]:
        """
        A rail for each of the three genres with the most titles, best first.
        """
        counts: dict[str, int] = {}
        for entry in entries:
            for genre in entry.title.genres:
                counts[genre] = counts.get(genre, 0) + 1

        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        rows: list[TitleRow] = []
        for genre, _ in ranked[:FEATURED_GENRE_ROWS]:
            items = sorted(
                (e for e in entries if genre in e.title.genres),
                key=lambda e: e.title.rating or 0,
                reverse=True,
            )
            rows.append(
                TitleRow(
                    id=f"{kind.value}-genre-{_slug(genre)}",
                    title=genre,
                    link_label=f"See all {genre.lower()}",
                    genre=genre,
                    items=[_card(e, state) for e in items[:ROW_LIMIT]],
                )
            )
        return rows

    def _featured_hero(
        self, kind: TitleKind, on_server: list[LibraryEntry], state: UserTitleState
    ) -> list[HeroSlide]:
        """The best thing here, then the newest thing here."""
        top_rated = _top_rated(on_server)
        if top_rated is None:
            return []

        slides = [
            _slide(
                top_rated,
                f"Top rated {KIND_LABELS[kind]} on your server",
                HeroKicker.SPARKLE,
                state,
            )
        ]
        newest = next((e for e in on_server if e is not top_rated), None)
        if newest is not None:
            kicker = "Just added" if kind is TitleKind.MOVIE else "New episodes"
            slides.append(_slide(newest, kicker, HeroKicker.CHECK, state))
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
        One page of the Browse all grid: your library, then what's popular on
        the indexers, in the chosen order.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        entries = self._entries(library, await RequestService.open_by_title(db), kind)
        entries += [
            e
            for e in await self._popular(db, library, kind)
            if e.title.key not in library.entries
        ]

        mine = [e for e in entries if _chip_matches(e.snapshot, availability)]
        if genre:
            mine = [e for e in mine if genre in e.title.genres]
        if audio is BrowseAudio.DUB:
            # shortcut: reads every matching show's episodes, cache languages for longer if a big library is slow
            details = await asyncio.gather(*(self.library.with_episodes(e) for e in mine))
            mine = [
                e for e, detail in zip(mine, details, strict=True) if _is_dubbed(detail)
            ]
        mine = _sorted(mine, sort)

        offset = (page - 1) * self.page_size
        end = offset + self.page_size
        return BrowsePage(
            items=[_card(e, state) for e in mine[offset:end]],
            page=page,
            has_more=len(mine) > end,
            genres=sorted({g for e in entries for g in e.title.genres}),
        )

    # ------------------------------------------------------------------
    # Popular on the indexers
    # ------------------------------------------------------------------

    async def _popular(
        self, db: AsyncSession, library: LibrarySnapshot, kind: TitleKind | None = None
    ) -> list[LibraryEntry]:
        """
        What the indexers list as current, the most peers first.

        Entries like the library's own, so everything here treats the two
        alike. Empty when Prowlarr, or both Sonarr and Radarr, can't answer:
        the pages still have the server's own titles.
        """
        try:
            named = await self.library.titles_for_releases(await _popular_releases())
        except LibraryUnavailableError as e:
            logger.warning(f"Popular titles couldn't be looked up: {e}")
            return []

        requested = await RequestService.open_by_title(db)
        found: dict[TitleKey, LibraryEntry] = {}
        for title, _ in named:
            if kind is not None and title.kind != kind.value:
                continue
            key = title.key
            entry = library.entries.get(key) or LibraryEntry(
                title=title, added_at=None, snapshot=library.availability(key)
            )
            found.setdefault(
                key,
                replace(entry, snapshot=with_request(entry.snapshot, requested.get(key))),
            )
        return list(found.values())

    # ------------------------------------------------------------------
    # Library entries -> cards
    # ------------------------------------------------------------------

    @staticmethod
    def _entries(
        library: LibrarySnapshot,
        requested: dict[TitleKey, str],
        kind: TitleKind | None = None,
    ) -> list[LibraryEntry]:
        """The library newest first, with open requests laid over it."""
        return _by_added(
            [
                replace(entry, snapshot=with_request(entry.snapshot, requested.get(key)))
                for key, entry in library.entries.items()
                if kind is None or entry.title.kind == kind.value
            ]
        )


async def _popular_releases() -> list[ReleaseName]:
    """The titles in the indexers' current lists, shared by every page."""
    key = "popular", POPULAR_LIMIT
    async with _popular_lock:
        releases = search_cache.get(key)
        if releases is None:
            ttl_seconds = POPULAR_TTL_SECONDS
            try:
                releases = await ReleaseNames("", rank=lambda r: -r.popularity).first(
                    POPULAR_LIMIT
                )
            except PROWLARR_ERRORS as e:
                logger.warning(f"Prowlarr couldn't say what's popular: {e}")
                releases, ttl_seconds = [], POPULAR_RETRY_SECONDS
            search_cache.set(key, releases, ttl_seconds)
    return releases


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------


def _card(entry: LibraryEntry, state: UserTitleState) -> TitleCard:
    return TitleCard(**TitleService.card_fields(entry.title, entry.snapshot, state))


# ---------------------------------------------------------------------------
# Hero slides
# ---------------------------------------------------------------------------


def _popular_slides(
    popular: list[LibraryEntry], state: UserTitleState
) -> list[HeroSlide]:
    """The most popular titles the server hasn't got, if they have a backdrop."""
    missing = [
        e
        for e in popular
        if e.title.backdrop_path
        and _chip_matches(e.snapshot, BrowseAvailability.NOT_ON_SERVER)
    ]
    return [
        _slide(e, "Popular right now", HeroKicker.SPARKLE, state)
        for e in missing[:POPULAR_SLIDES]
    ]


def _top_rated(entries: list[LibraryEntry]) -> LibraryEntry | None:
    return max(entries, key=lambda e: e.title.rating or 0, default=None)


def _slide(
    entry: LibraryEntry, kicker: str, icon: HeroKicker, state: UserTitleState
) -> HeroSlide:
    """A hero slide: the card, plus the fields only the hero shows."""
    title = entry.title
    return HeroSlide(
        **TitleService.card_fields(title, entry.snapshot, state),
        kicker=kicker,
        kicker_icon=icon,
        overview=title.overview,
        certification=title.certification,
        runtime=title.runtime,
        season_count=title.season_count,
    )


# ---------------------------------------------------------------------------
# Filtering and sorting
# ---------------------------------------------------------------------------


def _is_on_server(entry: LibraryEntry) -> bool:
    return _chip_matches(entry.snapshot, BrowseAvailability.ON_SERVER)


def _by_added(entries: list[LibraryEntry]) -> list[LibraryEntry]:
    """Newest on the server first, undated last."""
    return sorted(
        entries,
        key=lambda e: (e.added_at is not None, e.added_at or datetime.min),
        reverse=True,
    )


def _chip_matches(snapshot: AvailabilitySnapshot, chip: BrowseAvailability) -> bool:
    """Whether a title belongs under an availability chip."""
    if chip is BrowseAvailability.ALL:
        return True
    return snapshot.status in CHIP_STATUSES[chip]


def _is_dubbed(availability: AvailabilitySnapshot) -> bool:
    """
    Whether the file on the server has a dub.

    A title with no audio info - anything not on the server - is not claimed
    as dubbed.
    """
    return any(
        lang.lower() not in ORIGINAL_AUDIO for lang in availability.audio_languages
    )


def _sorted(entries: list[LibraryEntry], sort: BrowseSort) -> list[LibraryEntry]:
    """
    Apply a sort order, always putting titles with nothing to sort on last.

    A title with no rating or year shouldn't lead "highest rated" just
    because None sorts low.
    """
    if sort is BrowseSort.RATING:
        return sorted(
            entries,
            key=lambda e: (e.title.rating is not None, e.title.rating or 0),
            reverse=True,
        )
    if sort is BrowseSort.YEAR:
        return sorted(
            entries,
            key=lambda e: (e.title.year is not None, e.title.year or 0),
            reverse=True,
        )
    if sort is BrowseSort.AZ:
        return sorted(entries, key=lambda e: e.title.title.casefold())
    # ADDED: the entries already arrive newest-first.
    return entries


def _slug(value: str) -> str:
    """A row id fragment for a genre name."""
    return "".join(c if c.isalnum() else "-" for c in value.lower()).strip("-")
