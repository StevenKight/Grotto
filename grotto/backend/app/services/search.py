"""
search.py

The search page's results and its start screen.

Titles are found by name: in the server's own libraries, among those seen
before and popular now, and by asking Radarr and Sonarr. The indexers aren't
asked here. Recent searches are kept by the browser, not here.
"""

from __future__ import annotations

import asyncio
import re
import time
from math import floor, log10

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import NAMESPACE_MOVIE, NAMESPACE_TV
from app.schemas.browse import BrowseAvailability, TitleRow
from app.schemas.search import (
    SearchCounts,
    SearchGenre,
    SearchResults,
    SearchSuggestions,
    SearchTopResult,
)
from app.schemas.titles import TitleCard, TitleKind
from app.services import known_titles

# The same four availability buckets Browse all and My list use. Imported
# rather than restated: a search group that disagreed with a browse chip about
# what "on the way" means would be a bug nobody would think to look for.
from app.services.browse import ROW_LIMIT
from app.services.indexer_check import checks
from app.services.library import (
    BACKEND_ERRORS,
    LibrarySnapshot,
    ServerLibrary,
    Title,
    TitleKey,
    _reading,
    search_cache,
    title_from_movie,
    title_from_series,
    with_request,
)
from app.services.popular import popular_so_far
from app.services.prowlarr import normal_name
from app.services.radarr import RadarrClient
from app.services.requests import RequestService
from app.services.sonarr import SonarrClient
from app.services.titles import TitleService, not_to_be_had
from app.services.user_state import CHIP_STATUSES, chip_matches
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long Radarr's and Sonarr's answers to a term are reused, and how soon one
# that failed is asked again.
SEARCH_TTL_SECONDS = 900
FAILED_LOOKUP_TTL_SECONDS = 60
# How long a search waits for them, and they for their own answer. Shorter than
# the 30s everything else gives them, above all adding a title.
LOOKUP_WAIT_SECONDS = 5
LOOKUP_TIMEOUT_SECONDS = 10
# One letter matches everything.
MIN_LOOKUP_TERM_LENGTH = 2
# What the server has ranks with well-seeded titles, however obscure it is.
OWNED_PEERS = 1000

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

    A word in the middle of a title starting with the term beats the term
    merely appearing inside it.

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


# Which part of a show is wanted. An episode only counts at the end.
_SEASON_WORDS = re.compile(
    r"\b(?:s\d{1,2}(?:e\d{1,3})?|season\s*\d{1,2}|episode\s*\d{1,3}$)\b", re.I
)


def readings(term: str) -> list[str]:
    """
    A term as typed, and also without season and episode words, which are part
    of few names, if other words are left.
    """
    short = " ".join(_SEASON_WORDS.sub(" ", term).split())
    return [term, short] if words(short) not in ([], words(term)) else [term]


def words(text: str) -> list[str]:
    """A name's words, without case, accents or punctuation."""
    text = re.sub(r"['’]", "", text.replace("&", " and "))
    return [word for part in re.split(r"[\W_]+", text) if (word := normal_name(part))]


def matches(title: Title, typed: list[str]) -> bool:
    """
    Whether every typed word starts a word of one of the title's names.

    A typed word may run on into the next, so "spiderman" finds "Spider-Man".
    """
    for name in (title.title, *title.aliases):
        parts = words(name) + ([str(title.year)] if title.year else [])
        starts = ["".join(parts[i:]) for i in range(len(parts))]
        if typed and all(any(s.startswith(word) for s in starts) for word in typed):
            return True
    return False


def name_tier(title: Title, typed: list[str]) -> int:
    """The best tier any of the title's names has."""
    phrase = " ".join(typed)
    tiers = [
        tier
        for name in (title.title, *title.aliases)
        if (tier := relevance_tier(" ".join(words(name)), phrase)) is not None
    ]
    return min(tiers, default=TIER_CONTAINS + 1)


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
        films_first: bool = False,
        user_id: int | None = None,
    ) -> SearchResults:
        """
        Find titles by name.

        Args:
            kind: Narrow the titles to one category page. The counts are taken
                before this, so the type chips still say what they would show.
            on_server: Only what the server has, which asks nothing else.
            indexers: False answers at once from what is already known, without
                asking Radarr and Sonarr.
            films_first: Answer as soon as the films are in, without waiting
                for the shows.
            user_id: Whose list and ratings the cards report.
        """
        term = query.strip()
        terms = readings(term)
        queries = [words(t) for t in terms]
        typed = queries[0]
        library = await self.library.snapshot()
        requested = await RequestService.open_by_title(db)
        state = await TitleService.user_state(db, user_id)
        await db.commit()  # Not held while anything else is read.

        sources = [self._on_server(library, queries)]
        peers: dict[TitleKey, int] = {}
        incomplete = False
        if not on_server and len(term) >= MIN_LOOKUP_TERM_LENGTH and typed:
            if indexers:
                for found, partial in await asyncio.gather(
                    *(
                        _ask_apps(t, films_first)
                        for t in terms
                        if len(t) >= MIN_LOOKUP_TERM_LENGTH
                    )
                ):
                    sources += found
                    incomplete = incomplete or partial
            sources.append(popular_so_far())
            known = [pair for q in queries for pair in await known_titles.find(q)]
            sources.append([title for title, _ in known])
            peers = {title.key: count for title, count in known}

        titles: dict[TitleKey, Title] = {}
        # Each source has its own order, and a title's best place in any counts.
        order: dict[TitleKey, int] = {}
        for source in sources:
            found = (t for t in source if any(matches(t, q) for q in queries))
            for place, title in enumerate(found):
                titles.setdefault(title.key, title)
                order[title.key] = min(order.get(title.key, place), place)
        for title in sources[0]:
            peers[title.key] = max(peers.get(title.key, 0), OWNED_PEERS)

        def relevance(t: Title) -> tuple[bool, int, int, int]:
            """
            Popularity is read before how well the name matches, because there
            are obscure films named exactly "Matrix". It is read coarsely, so it
            can't reorder titles of similar standing, and only among names that
            match on a word.
            """
            full = matches(t, typed)
            tier = name_tier(t, typed if full else queries[-1])
            band = magnitude(peers.get(t.key, 0))
            return not full, max(tier, TIER_WORD), -band, tier

        ranked = sorted(titles.values(), key=lambda t: (relevance(t), order[t.key]))
        states = await checks.states([t.key for t in ranked])
        cards = {
            t.key: TitleCard(
                **TitleService.card_fields(
                    t,
                    with_request(library.availability(t.key), requested.get(t.key)),
                    state,
                ),
                indexer_state=states[t.key],
            )
            for t in ranked
        }
        if on_server:
            cards = {
                key: card
                for key, card in cards.items()
                if chip_matches(card.availability, BrowseAvailability.ON_SERVER)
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
        if top is not None and relevance(top)[1] > TIER_WORD:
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
            incomplete=incomplete,
        )

    @staticmethod
    def _on_server(library: LibrarySnapshot, queries: list[list[str]]) -> list[Title]:
        """What Sonarr and Radarr have, or are getting, by that name."""
        found = [
            entry.title
            for entry in library.entries.values()
            if entry.snapshot.status not in CHIP_STATUSES[BrowseAvailability.NOT_ON_SERVER]
            and any(matches(entry.title, q) for q in queries)
        ]
        return sorted(found, key=lambda t: (name_tier(t, queries[-1]), t.title))

    # ------------------------------------------------------------------
    # Start screen
    # ------------------------------------------------------------------

    async def suggestions(self, db: AsyncSession, user_id: int) -> SearchSuggestions:
        """The start screen's popular titles and genre tiles."""
        library = await self.library.snapshot()
        requested = await RequestService.open_by_title(db)
        state = await TitleService(self.library).user_state(db, user_id)
        return SearchSuggestions(
            genres=_genres(library)[:GENRE_TILE_LIMIT],
            popular=TitleRow(
                id="popular",
                title="Popular right now",
                items=[
                    TitleCard(
                        **TitleService.card_fields(
                            title,
                            with_request(
                                library.availability(title.key), requested.get(title.key)
                            ),
                            state,
                        )
                    )
                    for title in popular_so_far()[:ROW_LIMIT]
                ],
            ),
        )


# ---------------------------------------------------------------------------
# Asking Radarr and Sonarr
# ---------------------------------------------------------------------------


async def _ask_apps(term: str, films_first: bool) -> tuple[list[list[Title]], bool]:
    """
    What Radarr and Sonarr find for a term, and whether any of it is missing.

    Waits until a few seconds after they were asked. Whatever answers later
    finishes by itself and is there for the next search.
    """
    lookups = [_lookup(namespace, term) for namespace in (NAMESPACE_MOVIE, NAMESPACE_TV)]
    waiting = [task for task, _ in lookups[: 1 if films_first else 2] if not task.done()]
    if waiting:
        left = max(asked for _, asked in lookups) + LOOKUP_WAIT_SECONDS - time.monotonic()
        await asyncio.wait(waiting, timeout=max(left, 0))
    answers = [task.result() if task.done() else None for task, _ in lookups]
    return [a or [] for a in answers], None in answers


def _lookup(namespace: str, term: str) -> tuple[asyncio.Task, float]:
    """One app's search for a term, shared by everybody who wants it soon after."""
    key = ("lookup", namespace, term.casefold())
    found = search_cache.get(key)
    if found is None:
        task = asyncio.create_task(_search_app(key, namespace, term))
        found = task, time.monotonic()
        search_cache.set(key, found, SEARCH_TTL_SECONDS)
    return found


async def _search_app(key: tuple, namespace: str, term: str) -> list[Title] | None:
    """The titles found, saved for later searches. None if the app failed."""

    def ask() -> list[Title]:
        if namespace == NAMESPACE_MOVIE:
            client = RadarrClient(timeout=LOOKUP_TIMEOUT_SECONDS)
            return [title_from_movie(m) for m in client.search_movies(term)]
        client = SonarrClient(timeout=LOOKUP_TIMEOUT_SECONDS)
        return [title_from_series(s) for s in client.search_series(term)]

    try:
        async with _reading:
            titles = [t for t in await asyncio.to_thread(ask) if t.external_id]
    except BACKEND_ERRORS as e:
        logger.warning(f"'{term}' couldn't be looked up in {namespace}: {e}")
        search_cache.set(key, (asyncio.current_task(), 0.0), FAILED_LOOKUP_TTL_SECONDS)
        return None
    await known_titles.save(titles)
    return titles


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _genres(library: LibrarySnapshot) -> list[SearchGenre]:
    """Every genre on this server, the ones with the most titles first."""
    counts: dict[tuple[str, str], int] = {}
    for entry in library.entries.values():
        if not chip_matches(entry.snapshot, BrowseAvailability.ON_SERVER):
            continue
        for genre in entry.title.genres:
            pair = (entry.title.kind, genre)
            counts[pair] = counts.get(pair, 0) + 1

    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][1], kv[0][0]))
    return [SearchGenre(kind=TitleKind(kind), genre=genre) for (kind, genre), _ in ranked]


def _group_of(card: TitleCard) -> BrowseAvailability:
    """The first section a card fits, so that no card is shown twice."""
    return next(c for *_, c in GROUPS if chip_matches(card.availability, c))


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
            items=sorted((c for c in cards if _group_of(c) is chip), key=not_to_be_had),
        )
        for row_id, title, subtitle, chip in GROUPS
    ]
