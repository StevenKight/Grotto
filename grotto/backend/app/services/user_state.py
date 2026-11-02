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
computed here, from ``list_items.added_at`` against
``title_availability.available_at``.

Example:
    from app.services.user_state import ListService, load_user_state

    state = await load_user_state(db, user.id, [title.id])
    card = TitleCard(**TitleService.card_fields(title, availability, state))
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    ListItem,
    Rating,
    Title,
    TitleAvailability,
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
from app.schemas.titles import TitleKind, TitleProgress
from app.services.availability import AvailabilityStatus
from app.services.library import ServerLibrary

# How recently a title must have arrived to make the "Now on your server" rail.
ARRIVALS_WINDOW_DAYS = 14

# Which statuses sit under each My list chip. The same four buckets as Browse
# all, worded differently on screen but meaning the same thing.
CHIP_STATUSES: dict[BrowseAvailability, tuple[str, ...]] = {
    BrowseAvailability.ON_SERVER: (
        AvailabilityStatus.READY.value,
        AvailabilityStatus.PARTIAL.value,
    ),
    BrowseAvailability.COMING_SOON: (
        AvailabilityStatus.DOWNLOADING.value,
        AvailabilityStatus.REQUESTED.value,
        AvailabilityStatus.SEARCHING.value,
    ),
    BrowseAvailability.NOT_ON_SERVER: (
        AvailabilityStatus.MISSING.value,
        AvailabilityStatus.UNAVAILABLE.value,
    ),
}


@dataclass
class UserTitleState:
    """
    One user's list, ratings, and watch progress, indexed by title id.

    Built once per request and handed to every card on the page, which is what
    keeps ``in_my_list`` from being a query per card.
    """

    list_title_ids: set[int] = field(default_factory=set)
    ratings: dict[int, int] = field(default_factory=dict)
    progress: dict[int, TitleProgress] = field(default_factory=dict)

    def card_fields(self, title_id: int) -> dict[str, Any]:
        """The three per-user fields of a TitleCard."""
        return {
            "in_my_list": title_id in self.list_title_ids,
            "my_rating": self.ratings.get(title_id),
            "progress": self.progress.get(title_id),
        }


# What an anonymous or unknown user looks like: nothing saved, nothing rated.
# Shared so callers without a user don't each allocate their own.
EMPTY_USER_STATE = UserTitleState()


async def load_user_state(
    db: AsyncSession, user_id: int, title_ids: list[int] | set[int] | None = None
) -> UserTitleState:
    """
    Load one user's list membership, ratings, and watch progress.

    Three queries, once per request, and then every card on the page is a dict
    lookup. Narrowing to the page's own titles would save almost nothing: what
    comes back is bounded by how much *this person* has saved, rated, and
    watched - a few hundred rows at the very most - rather than by the size of
    the catalogue. So the default is to load the lot and not think about it
    again.

    Args:
        title_ids: Narrow the load to these titles. Rarely worth it; pass an
            empty collection and you get the empty state and no queries.
    """
    # Imported here rather than at module scope: the progress service reads
    # this module's schemas, so the dependency only runs the other way at
    # call time.
    from app.services.progress import WatchProgressService

    ids = None if title_ids is None else set(title_ids)
    if ids is not None and not ids:
        return UserTitleState()

    listed_query = select(ListItem.title_id).where(ListItem.user_id == user_id)
    rated_query = select(Rating.title_id, Rating.value).where(Rating.user_id == user_id)
    if ids is not None:
        listed_query = listed_query.where(ListItem.title_id.in_(ids))
        rated_query = rated_query.where(Rating.title_id.in_(ids))

    listed = await db.scalars(listed_query)
    rated = await db.execute(rated_query)
    progress = await WatchProgressService().by_title(db, user_id)

    return UserTitleState(
        list_title_ids=set(listed),
        ratings={title_id: value for title_id, value in rated},
        progress=progress if ids is None else {k: v for k, v in progress.items() if k in ids},
    )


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
        row = await db.scalar(
            select(ListItem).where(
                ListItem.user_id == user_id, ListItem.title_id == title.id
            )
        )
        if row is None:
            row = ListItem(
                user_id=user_id, title_id=title.id, added_at=added_at or utcnow()
            )
            db.add(row)
        elif added_at is not None:
            row.added_at = added_at
        await db.flush()
        return row

    async def remove(self, db: AsyncSession, user_id: int, title: Title) -> None:
        """Take a title off the list. Idempotent."""
        await db.execute(
            delete(ListItem).where(
                ListItem.user_id == user_id, ListItem.title_id == title.id
            )
        )
        await db.flush()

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

        of_kind = [row for row in rows if kind is None or row[1].kind == kind.value]
        shown = [row for row in of_kind if _chip_matches(row[2].status, availability)]
        entries = [_entry(item, title, row, state) for item, title, row in shown]

        cutoff = utcnow() - timedelta(days=ARRIVALS_WINDOW_DAYS)
        arrivals = [
            _entry(item, title, row, state)
            for item, title, row in rows
            if row.status in CHIP_STATUSES[BrowseAvailability.ON_SERVER]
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
            # Only `missing` is requestable. `unavailable` means there is
            # nothing to send it to, so offering to request it would be a
            # button that can't work.
            requestable=[
                RequestableTitle(
                    tmdb_id=title.tmdb_id,
                    kind=TitleKind(title.kind),
                    title=title.title,
                    poster_path=title.poster_path,
                )
                for _, title, row in rows
                if row.status == AvailabilityStatus.MISSING.value
            ],
        )

    async def _entries(
        self, db: AsyncSession, user_id: int
    ) -> list[tuple[ListItem, Title, TitleAvailability]]:
        """
        Every saved title, joined to its metadata and availability, with any
        stale or missing snapshot refreshed from one library read.

        The refresh is the point of the page. My list is where somebody goes
        to ask "has it turned up yet?", so serving a snapshot from whenever
        the title was last opened would answer the one question the page
        exists for with old news. One Sonarr/Radarr read covers the whole
        list, however long it is (see app/services/library.py).

        A left join, because a title saved straight off a card has no snapshot
        at all yet - which is the common case, not an edge one.
        """
        # Imported here rather than at module scope: TitleService imports this
        # module, so the dependency only runs the other way at call time.
        from app.services.titles import TitleService

        result = await db.execute(
            select(ListItem, Title, TitleAvailability)
            .join(Title, Title.id == ListItem.title_id)
            .outerjoin(TitleAvailability, TitleAvailability.title_id == Title.id)
            .where(ListItem.user_id == user_id)
        )
        rows = [tuple(row) for row in result.all()]
        if not rows:
            return []

        titles = TitleService()
        stale = [
            (item, title, row)
            for item, title, row in rows
            if row is None or not row.is_fresh(titles.availability_ttl)
        ]
        if not stale:
            return rows

        library = await self.library.snapshot()
        refreshed: dict[int, TitleAvailability] = {}
        for _, title, row in stale:
            snapshot = library.snapshot_for(
                title.tmdb_namespace, title.tmdb_id, title.title, title.year
            )
            refreshed[title.id] = await titles.store_snapshot(db, title, snapshot, row)

        await db.commit()
        return [
            (item, title, refreshed.get(title.id) or row) for item, title, row in rows
        ]


class RatingService:
    """Reads and writes the thumbs ratings."""

    async def set(
        self, db: AsyncSession, user_id: int, title: Title, value: int
    ) -> Rating:
        """Rate a title, replacing any previous rating of it."""
        row = await db.scalar(
            select(Rating).where(Rating.user_id == user_id, Rating.title_id == title.id)
        )
        if row is None:
            row = Rating(user_id=user_id, title_id=title.id, value=value)
            db.add(row)
        else:
            row.value = value
            row.updated_at = utcnow()
        await db.flush()
        return row

    async def clear(self, db: AsyncSession, user_id: int, title: Title) -> None:
        """Remove a rating. Idempotent."""
        await db.execute(
            delete(Rating).where(Rating.user_id == user_id, Rating.title_id == title.id)
        )
        await db.flush()

    @staticmethod
    async def top_loved(db: AsyncSession, user_id: int) -> Title | None:
        """
        The title Home's "Because you loved X" row is built from.

        Strongest rating first, most recent breaking the tie: the row follows
        what you liked most, and among equals what you said most recently.
        Only positive ratings qualify - a row seeded by something you hated
        would recommend more of it.
        """
        return await db.scalar(
            select(Title)
            .join(Rating, Rating.title_id == Title.id)
            .where(Rating.user_id == user_id, Rating.value > 0)
            .order_by(Rating.value.desc(), Rating.updated_at.desc())
            .limit(1)
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _arrived_at(item: ListItem, row: TitleAvailability) -> datetime | None:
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
    item: ListItem, title: Title, row: TitleAvailability, state: UserTitleState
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
    )


def _chip_matches(status: str, chip: BrowseAvailability) -> bool:
    """Whether a status belongs under a My list chip."""
    if chip is BrowseAvailability.ALL:
        return True
    return status in CHIP_STATUSES[chip]


def _count(
    rows: list[tuple[ListItem, Title, TitleAvailability]], chip: BrowseAvailability
) -> int:
    return sum(1 for _, _, row in rows if _chip_matches(row.status, chip))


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
