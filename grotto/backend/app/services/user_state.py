"""
user_state.py

What one user has said about a title: it's on my list, here's what I thought
of it, and here's how far I got.

Three small tables, and one loader that matters more than any of them. Every
list endpoint in Grotto returns the same TitleCard, and three of that card's
fields - ``in_my_list``, ``my_rating``, and ``progress`` - are about the
person asking rather than about the title. ``load_user_state`` answers all
three for a whole page of cards in three queries, so a browse grid doesn't
become fifty.

My list is also the one surface that is a *to-request* list as much as a
watchlist: the banner at the top counts what you saved that the server hasn't
got, and the rail under it shows what turned up since you saved it. Both are
computed here, from ``list_items.added_at`` against when Sonarr/Radarr got the
file.

Example:
    from app.services.user_state import ListService, load_user_state

    state = await load_user_state(db, user.id)
    card = TitleCard(**TitleService.card_fields(title, snapshot, state))
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import add_or_find
from app.db.models import (
    ListItem,
    Rating,
    utcnow,
)
from app.schemas.browse import BrowseAvailability, BrowseSort
from app.schemas.me import (
    AvailabilityCounts,
    KindCounts,
    MyListEntry,
    MyListPage,
    RequestableTitle,
)
from app.schemas.titles import Availability, IndexerState, TitleKind, TitleProgress
from app.services.availability import AvailabilitySnapshot, AvailabilityStatus
from app.services.indexer_check import checks
from app.services.library import ServerLibrary, Title, TitleKey, with_request

# How recently a title must have arrived to make the "Now on your server" rail.
ARRIVALS_WINDOW_DAYS = 14

# Which statuses sit under each availability chip, on My list and Browse all
# alike. Ask `chip_matches` rather than this whether a title belongs under one:
# a show can be downloading and on the server at once.
CHIP_STATUSES: dict[BrowseAvailability, tuple[AvailabilityStatus, ...]] = {
    BrowseAvailability.ON_SERVER: (
        AvailabilityStatus.READY,
        AvailabilityStatus.PARTIAL,
    ),
    BrowseAvailability.COMING_SOON: (
        # In the order the Coming soon row shows them.
        AvailabilityStatus.DOWNLOADING,
        AvailabilityStatus.SEARCHING,
        AvailabilityStatus.REQUESTED,
    ),
    BrowseAvailability.NOT_ON_SERVER: (AvailabilityStatus.MISSING,),
}


@dataclass
class UserTitleState:
    """
    One user's list, ratings, and watch progress, indexed by title.

    Built once per request and handed to every card on the page, which is what
    keeps ``in_my_list`` from being a query per card.
    """

    listed: set[TitleKey] = field(default_factory=set)
    ratings: dict[TitleKey, int] = field(default_factory=dict)
    progress: dict[TitleKey, TitleProgress] = field(default_factory=dict)

    def card_fields(self, key: TitleKey) -> dict[str, Any]:
        """The three per-user fields of a TitleCard."""
        return {
            "in_my_list": key in self.listed,
            "my_rating": self.ratings.get(key),
            "progress": self.progress.get(key),
        }


# What an anonymous or unknown user looks like: nothing saved, nothing rated.
# Shared so callers without a user don't each allocate their own.
EMPTY_USER_STATE = UserTitleState()


async def load_user_state(db: AsyncSession, user_id: int) -> UserTitleState:
    """
    Load one user's list membership, ratings, and watch progress.

    Three queries, once per request, and then every card on the page is a dict
    lookup. What comes back is bounded by how much *this person* has saved,
    rated, and watched, so the whole lot is loaded rather than narrowed to the
    page.
    """
    # Imported here rather than at module scope: the progress service reads
    # this module's schemas, so the dependency only runs the other way at
    # call time.
    from app.services.progress import WatchProgressService

    listed = await db.execute(
        select(ListItem.namespace, ListItem.external_id).where(
            ListItem.user_id == user_id
        )
    )
    rated = await db.execute(
        select(Rating.namespace, Rating.external_id, Rating.value).where(
            Rating.user_id == user_id
        )
    )
    return UserTitleState(
        listed={(namespace, external_id) for namespace, external_id in listed},
        ratings={(namespace, external_id): value for namespace, external_id, value in rated},
        progress=await WatchProgressService().by_title(db, user_id),
    )


# A saved title, its details, and where it stands.
_Saved = tuple[ListItem, Title, AvailabilitySnapshot]


class ListService:
    """Reads and writes My list."""

    def __init__(self, library: ServerLibrary | None = None) -> None:
        self._library = library

    @property
    def library(self) -> ServerLibrary:
        if self._library is None:
            self._library = ServerLibrary()
        return self._library

    async def add(
        self, db: AsyncSession, user_id: int, title: Title, added_at: datetime | None = None
    ) -> ListItem:
        """
        Put a title on the list, or leave it where it is.

        Idempotent: pressing + twice is the same as pressing it once. Undo is
        this call with the original ``added_at``, which is why the date is a
        parameter rather than always now - restoring a removal shouldn't move
        the title to the top of a list sorted by when it was saved.
        """
        query = select(ListItem).where(
            ListItem.user_id == user_id, _is(ListItem, title.key)
        )
        row = await db.scalar(query)
        if row is None:
            new = ListItem(
                user_id=user_id,
                namespace=title.namespace,
                external_id=title.external_id,
                title=title.title,
                year=title.year,
                kind=title.kind,
                added_at=added_at or utcnow(),
            )
            row = await add_or_find(db, new, lambda: db.scalar(query))
        if added_at is not None:
            row.added_at = added_at
        await db.flush()
        return row

    async def remove(self, db: AsyncSession, user_id: int, key: TitleKey) -> datetime | None:
        """
        Take a title off the list. Idempotent.

        Returns when it was saved, for Undo, or None if it wasn't on the list.
        """
        return await db.scalar(
            delete(ListItem)
            .where(ListItem.user_id == user_id, _is(ListItem, key))
            .returning(ListItem.added_at)
        )

    async def page(
        self,
        db: AsyncSession,
        user_id: int,
        *,
        availability: BrowseAvailability = BrowseAvailability.ALL,
        kind: TitleKind | None = None,
        sort: BrowseSort = BrowseSort.ADDED,
    ) -> MyListPage:
        """
        The whole My list page: the filtered grid, plus the three things that
        describe the list as a whole.

        The chip counts, the arrivals rail, and the request-all banner are all
        computed over everything saved rather than over what the filters show,
        because each is a statement about the list - a banner that changed its
        number when you pressed a chip would be answering a different question
        each time.
        """
        rows = await self._entries(db, user_id)

        state = await load_user_state(db, user_id)

        missing = [r for r in rows if r[2].status == AvailabilityStatus.MISSING]
        # So that requesting one, or all, can warn. Nothing is queued from here.
        states = await checks.states([title.key for _, title, _ in missing])

        of_kind = [row for row in rows if kind is None or row[1].kind == kind.value]
        shown = [row for row in of_kind if chip_matches(row[2], availability)]
        entries = [
            _entry(item, title, row, state, states.get(title.key))
            for item, title, row in shown
        ]

        cutoff = utcnow() - timedelta(days=ARRIVALS_WINDOW_DAYS)
        arrivals = [
            _entry(item, title, row, state)
            for item, title, row in rows
            if chip_matches(row, BrowseAvailability.ON_SERVER)
            and (arrived := _arrived_at(item, row)) is not None
            and arrived >= cutoff
        ]
        arrivals.sort(key=lambda e: e.arrived_at or e.added_at, reverse=True)

        return MyListPage(
            items=_sorted(entries, sort),
            arrivals=arrivals,
            counts=AvailabilityCounts(
                all=len(of_kind),
                on=_count(of_kind, BrowseAvailability.ON_SERVER),
                coming=_count(of_kind, BrowseAvailability.COMING_SOON),
                not_on_server=_count(of_kind, BrowseAvailability.NOT_ON_SERVER),
            ),
            kind_counts=KindCounts(
                movie=sum(1 for _, t, _ in rows if t.kind == TitleKind.MOVIE.value),
                show=sum(1 for _, t, _ in rows if t.kind == TitleKind.SHOW.value),
                anime=sum(1 for _, t, _ in rows if t.kind == TitleKind.ANIME.value),
            ),
            requestable=[
                RequestableTitle(
                    title_id=title.title_id,
                    title=title.title,
                    poster_path=title.poster_path,
                    indexer_state=states[title.key],
                )
                for _, title, _ in missing
            ],
        )

    async def _entries(self, db: AsyncSession, user_id: int) -> list[_Saved]:
        """
        Every saved title with its details and where it stands.

        One library read covers the whole list, however long it is. Shows that
        are here also have their episodes read, because only a file knows when
        it arrived.
        """
        # Imported here rather than at module scope: the request service
        # imports this module by way of titles.
        from app.services.requests import RequestService

        items = list(
            await db.scalars(select(ListItem).where(ListItem.user_id == user_id))
        )
        if not items:
            return []

        await db.commit()  # Not held while the library is read.
        library = await self.library.snapshot()
        requested = await RequestService.open_by_title(db)
        await db.commit()  # Not held while they are looked up.
        titles = await self.library.saved_titles(items)

        here = [
            entry
            for item in items
            if (entry := library.entries.get(item.title_key))
            and chip_matches(entry.snapshot, BrowseAvailability.ON_SERVER)
        ]
        details = await self.library.with_all_episodes(here)
        arrived = {
            e.title.key: d.available_at for e, d in zip(here, details, strict=True)
        }

        saved: list[_Saved] = []
        for item in items:
            key = item.title_key
            snapshot = library.availability(key)
            if key in arrived:
                snapshot = replace(snapshot, available_at=arrived[key])
            saved.append((item, titles[key], with_request(snapshot, requested.get(key))))
        return saved


class RatingService:
    """Reads and writes the thumbs ratings."""

    async def set(
        self, db: AsyncSession, user_id: int, key: TitleKey, value: int
    ) -> Rating:
        """Rate a title, replacing any previous rating of it."""
        query = select(Rating).where(Rating.user_id == user_id, _is(Rating, key))
        row = await db.scalar(query)
        if row is None:
            new = Rating(
                user_id=user_id, namespace=key[0], external_id=key[1], value=value
            )
            row = await add_or_find(db, new, lambda: db.scalar(query))
        row.value = value
        row.updated_at = utcnow()
        await db.flush()
        return row

    async def clear(self, db: AsyncSession, user_id: int, key: TitleKey) -> None:
        """Remove a rating. Idempotent."""
        await db.execute(
            delete(Rating).where(Rating.user_id == user_id, _is(Rating, key))
        )
        await db.flush()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is(model: type[ListItem] | type[Rating], key: TitleKey) -> Any:
    """The filter for rows about one title."""
    return and_(model.namespace == key[0], model.external_id == key[1])


def _arrived_at(item: ListItem, row: AvailabilitySnapshot) -> datetime | None:
    """
    When a saved title turned up, or None if it was already here.

    The date is only meaningful relative to when it was saved. A title that
    became available before you added it didn't arrive - you saved something
    that was already there - and "Arrived 3 weeks ago" under it would be a
    strange thing to read.
    """
    if row.available_at is None or item.added_at is None:
        return None
    return row.available_at if row.available_at > item.added_at else None


def _entry(
    item: ListItem,
    title: Title,
    row: AvailabilitySnapshot,
    state: UserTitleState,
    indexer_state: IndexerState | None = None,
) -> MyListEntry:
    """One saved title as a card, with its two dates."""
    # Imported here rather than at module scope: TitleService imports the
    # availability service, which this module is already a peer of, and the
    # card mapping is the only thing needed from it.
    from app.services.titles import TitleService

    return MyListEntry(
        **TitleService.card_fields(title, row, state),
        added_at=item.added_at,
        arrived_at=_arrived_at(item, row),
        indexer_state=indexer_state,
    )


def chip_matches(
    availability: AvailabilitySnapshot | Availability, chip: BrowseAvailability
) -> bool:
    """
    Whether a title belongs under an availability chip.

    A show with some episodes here and another downloading is both on the
    server and coming soon.
    """
    if chip is BrowseAvailability.ALL:
        return True
    if (
        chip is BrowseAvailability.ON_SERVER
        and availability.status is AvailabilityStatus.DOWNLOADING
    ):
        return bool(availability.episodes_have)
    return availability.status in CHIP_STATUSES[chip]


def _count(rows: list[_Saved], chip: BrowseAvailability) -> int:
    return sum(1 for _, _, row in rows if chip_matches(row, chip))


def _sorted(entries: list[MyListEntry], sort: BrowseSort) -> list[MyListEntry]:
    """
    Apply My list's sort order.

    "Recently added" sorts by whichever is later, the day you saved it or the
    day it arrived, so something that turned up this morning leads the list
    even if you asked for it a year ago. That is the reason to open this page.
    """
    if sort is BrowseSort.AZ:
        return sorted(entries, key=lambda e: (e.title or "").casefold())
    if sort is BrowseSort.RATING:
        return sorted(
            entries,
            key=lambda e: (e.rating is not None, e.rating or 0),
            reverse=True,
        )
    if sort is BrowseSort.YEAR:
        return sorted(
            entries, key=lambda e: (e.year is not None, e.year or 0), reverse=True
        )
    return sorted(entries, key=lambda e: e.arrived_at or e.added_at, reverse=True)
