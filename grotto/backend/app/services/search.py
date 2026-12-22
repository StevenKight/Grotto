"""
search.py

The search page's results, its start screen, and recent searches.

Titles have no search source at the moment, so every query comes back with the
right shape and nothing in it. Recent searches and the genre tiles still work.
"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    RECENT_SEARCH_LIMIT,
    RecentSearch,
    Title,
    TitleAvailability,
    utcnow,
)
from app.schemas.browse import BrowseAvailability, TitleRow
from app.schemas.search import (
    RecentSearchEntry,
    SearchCounts,
    SearchGenre,
    SearchResults,
    SearchSuggestions,
)
from app.schemas.titles import TitleCard, TitleKind

# The same four availability buckets Browse all and My list use. Imported
# rather than restated: a search group that disagreed with a browse chip about
# what "on the way" means would be a bug nobody would think to look for.
from app.services.browse import CHIP_STATUSES

# How many genre tiles the start screen shows.
GENRE_TILE_LIMIT = 8

# Match tiers, best first. Named because the thresholds below are the
# interesting part, and `tier <= 2` says nothing on its own.
TIER_EXACT = 0
TIER_STARTS = 1
TIER_WORD = 2
TIER_CONTAINS = 3

# "contains" only counts from three characters up: "a" is inside almost every
# title, and matching on it would rank the catalogue rather than search it.
MIN_CONTAINS_LENGTH = 3

# The three sections results are grouped into, and what each one says.
# Grouping by availability rather than by type is the whole design: the
# question is "can I watch this", and the answer sorts the page.
GROUPS: tuple[tuple[str, str, str | None, BrowseAvailability], ...] = (
    ("search-on", "On your server", None, BrowseAvailability.ON_SERVER),
    (
        "search-way",
        "On the way",
        "Requested or downloading",
        BrowseAvailability.COMING_SOON,
    ),
    (
        "search-not",
        "Not on your server yet",
        "Request in one click",
        BrowseAvailability.NOT_ON_SERVER,
    ),
)


def relevance_tier(text: str, term: str) -> int | None:
    """
    How well a name matches what was typed, or None if it doesn't.

    The same four tiers the Sonarr/Radarr search has always ranked by
    (``MediaClient._relevance_key``), with one addition: a word in the middle
    of a title starting with the term beats the term merely appearing inside
    it, because "bad" should find Breaking Bad before Badlands.

    Returns:
        TIER_EXACT, TIER_STARTS, TIER_WORD, or TIER_CONTAINS - lower is a
        better match - or None when there is no match at all.
    """
    haystack = text.casefold()
    needle = term.casefold().strip()
    if not needle or not haystack:
        return None
    if haystack == needle:
        return TIER_EXACT
    if haystack.startswith(needle):
        return TIER_STARTS
    if any(word.startswith(needle) for word in haystack.split()):
        return TIER_WORD
    if len(needle) >= MIN_CONTAINS_LENGTH and needle in haystack:
        return TIER_CONTAINS
    return None


class SearchService:
    """Answers the search page: the results and the start screen."""

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------

    async def search(self, query: str) -> SearchResults:
        """An empty result: there is nothing to search yet."""
        # shortcut: search is empty, no people (were TMDB), use Radarr/Sonarr lookup when search is re-enabled
        return SearchResults(
            query=query.strip(),
            top_result=None,
            genres=[],
            groups=_groups([]),
            counts=SearchCounts(all=0, movie=0, show=0, anime=0),
        )

    # ------------------------------------------------------------------
    # Start screen
    # ------------------------------------------------------------------

    async def suggestions(
        self, db: AsyncSession, user_id: int | None = None
    ) -> SearchSuggestions:
        """The start screen: recent searches and genre tiles."""
        recent = await RecentSearchService.recent(db, user_id) if user_id else []
        # shortcut: no popular list (was TMDB trending), add when Prowlarr popularity is wired up
        return SearchSuggestions(
            recent=[
                RecentSearchEntry(id=row.id, query=row.query, searched_at=row.searched_at)
                for row in recent
            ],
            genres=await self._genre_tiles(db),
        )

    async def _genre_tiles(self, db: AsyncSession) -> list[SearchGenre]:
        """
        The genre tiles, strongest on this server first.

        Ranked by how many titles of that genre the server actually has, so
        the tiles are a way into *your* library.
        """
        rows = await db.execute(
            select(Title.kind, Title.genres)
            .join(TitleAvailability, TitleAvailability.title_id == Title.id)
            .where(TitleAvailability.status.in_(_chip_values(BrowseAvailability.ON_SERVER)))
        )

        counts: dict[tuple[str, str], int] = {}
        for kind, genres in rows:
            for genre in genres or []:
                counts[(kind, genre)] = counts.get((kind, genre), 0) + 1

        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][1], kv[0][0]))
        return [
            SearchGenre(kind=TitleKind(kind), genre=genre)
            for (kind, genre), _ in ranked[:GENRE_TILE_LIMIT]
        ]


class RecentSearchService:
    """Reads and writes the handful of queries the start screen remembers."""

    @staticmethod
    async def recent(db: AsyncSession, user_id: int) -> list[RecentSearch]:
        """One user's remembered searches, newest first."""
        result = await db.scalars(
            select(RecentSearch)
            .where(RecentSearch.user_id == user_id)
            .order_by(RecentSearch.searched_at.desc(), RecentSearch.id.desc())
            .limit(RECENT_SEARCH_LIMIT)
        )
        return list(result)

    @staticmethod
    async def save(db: AsyncSession, user_id: int, query: str) -> RecentSearch:
        """
        Remember a finished search, moving it to the top if it's already
        there and dropping whatever falls off the end.

        Matching is case-insensitive, because "the matrix" and "The Matrix"
        are the same search and a history that lists both is a history of
        typing rather than of searching.
        """
        term = query.strip()
        await db.execute(
            delete(RecentSearch).where(
                RecentSearch.user_id == user_id,
                func.lower(RecentSearch.query) == term.lower(),
            )
        )

        row = RecentSearch(user_id=user_id, query=term, searched_at=utcnow())
        db.add(row)
        await db.flush()

        keep = list(
            await db.scalars(
                select(RecentSearch.id)
                .where(RecentSearch.user_id == user_id)
                .order_by(RecentSearch.searched_at.desc(), RecentSearch.id.desc())
                .limit(RECENT_SEARCH_LIMIT)
            )
        )
        await db.execute(
            delete(RecentSearch).where(
                RecentSearch.user_id == user_id, RecentSearch.id.notin_(keep)
            )
        )
        await db.flush()
        return row

    @staticmethod
    async def forget(db: AsyncSession, user_id: int, search_id: int) -> None:
        """Remove one remembered search. Idempotent."""
        await db.execute(
            delete(RecentSearch).where(
                RecentSearch.user_id == user_id, RecentSearch.id == search_id
            )
        )
        await db.flush()

    @staticmethod
    async def clear(db: AsyncSession, user_id: int) -> None:
        """Remove all of them. Idempotent."""
        await db.execute(delete(RecentSearch).where(RecentSearch.user_id == user_id))
        await db.flush()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _chip_values(chip: BrowseAvailability) -> list[str]:
    """The stored status strings under one availability chip."""
    return [status.value for status in CHIP_STATUSES[chip]]


def _in_chip(card: TitleCard, chip: BrowseAvailability) -> bool:
    """Whether a card belongs under one availability chip."""
    return card.availability.status in CHIP_STATUSES[chip]


def _groups(cards: list[TitleCard]) -> list[TitleRow]:
    """
    The three sections, in order, each carrying the cards that belong in it.

    Empty sections are returned rather than dropped, for the same reason the
    browse rows are: the client hides a section with nothing in it, and a
    stable shape is easier to reason about than a conditional one.
    """
    return [
        TitleRow(
            id=row_id,
            title=title,
            subtitle=subtitle,
            availability=chip,
            items=[card for card in cards if _in_chip(card, chip)],
        )
        for row_id, title, subtitle, chip in GROUPS
    ]


