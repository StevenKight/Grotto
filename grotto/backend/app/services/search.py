"""
search.py

One query over everything TMDB knows, answered in terms of this server.

Search is the one surface where the whole point of Grotto is visible at once:
the same list holds what you can watch now, what is on its way, and what you
would have to ask for. So nothing here filters TMDB down to the library - it
ranks everything TMDB returns and then says, per title, where it stands.

Three things are worth knowing about how it works:

- **Ranking is about the name, not the catalogue.** A title's tier is how its
  name matches what was typed - exact, starts-with, word starts-with, contains
  (see ``relevance_tier``) - and *then* titles the server has break ties. TMDB
  sorts by popularity, which answers a different question: somebody typing
  "matrix" wants The Matrix, not whichever Matrix film trended this week.
- **A genre query becomes a link, not a grid.** "horror" matches no title
  called that, so rather than inventing a ranking over a genre's thousands of
  titles, the results offer "Browse all horror movies" - which is the page
  that already does that properly.
- **One person match stands in for the query.** A search that finds no titles
  and exactly one person is a search for that person's work, so the results
  become their credits and the client says whose they are.

Example:
    from app.services.search import SearchService

    service = SearchService()
    results = await service.search(db, "matrix", user_id=user.id)
    print(results.top_result.title, len(results.people))
"""

from __future__ import annotations

from itertools import zip_longest
from math import floor, log10
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    NAMESPACE_MOVIE,
    NAMESPACE_TV,
    RECENT_SEARCH_LIMIT,
    RecentSearch,
    Title,
    TitleAvailability,
    utcnow,
)
from app.schemas.browse import BrowseAvailability, TitleRow
from app.schemas.search import (
    PersonDetail,
    RecentSearchEntry,
    SearchCounts,
    SearchGenre,
    SearchPerson,
    SearchResults,
    SearchSuggestions,
    SearchTopResult,
)
from app.schemas.titles import TitleCard, TitleKind

# The same four availability buckets Browse all and My list use. Imported
# rather than restated: a search group that disagreed with a browse chip about
# what "on the way" means would be a bug nobody would think to look for.
from app.services.browse import CHIP_STATUSES
from app.services.library import LibrarySnapshot, ServerLibrary
from app.services.titles import TitleService
from app.services.tmdb import (
    TmdbClient,
    TmdbError,
    TmdbNotFoundError,
    list_entry_namespace,
    person_role,
    title_of,
    year_of,
)

# How many pages of TMDB search to read. Two is forty candidates, which is
# more than the three groups can show for any query specific enough to type -
# and the page cost is paid once per query, not once per keystroke, because
# the search cache outlives the debounce.
SEARCH_PAGES = 2
# Titles one search returns, across all three groups.
TITLE_LIMIT = 60
# People one search returns. The row shows six of them; the People chip is
# what the rest are for.
PEOPLE_LIMIT = 18
# Titles the person view lists. A long career is longer than a useful page.
PERSON_TITLE_LIMIT = 40
# How many popular searches the start screen ranks.
POPULAR_LIMIT = 10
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

# How prominent a title is, before the name is considered at all: the order of
# magnitude of its TMDB vote count.
#
# Name matching alone cannot search TMDB, because TMDB's catalogue goes all the
# way down. Six different films are called exactly "Matrix" - 3 votes, 4 votes,
# 51 votes - and every one of them is a better *name* match than The Matrix,
# which is a word match. So prominence is read first, coarsely enough that it
# can't reorder titles of comparable standing: within one order of magnitude of
# votes, the four tiers decide, which is the ranking the slice specifies.
#
# A title this server has counts as prominent whatever TMDB thinks of it, down
# to OWNED_PROMINENCE. Somebody searching their own library for a film nobody
# else has heard of should not have to scroll past strangers to reach it.
OWNED_PROMINENCE = 3

# How close a title's name has to match to lead the page as the top result.
# A substring match somewhere in the middle of a name isn't "what you meant".
TOP_RESULT_MAX_TIER = TIER_WORD
# A person is only a match on their name, not on a fragment of it.
PEOPLE_MAX_TIER = TIER_WORD
# A genre link has to be what you typed, or the start of it.
GENRE_MAX_TIER = TIER_STARTS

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
        "From TMDB · request in one click",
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
    """An order-of-magnitude band, for comparing prominence coarsely."""
    return floor(log10(max(value, 0) + 1))


def prominence(entry: dict[str, Any], *, on_server: bool = False) -> int:
    """
    How well known a title is, as an order of magnitude of TMDB votes.

    Coarse on purpose: 29,000 votes and 12,000 votes are the same answer, so
    the four match tiers still decide between titles anybody has heard of. It
    is 3 votes against 29,000 that the tiers can't be trusted with.
    """
    decades = magnitude(entry.get("vote_count") or 0)
    return max(decades, OWNED_PROMINENCE) if on_server else decades


def person_prominence(entry: dict[str, Any]) -> float:
    """
    How well known a person is: TMDB's popularity score, read as it comes.

    Not banded like a title's, because TMDB scores people on a much smaller
    scale - Keanu Reeves is an 8.7 and his fifteen namesakes are all under 1.3
    - so rounding to orders of magnitude would call them all equally obscure.
    And unlike titles, where the exact name match is usually the right answer
    among titles of similar standing, an obscure namesake is the rule: there
    is exactly one person anybody means by "keanu".
    """
    return float(entry.get("popularity") or 0.0)


class SearchService:
    """Answers the search page: the results, the start screen, and a person."""

    def __init__(
        self,
        tmdb: TmdbClient | None = None,
        titles: TitleService | None = None,
        library: ServerLibrary | None = None,
    ) -> None:
        self._tmdb = tmdb
        self._titles = titles
        self._library = library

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
    # Results
    # ------------------------------------------------------------------

    async def search(
        self,
        db: AsyncSession,
        query: str,
        *,
        kind: TitleKind | None = None,
        on_server: bool = False,
        user_id: int | None = None,
    ) -> SearchResults:
        """
        Search titles, people, and genres.

        Args:
            kind: Narrow the titles to one category page. The counts are taken
                before this, so the type chips still say what they would show.
            on_server: Drop everything the server hasn't got. People are kept
                either way - a person isn't on or off the server.
            user_id: Whose list and ratings the cards report.

        Raises:
            TmdbError: TMDB couldn't be reached.
        """
        term = query.strip()
        if not term:
            return _empty_results(term)

        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()

        entries = await self._multi(term)
        people = self._people(entries, term)
        ranked = self._ranked_titles(entries, term, library)

        # A query that matched nobody's title but exactly one person's name is
        # a search for their work.
        via = people[0] if not ranked and len(people) == 1 else None
        if via is not None:
            ranked = self._sorted_credits(await self._credits(via.tmdb_id), library)

        cards = await self.titles.cards_for_entries(
            db, ranked[:TITLE_LIMIT], library, state=state
        )

        if on_server:
            cards = [card for card in cards if _in_chip(card, BrowseAvailability.ON_SERVER)]

        counts = SearchCounts(
            all=len(cards) + len(people),
            movie=sum(1 for card in cards if card.kind is TitleKind.MOVIE),
            show=sum(1 for card in cards if card.kind is TitleKind.SHOW),
            anime=sum(1 for card in cards if card.kind is TitleKind.ANIME),
            people=len(people),
        )

        if kind is not None:
            cards = [card for card in cards if card.kind is kind]

        leading = None if via is not None else _top_result(cards, term)
        top = await self._as_top_result(db, leading) if leading else None
        rest = [card for card in cards if card is not leading]

        genres = await self._genre_links(term)
        await db.commit()

        return SearchResults(
            query=term,
            top_result=top,
            people=people,
            genres=genres,
            groups=_groups(rest),
            counts=counts,
            via_person=via,
        )

    async def _as_top_result(
        self, db: AsyncSession, card: TitleCard
    ) -> SearchTopResult:
        """
        The leading card with its synopsis, which the groups' cards don't
        carry.

        Read from the `titles` row rather than kept from the TMDB entry,
        because that row is the one thing guaranteed to exist by now - the
        cards were just written through it.
        """
        stored = await self.titles.stored_titles(db, {card.tmdb_id})
        row = next(
            (
                title
                for title in stored.values()
                if TitleKind(title.kind) is card.kind
            ),
            None,
        )
        return SearchTopResult(**card.model_dump(), overview=row.overview if row else None)

    async def _multi(self, term: str) -> list[dict[str, Any]]:
        """
        TMDB's mixed search, over as many pages as SEARCH_PAGES allows.

        Stops early when TMDB runs out, which it usually does on page one for
        anything specific.
        """
        collected: list[dict[str, Any]] = []
        for page in range(1, SEARCH_PAGES + 1):
            results = await self.tmdb.search_multi(term, page=page)
            collected += results
            if len(results) < 20:
                break
        return collected

    def _ranked_titles(
        self, entries: list[dict[str, Any]], term: str, library: LibrarySnapshot
    ) -> list[dict[str, Any]]:
        """
        The title entries that match, best first.

        Prominence first (see OWNED_PROMINENCE), then how well the name
        matches, then the ones this server has, then TMDB's rating, then the
        name itself - so the order is stable for a given query rather than
        depending on what TMDB felt was popular this hour.
        """
        ranked: list[tuple[int, int, bool, float, str, dict[str, Any]]] = []
        seen: set[tuple[int, str]] = set()

        for entry in entries:
            tmdb_id = entry.get("id")
            if tmdb_id is None or entry.get("media_type") == "person":
                continue
            namespace = list_entry_namespace(entry)
            if (tmdb_id, namespace) in seen:
                continue
            name = title_of(entry)
            tier = relevance_tier(name, term)
            if tier is None:
                continue
            seen.add((tmdb_id, namespace))
            snapshot = library.snapshot_for(
                namespace, tmdb_id, name, year_of(entry)
            )
            ranked.append(
                (
                    -prominence(entry, on_server=snapshot.is_on_server),
                    tier,
                    not snapshot.is_on_server,
                    -(entry.get("vote_average") or 0),
                    name.casefold(),
                    entry,
                )
            )

        ranked.sort(key=lambda row: row[:5])
        return [row[-1] for row in ranked]

    def _people(self, entries: list[dict[str, Any]], term: str) -> list[SearchPerson]:
        """
        The people whose names match, most prominent first, then by how well
        the name matches.

        Prominence leads for the same reason it does for titles, and harder
        (see ``person_prominence``): among everyone whose name contains what
        you typed, the one you meant is the one most people mean.
        """
        matched: list[tuple[float, int, SearchPerson]] = []
        # TMDB lists the same person more than once - a separate acting and
        # crew credit for one name, and again across pages - and the row has
        # to show them once.
        seen: set[int] = set()

        for entry in entries:
            tmdb_id = entry.get("id")
            if entry.get("media_type") != "person" or tmdb_id is None:
                continue
            if tmdb_id in seen:
                continue
            name = entry.get("name") or ""
            tier = relevance_tier(name, term)
            if tier is None or tier > PEOPLE_MAX_TIER:
                continue
            seen.add(tmdb_id)
            matched.append(
                (
                    -person_prominence(entry),
                    tier,
                    SearchPerson(
                        tmdb_id=tmdb_id,
                        name=name,
                        role=person_role(entry),
                        profile_path=entry.get("profile_path"),
                        known_for=_known_for(entry),
                    ),
                )
            )

        matched.sort(key=lambda row: row[:2])
        return [person for *_, person in matched[:PEOPLE_LIMIT]]

    async def _genre_links(self, term: str) -> list[SearchGenre]:
        """
        Genres the query named, as links into Browse all.

        Movies first, then shows, because that is the order the nav is in. A
        genre both namespaces have - Drama, Comedy - is offered twice on
        purpose: they are two different pages of two different libraries.
        """
        namespaces = ((TitleKind.MOVIE, NAMESPACE_MOVIE), (TitleKind.SHOW, NAMESPACE_TV))
        links: list[SearchGenre] = []

        for kind, namespace in namespaces:
            names = sorted((await self.titles.genre_map(namespace)).values())
            for name in names:
                tier = relevance_tier(name, term)
                if tier is not None and tier <= GENRE_MAX_TIER:
                    links.append(SearchGenre(kind=kind, genre=name))

        return links

    # ------------------------------------------------------------------
    # Start screen
    # ------------------------------------------------------------------

    async def suggestions(
        self, db: AsyncSession, user_id: int | None = None
    ) -> SearchSuggestions:
        """
        The start screen: recent searches, popular searches, and genre tiles.

        Raises:
            TmdbError: TMDB couldn't be reached.
        """
        recent = await RecentSearchService.recent(db, user_id) if user_id else []
        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()

        trending = [
            entry
            for entry in await self.tmdb.trending("all")
            if entry.get("id") is not None and entry.get("media_type") != "person"
        ]
        popular = await self.titles.cards_for_entries(
            db, trending[:POPULAR_LIMIT], library, state=state
        )
        genres = await self._genre_tiles(db)
        await db.commit()

        return SearchSuggestions(
            recent=[
                RecentSearchEntry(id=row.id, query=row.query, searched_at=row.searched_at)
                for row in recent
            ],
            popular=popular,
            genres=genres,
        )

    async def _genre_tiles(self, db: AsyncSession) -> list[SearchGenre]:
        """
        The genre tiles, strongest on this server first.

        Ranked by how many titles of that genre the server actually has, so
        the tiles are a way into *your* library rather than a tour of TMDB's
        taxonomy. A server Grotto hasn't cached much of yet - or one that
        genuinely has little - is padded out of TMDB's genre lists, because
        eight tiles that go somewhere beat two that are about you.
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
        tiles = [
            SearchGenre(kind=TitleKind(kind), genre=genre)
            for (kind, genre), _ in ranked[:GENRE_TILE_LIMIT]
        ]

        if len(tiles) < GENRE_TILE_LIMIT:
            tiles += await self._padding_tiles(
                exclude={(tile.kind, tile.genre) for tile in tiles},
                wanted=GENRE_TILE_LIMIT - len(tiles),
            )
        return tiles

    async def _padding_tiles(
        self, exclude: set[tuple[TitleKind, str]], wanted: int
    ) -> list[SearchGenre]:
        """TMDB's genres, alternating movies and shows, minus what's already shown."""
        movies = sorted((await self.titles.genre_map(NAMESPACE_MOVIE)).values())
        shows = sorted((await self.titles.genre_map(NAMESPACE_TV)).values())

        tiles: list[SearchGenre] = []
        for movie_genre, show_genre in zip_longest(movies, shows):
            for kind, genre in ((TitleKind.MOVIE, movie_genre), (TitleKind.SHOW, show_genre)):
                if genre is None or (kind, genre) in exclude:
                    continue
                exclude.add((kind, genre))
                tiles.append(SearchGenre(kind=kind, genre=genre))
                if len(tiles) == wanted:
                    return tiles
        return tiles

    # ------------------------------------------------------------------
    # One person
    # ------------------------------------------------------------------

    async def person(
        self, db: AsyncSession, tmdb_id: int, user_id: int | None = None
    ) -> PersonDetail:
        """
        One person and everything they were in, with this server's
        availability on each title.

        Raises:
            TmdbNotFoundError: TMDB has no person with that id.
            TmdbError: TMDB couldn't be reached.
        """
        payload = await self.tmdb.get_person(tmdb_id)

        state = await self.titles.user_state(db, user_id)
        library = await self.library.snapshot()

        credits = self._sorted_credits(_credit_entries(payload), library)
        cards = await self.titles.cards_for_entries(
            db, credits[:PERSON_TITLE_LIMIT], library, state=state
        )
        await db.commit()

        return PersonDetail(
            tmdb_id=payload.get("id") or tmdb_id,
            name=payload.get("name") or "",
            role=person_role(payload),
            profile_path=payload.get("profile_path"),
            known_for=[],
            groups=_groups(cards),
            title_count=len(cards),
            on_server=sum(
                1 for card in cards if _in_chip(card, BrowseAvailability.ON_SERVER)
            ),
        )

    async def _credits(self, tmdb_id: int) -> list[dict[str, Any]]:
        """
        One person's credits, or nothing if TMDB can't answer for them.

        Empty rather than raising: this is only ever the fallback for a query
        that found a single person, and no titles is a better answer than no
        search results page.
        """
        try:
            payload = await self.tmdb.get_person(tmdb_id)
        except (TmdbNotFoundError, TmdbError):
            return []
        return _credit_entries(payload)

    def _sorted_credits(
        self, entries: list[dict[str, Any]], library: LibrarySnapshot
    ) -> list[dict[str, Any]]:
        """
        A person's titles: what the server has, then what they are known for.

        There is no query to rank against here - every one of these matched -
        so prominence is the whole order. Rating alone would lead a long
        career with whichever obscure short four people loved, and a page of
        40 credits has to open on the ones somebody recognises.
        """
        ordered: list[tuple[bool, int, float, str, dict[str, Any]]] = []
        for entry in entries:
            namespace = list_entry_namespace(entry)
            name = title_of(entry)
            snapshot = library.snapshot_for(
                namespace, entry["id"], name, year_of(entry)
            )
            ordered.append(
                (
                    not snapshot.is_on_server,
                    -prominence(entry),
                    -(entry.get("vote_average") or 0),
                    name.casefold(),
                    entry,
                )
            )

        ordered.sort(key=lambda row: row[:4])
        return [row[-1] for row in ordered]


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


def _top_result(cards: list[TitleCard], term: str) -> TitleCard | None:
    """
    The card that leads the page, or None when nothing is a close enough
    match to deserve the treatment.

    Only the best-ranked card is considered: if that one isn't what the query
    meant, nothing further down the list is either.
    """
    if not cards:
        return None
    tier = relevance_tier(cards[0].title, term)
    if tier is None or tier > TOP_RESULT_MAX_TIER:
        return None
    return cards[0]


def _known_for(entry: dict[str, Any]) -> list[str]:
    """The couple of titles TMDB sends with a person search hit."""
    return [
        name
        for name in (title_of(known) for known in (entry.get("known_for") or [])[:2])
        if name
    ]


def _credit_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Everything a person is credited on, deduplicated.

    Cast and crew are merged because the page is "what were they in", not
    "in what capacity" - and somebody who wrote and directed the same film
    should not get two cards for it.
    """
    credits = payload.get("combined_credits") or {}
    entries = [*(credits.get("cast") or []), *(credits.get("crew") or [])]

    best: dict[tuple[int, str], dict[str, Any]] = {}
    for entry in entries:
        tmdb_id = entry.get("id")
        media_type = entry.get("media_type")
        if tmdb_id is None or media_type not in (NAMESPACE_MOVIE, NAMESPACE_TV):
            continue
        best.setdefault((tmdb_id, media_type), entry)
    return list(best.values())


def _empty_results(term: str) -> SearchResults:
    """What a blank query returns: the shape, with nothing in it."""
    return SearchResults(
        query=term,
        top_result=None,
        people=[],
        genres=[],
        groups=_groups([]),
        counts=SearchCounts(all=0, movie=0, show=0, anime=0, people=0),
    )
