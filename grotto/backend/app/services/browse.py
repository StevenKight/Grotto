"""
browse.py

Builds the three browse surfaces: Home, a category page's Featured view, and
Browse all.

All three are the same join seen from different angles. What the server has
comes from one Sonarr/Radarr snapshot (app/services/library.py), and what each
card says comes from the stored `titles` row for it. A library title with no
stored row is left out. Nothing here invents a card shape - everything is a
TitleCard, so one React component renders the lot.

Example:
    from app.services.browse import BrowseService

    service = BrowseService()
    home = await service.home(db)
    print([row.title for row in home.rows])
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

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
from app.services.user_state import UserTitleState

# How many cards a rail holds. More than fits on screen, so there is always
# something to scroll to, and few enough that a row isn't a page of its own.
ROW_LIMIT = 12
# Genre rails on a Featured view, by how much of that genre the server has.
FEATURED_GENRE_ROWS = 3
# Which TMDB namespaces a category page draws its library titles from. Anime
# reads both: an anime film is a movie and an anime series is a series, and
# the page shows them together.
KIND_NAMESPACES: dict[TitleKind, tuple[str, ...]] = {
    TitleKind.MOVIE: (NAMESPACE_MOVIE,),
    TitleKind.SHOW: (NAMESPACE_TV,),
    TitleKind.ANIME: (NAMESPACE_MOVIE, NAMESPACE_TV),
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
    A library entry joined with its stored title.

    Only entries Grotto has a `titles` row for get one of these, which is what
    makes them safe to show, filter, and sort.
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

    async def home(self, db: AsyncSession, user_id: int | None = None) -> RowsPage:
        """
        Home: a hero over Continue watching, Your requests, and New on Grotto.

        The client hides any row with nothing in it, so a viewer who hasn't
        watched or requested anything still gets a finished-looking page
        rather than two empty headings.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        on_server = await self._resolve(db, _by_added(_on_server(library.entries)))
        requested = await self._requested_cards(db, user_id, library, state)
        watching = await self._continue_cards(db, user_id, state)

        # shortcut: no Trending or Because you loved row (were TMDB), add when Prowlarr popularity is wired up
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
                id="new",
                title="New on Grotto",
                availability=BrowseAvailability.ON_SERVER,
                items=[r.card(state) for r in on_server[:ROW_LIMIT]],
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

    # ------------------------------------------------------------------
    # Featured
    # ------------------------------------------------------------------

    async def featured(
        self, db: AsyncSession, kind: TitleKind, user_id: int | None = None
    ) -> RowsPage:
        """
        A category page's Featured view: a hero over what's new here, what's
        on its way, and the server's three strongest genres.
        """
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        entries = self._entries_for_kind(library, kind)
        resolved = await self._resolve(db, _by_added(entries), kind=kind)

        on_server = [r for r in resolved if r.entry.is_on_server]
        coming = [r for r in resolved if r.entry.is_coming_soon]

        # shortcut: no Trending, Airing or Popular-missing rows (were TMDB), add when Prowlarr popularity is wired up
        rows: list[TitleRow] = [
            TitleRow(
                id=f"{kind.value}-continue",
                title="Continue watching",
                still=True,
                items=await self._continue_cards(db, user_id, state, kind=kind),
            ),
            TitleRow(
                id=f"{kind.value}-new",
                title=(
                    "New episodes on Grotto"
                    if kind is TitleKind.SHOW
                    else "New on Grotto"
                ),
                availability=BrowseAvailability.ON_SERVER,
                items=[r.card(state) for r in on_server[:ROW_LIMIT]],
            ),
            TitleRow(
                id=f"{kind.value}-coming",
                title="Coming soon to your server",
                subtitle="Requested and downloading",
                availability=BrowseAvailability.COMING_SOON,
                items=[r.card(state) for r in coming[:ROW_LIMIT]],
            ),
            *self._genre_rows(kind, on_server, state),
        ]

        hero = self._featured_hero(kind, on_server, state)
        await db.commit()
        return RowsPage(hero=hero, rows=rows)

    def _genre_rows(
        self, kind: TitleKind, on_server: list[_Resolved], state: UserTitleState
    ) -> list[TitleRow]:
        """
        A rail for each of the server's three strongest genres, best first.

        Ranked by how many titles of that genre the server actually has, so
        the rows reflect this library rather than a fixed list.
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

    def _featured_hero(
        self, kind: TitleKind, on_server: list[_Resolved], state: UserTitleState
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
        newest = next((r for r in on_server if r is not top_rated), None)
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
        """One page of the Browse all grid: your library in the chosen order."""
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()
        resolved = await self._resolve(
            db, _by_added(self._entries_for_kind(library, kind)), kind=kind
        )

        mine = [r for r in resolved if _chip_matches(r.entry.snapshot.status, availability)]
        if genre:
            mine = [r for r in mine if genre in (r.title.genres or [])]
        if audio is BrowseAudio.DUB:
            mine = [r for r in mine if _is_dubbed(r.availability)]
        mine = _sorted(mine, sort)

        # shortcut: library titles only, no genre menu (rest was TMDB), extend when another source exists
        offset = (page - 1) * self.page_size
        end = offset + self.page_size
        await db.commit()
        return BrowsePage(
            items=[r.card(state) for r in mine[offset:end]],
            page=page,
            has_more=len(mine) > end,
            genres=[],
        )

    # ------------------------------------------------------------------
    # Library entries -> cards
    # ------------------------------------------------------------------

    def _entries_for_kind(
        self, library: LibrarySnapshot, kind: TitleKind
    ) -> list[LibraryEntry]:
        """
        The library entries a category page could show.

        Narrowed by namespace, and by Sonarr's series type where it has one.
        The rest is settled by ``_resolve``, where the title's kind is known.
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

    async def _resolve(
        self,
        db: AsyncSession,
        entries: list[LibraryEntry],
        kind: TitleKind | None = None,
    ) -> list[_Resolved]:
        """Join library entries to their stored titles, keeping their order."""
        stored = await self.titles.stored_titles(
            db, {e.tmdb_id for e in entries if e.tmdb_id is not None}
        )
        rows = await self.titles.stored_availability(
            db, [t.id for t in stored.values()]
        )

        resolved: list[_Resolved] = []
        for entry in entries:
            title = stored.get((entry.tmdb_id, entry.namespace))
            # shortcut: no `titles` row means skipped (was a TMDB fetch), build it from the Sonarr/Radarr record next
            if title is None or (kind is not None and title.kind != kind.value):
                continue
            row = rows.get(title.id)
            if row is None or not row.is_fresh(self.titles.availability_ttl):
                row = await self.titles.store_snapshot(db, title, entry.snapshot, row)
                rows[title.id] = row
            resolved.append(_Resolved(entry=entry, title=title, availability=row))

        return resolved


# ---------------------------------------------------------------------------
# Hero slides
# ---------------------------------------------------------------------------


def _top_rated(resolved: list[_Resolved]) -> _Resolved | None:
    return max(resolved, key=lambda r: r.title.tmdb_rating or 0, default=None)


def _slide(
    resolved: _Resolved, kicker: str, icon: HeroKicker, state: UserTitleState
) -> HeroSlide:
    """A hero slide: the card, plus the fields only the hero shows."""
    title = resolved.title
    # shortcut: season_count is never set (was TMDB), read it from Sonarr when library metadata is kept
    return HeroSlide(
        **TitleService.card_fields(title, resolved.availability, state),
        kicker=kicker,
        kicker_icon=icon,
        overview=title.overview,
        certification=title.certification,
        runtime=title.runtime,
    )


# ---------------------------------------------------------------------------
# Filtering and sorting
# ---------------------------------------------------------------------------


def _on_server(entries: list[LibraryEntry]) -> list[LibraryEntry]:
    return [e for e in entries if e.is_on_server]


def _by_added(entries: list[LibraryEntry]) -> list[LibraryEntry]:
    """Newest on the server first, undated last."""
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

    A title with no rating or year shouldn't lead "highest rated" just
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
