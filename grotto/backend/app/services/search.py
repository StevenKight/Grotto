"""
search.py

The search page's results and its start screen.

Titles come from two places: the server's own libraries, and whatever Prowlarr
finds on the indexers. An indexer only gives release names, so Radarr and
Sonarr say which film or show each one is; a name neither recognises is left
out. Recent searches are kept by the browser, not here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from math import floor, log10

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.browse import BrowseAvailability, TitleRow
from app.schemas.search import (
    SearchCounts,
    SearchGenre,
    SearchResults,
    SearchSuggestions,
    SearchTopResult,
)
from app.schemas.titles import TitleCard, TitleKind

# The same four availability buckets Browse all and My list use. Imported
# rather than restated: a search group that disagreed with a browse chip about
# what "on the way" means would be a bug nobody would think to look for.
from app.services.browse import CHIP_STATUSES
from app.services.library import (
    BACKEND_ERRORS,
    LibrarySnapshot,
    LibraryUnavailableError,
    ServerLibrary,
    Title,
    TitleKey,
    search_cache,
    with_request,
)
from app.services.prowlarr import PROWLARR_ERRORS, ReleaseName, ReleaseNames
from app.services.requests import RequestService
from app.services.titles import TitleService
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# Indexer titles per page, and so the most lookups one page can cost.
PAGE_SIZE = 24
# How many of those lookups run at once. Sonarr can take seconds over each.
LOOKUPS_AT_ONCE = 10
# How long one search's releases are reused.
SEARCH_TTL_SECONDS = 900
# One letter matches everything an indexer has.
MIN_INDEXER_TERM_LENGTH = 2
# What the server has ranks with well-seeded titles, however obscure it is.
OWNED_POPULARITY = 1000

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
        "Found on your indexers · request in one click",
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


def magnitude(value: float) -> int:
    """An order-of-magnitude band, for comparing popularity coarsely."""
    return floor(log10(max(value, 0) + 1))


def relevance(names: Iterable[str], term: str, popularity: int) -> tuple[int, int, int]:
    """
    Sorts titles by how likely they are to be what was meant, best first.

    Popularity is read before how well the name matches, because the indexers
    have plenty of obscure films named exactly "Matrix". It is read coarsely,
    so it can't reorder titles of similar standing, and only among names that
    match on a word.
    """
    tiers = [t for name in names if (t := relevance_tier(name, term)) is not None]
    tier = min(tiers, default=TIER_CONTAINS + 1)
    return max(tier, TIER_WORD), -magnitude(popularity), tier


class SearchService:
    """Answers the search page: the results and the start screen."""

    def __init__(self, library: ServerLibrary | None = None) -> None:
        self.library = library or ServerLibrary()

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------

    async def search(
        self,
        db: AsyncSession,
        query: str,
        *,
        kind: TitleKind | None = None,
        on_server: bool = False,
        indexers: bool = True,
        pages: int = 1,
        user_id: int | None = None,
    ) -> SearchResults:
        """
        Search the server's own titles, and the indexers through Prowlarr.

        Args:
            kind: Narrow the titles to one category page. The counts are taken
                before this, so the type chips still say what they would show.
            on_server: Only what the server has, which asks no indexer.
            indexers: False leaves the indexers out, for a first quick answer.
            pages: How many pages to return, from the first. All of them come
                back each time, so grouping and counts cover the whole list.
            user_id: Whose list and ratings the cards report.

        Raises:
            LibraryUnavailableError: The indexers found titles, but Sonarr and
                Radarr couldn't say what any of them are.
        """
        term = query.strip()
        library = await self.library.snapshot()
        requested = await RequestService.open_by_title(db)
        state = await TitleService.user_state(db, user_id)

        titles = self._on_server(library, term)
        popularity = dict.fromkeys(titles, OWNED_POPULARITY)
        has_more = False
        indexers_searched = True

        if indexers and not on_server and len(term) >= MIN_INDEXER_TERM_LENGTH:
            releases = _releases(term)
            count = pages * PAGE_SIZE
            try:
                names = await releases.first(count)
            except PROWLARR_ERRORS as e:
                logger.warning(f"Prowlarr couldn't be searched: {e}")
                indexers_searched = False
            else:
                has_more = releases.has_more_than(count)
                for title, peers in await self._named(names):
                    titles.setdefault(title.key, title)
                    popularity[title.key] = max(popularity.get(title.key, 0), peers)

        ranked = sorted(
            titles.values(),
            key=lambda t: relevance((t.title, *t.aliases), term, popularity[t.key]),
        )
        cards = {
            key: TitleCard(
                **TitleService.card_fields(
                    title,
                    with_request(library.availability(key), requested.get(key)),
                    state,
                )
            )
            for key, title in titles.items()
        }
        if on_server:
            cards = {
                key: card
                for key, card in cards.items()
                if _in_chip(card, BrowseAvailability.ON_SERVER)
            }

        kinds = [card.kind for card in cards.values()]
        counts = SearchCounts(
            all=len(kinds),
            movie=kinds.count(TitleKind.MOVIE),
            show=kinds.count(TitleKind.SHOW),
            anime=kinds.count(TitleKind.ANIME),
        )
        if kind is not None:
            cards = {key: card for key, card in cards.items() if card.kind is kind}

        top = next((t for t in ranked if t.key in cards), None)
        if top is not None and not _leads(top, term):
            top = None

        return SearchResults(
            query=term,
            top_result=SearchTopResult(
                **cards.pop(top.key).model_dump(), overview=top.overview
            )
            if top
            else None,
            genres=[
                genre
                for genre in _genres(library)
                if (tier := relevance_tier(genre.genre, term)) is not None
                and tier <= TIER_STARTS
                and len(term) >= MIN_CONTAINS_LENGTH
            ],
            groups=_groups(list(cards.values())),
            counts=counts,
            has_more=has_more,
            indexers_searched=indexers_searched,
        )

    @staticmethod
    def _on_server(library: LibrarySnapshot, term: str) -> dict[TitleKey, Title]:
        """What Sonarr and Radarr have, or are getting, by that name."""
        matches = [
            entry.title
            for entry in library.entries.values()
            if entry.snapshot.status not in CHIP_STATUSES[BrowseAvailability.NOT_ON_SERVER]
            and any(
                relevance_tier(name, term) is not None
                for name in (entry.title.title, *entry.title.aliases)
            )
        ]
        matches.sort(key=lambda t: (relevance((t.title, *t.aliases), term, 0), t.title))
        return {title.key: title for title in matches}

    async def _named(self, names: list[ReleaseName]) -> list[tuple[Title, int]]:
        """The title each release name is, with its popularity. Unmatched ones are dropped."""
        slots = asyncio.Semaphore(LOOKUPS_AT_ONCE)

        async def look_up(release: ReleaseName) -> Title | None:
            async with slots:
                return await self.library.title_for_release(release)

        found = await asyncio.gather(*map(look_up, names), return_exceptions=True)
        failed = [f for f in found if isinstance(f, BaseException)]
        for error in failed:
            if not isinstance(error, BACKEND_ERRORS):
                raise error
        if failed:
            logger.warning(f"{len(failed)} releases couldn't be looked up: {failed[0]}")
        titles = [
            (title, release.popularity)
            for title, release in zip(found, names, strict=True)
            if isinstance(title, Title)
        ]
        if failed and not titles:
            raise LibraryUnavailableError(
                "Sonarr and Radarr couldn't look these up. Try again shortly."
            )
        return titles

    # ------------------------------------------------------------------
    # Start screen
    # ------------------------------------------------------------------

    async def suggestions(self) -> SearchSuggestions:
        """The start screen's genre tiles."""
        # shortcut: no popular list (was TMDB trending), add when Prowlarr popularity is wired up
        return SearchSuggestions(
            genres=_genres(await self.library.snapshot())[:GENRE_TILE_LIMIT]
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _releases(term: str) -> ReleaseNames:
    """The search for this term, shared by everybody who runs it soon after."""
    key = term.casefold()
    releases = search_cache.get(key)
    if releases is None:
        releases = ReleaseNames(
            term, rank=lambda r: relevance((r.name,), term, r.popularity)
        )
        search_cache.set(key, releases, SEARCH_TTL_SECONDS)
    return releases


def _leads(title: Title, term: str) -> bool:
    """Whether a title's name is close enough to lead the page."""
    return relevance((title.title, *title.aliases), term, 0)[0] == TIER_WORD


def _genres(library: LibrarySnapshot) -> list[SearchGenre]:
    """Every genre on this server, the ones with the most titles first."""
    counts: dict[tuple[str, str], int] = {}
    for entry in library.entries.values():
        if not entry.snapshot.is_on_server:
            continue
        for genre in entry.title.genres:
            pair = (entry.title.kind, genre)
            counts[pair] = counts.get(pair, 0) + 1

    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][1], kv[0][0]))
    return [SearchGenre(kind=TitleKind(kind), genre=genre) for (kind, genre), _ in ranked]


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


