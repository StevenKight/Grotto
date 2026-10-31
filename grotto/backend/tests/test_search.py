"""
test_search.py

Search end to end: ranking, grouping, people, genres, the start screen, and
the person view, with Sonarr, Radarr, and TMDB all faked.

What these guard, beyond "it returns 200":

- **Ranking.** The four tiers in the order the slice specifies, and titles the
  server has breaking ties inside a tier. TMDB's own order is popularity,
  which is a different question, so this is entirely Grotto's doing.
- **Grouping.** Every result lands under exactly one of the three sections,
  the top result isn't also in one of them, and the type counts describe what
  each chip would show rather than what the current one does.
- **The person path.** A query that only matches one person becomes that
  person's work, and the person view answers with the same groups.
- **Recent searches.** Deduplicated case-insensitively, trimmed to six, and
  only ever the calling user's.
"""

import pytest

from app.db.models import RECENT_SEARCH_LIMIT
from app.services.search import (
    TIER_CONTAINS,
    TIER_EXACT,
    TIER_STARTS,
    TIER_WORD,
    relevance_tier,
)
from tests.conftest import (
    MOVIE_GENRES,
    TV_GENRES,
    radarr_movie,
    sonarr_series,
    tmdb_list_entry,
    tmdb_person,
    tmdb_person_entry,
)

# ---------------------------------------------------------------------------
# A small server: one film it has, one it is still looking for, one series
# it has half of
# ---------------------------------------------------------------------------

RADARR = [
    radarr_movie(1, 603, "The Matrix", year=1999),
    radarr_movie(2, 605, "Matrix Rebooted", year=2024, has_file=False),
]

SONARR = [
    sonarr_series(11, 81189, "Matrix Chronicles", tmdb_id=1396, have=4, total=10),
]

# What TMDB answers for "matrix". Deliberately in a bad order: TMDB sorts by
# popularity, so "Rematrix" with a 9.0 comes back above the film actually
# called Matrix, and the ranking has to fix that.
MATRIX_RESULTS = [
    tmdb_list_entry(702, "Rematrix", rating=9.0),
    tmdb_list_entry(703, "Unrelated Film", rating=9.9),
    tmdb_list_entry(700, "Matrix", rating=6.0),
    tmdb_list_entry(701, "Matrix Reloaded", rating=7.0),
    tmdb_list_entry(605, "Matrix Rebooted", rating=5.0, year="2024-01-01"),
    tmdb_list_entry(1396, "Matrix Chronicles", tv=True, rating=7.1),
    tmdb_list_entry(603, "The Matrix", rating=8.2, year="1999-03-30"),
    tmdb_person_entry(900, "Lana Wachowski", department="Directing"),
]

# Two titles that match "matr" equally well, where the one the server has is
# the worse rated of the pair. Nothing matches exactly, so whichever wins the
# tie is the one that leads the page.
MATR_RESULTS = [
    tmdb_list_entry(701, "Matrix Reloaded", rating=9.0),
    tmdb_list_entry(1396, "Matrix Chronicles", tv=True, rating=5.0),
]

# "zion": the exact match is a short nobody has heard of, and the film people
# mean is only a word match. TMDB is full of this - six different films are
# called exactly "Matrix".
OBSCURE_RESULTS = [
    tmdb_list_entry(800, "Zion", rating=7.1, votes=4),
    tmdb_list_entry(801, "The Zion Archive", rating=8.2, votes=29000),
]

# "chronicle": an exact match on a reasonably known film the server hasn't
# got, against a word match on the obscure series it has.
OWNED_RESULTS = [
    tmdb_list_entry(802, "Chronicle", rating=7.0, votes=500),
    tmdb_list_entry(1396, "Matrix Chronicles", tv=True, rating=5.0, votes=3),
]

WACHOWSKI_RESULTS = [
    tmdb_person_entry(
        900,
        "Lana Wachowski",
        department="Directing",
        known_for=[
            tmdb_list_entry(603, "The Matrix"),
            tmdb_list_entry(704, "Cloud Atlas"),
        ],
    ),
    tmdb_list_entry(703, "Unrelated Film", rating=9.9),
]

KEANU_RESULTS = [
    # Somebody credited on one reality show, called exactly what was typed.
    tmdb_person_entry(901, "Keanu", popularity=0.6),
    tmdb_person_entry(
        902,
        "Keanu Reeves",
        popularity=38.0,
        known_for=[
            tmdb_list_entry(603, "The Matrix"),
            tmdb_list_entry(705, "John Wick"),
        ],
    ),
    tmdb_list_entry(706, "Keanu", rating=6.4),
]
# TMDB repeats a person across pages, and search reads two of them.
KEANU_RESULTS.append(KEANU_RESULTS[1])

TRENDING = [
    tmdb_list_entry(603, "The Matrix", rating=8.2, year="1999-03-30"),
    tmdb_list_entry(701, "Matrix Reloaded", rating=7.0),
    {"id": 999, "media_type": "person", "name": "Someone"},
]

WACHOWSKI_PERSON = tmdb_person(
    900,
    "Lana Wachowski",
    department="Directing",
    crew=[
        tmdb_list_entry(603, "The Matrix", rating=8.2, year="1999-03-30"),
        tmdb_list_entry(704, "Cloud Atlas", rating=7.0),
        # The same title twice, as a writer and a director, which should
        # still be one card.
        tmdb_list_entry(704, "Cloud Atlas", rating=7.0),
    ],
)


@pytest.fixture
def search_server(fake_sonarr, fake_radarr, fake_tmdb):
    """
    Both libraries, TMDB's search for three queries, and its genre lists.

    The query-specific routes are registered first because respx matches in
    order, and the last one answers anything else.
    """
    fake_radarr(library=RADARR)
    fake_sonarr(library=SONARR)

    fake_tmdb.get(path="/search/multi", params={"query": "wachowski"}).respond(
        json={"results": WACHOWSKI_RESULTS}
    )
    fake_tmdb.get(path="/search/multi", params={"query": "keanu"}).respond(
        json={"results": KEANU_RESULTS}
    )
    fake_tmdb.get(path="/search/multi", params={"query": "matr"}).respond(
        json={"results": MATR_RESULTS}
    )
    fake_tmdb.get(path="/search/multi", params={"query": "zion"}).respond(
        json={"results": OBSCURE_RESULTS}
    )
    fake_tmdb.get(path="/search/multi", params={"query": "chronicle"}).respond(
        json={"results": OWNED_RESULTS}
    )
    fake_tmdb.get(path="/search/multi").respond(json={"results": MATRIX_RESULTS})

    fake_tmdb.get(path="/person/900").respond(json=WACHOWSKI_PERSON)
    fake_tmdb.get(path="/person/999").respond(status_code=404, json={})

    fake_tmdb.get(path="/genre/movie/list").respond(json=MOVIE_GENRES)
    fake_tmdb.get(path="/genre/tv/list").respond(json=TV_GENRES)
    fake_tmdb.get(path="/trending/all/week").respond(json={"results": TRENDING})
    return fake_tmdb


async def search(client, headers, **query) -> dict:
    """GET /search, with the query parameters spelled out by the caller."""
    response = await client.get("/api/search", params=query, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def ids(cards: list[dict]) -> list[int]:
    return [card["tmdb_id"] for card in cards]


def group(payload: dict, row_id: str) -> dict:
    return next(row for row in payload["groups"] if row["id"] == row_id)


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


class TestRelevanceTier:
    """The pure ranking function, which everything else is built on."""

    def test_tiers_in_order(self):
        assert relevance_tier("Matrix", "matrix") == TIER_EXACT
        assert relevance_tier("Matrix Reloaded", "matrix") == TIER_STARTS
        assert relevance_tier("The Matrix", "matrix") == TIER_WORD
        assert relevance_tier("Rematrix", "matrix") == TIER_CONTAINS

    def test_no_match_is_none(self):
        assert relevance_tier("Breaking Bad", "matrix") is None

    def test_case_and_padding_are_ignored(self):
        assert relevance_tier("THE MATRIX", "  Matrix ") == TIER_WORD

    def test_short_terms_do_not_match_on_substrings(self):
        # "a" is inside almost every title; matching it would rank the
        # catalogue rather than search it.
        assert relevance_tier("Breaking Bad", "a") is None
        assert relevance_tier("Breaking Bad", "bad") == TIER_WORD


class TestRanking:
    async def test_the_exact_match_leads_the_page(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix")
        # Not the 9.0-rated "Rematrix" TMDB put first.
        assert payload["top_result"]["tmdb_id"] == 700

    async def test_tiers_rank_within_a_group(self, client, user_headers, search_server):
        payload = await search(client, user_headers, q="matrix")

        # Starts-with before contains, however well rated the substring match.
        assert ids(group(payload, "search-not")["items"]) == [701, 702]
        # Starts-with before a word match.
        assert ids(group(payload, "search-on")["items"]) == [1396, 603]

    async def test_titles_the_server_has_break_ties(
        self, client, user_headers, search_server
    ):
        # Both start with "matr", so the tier is a tie; the series the server
        # has half of leads despite being the worse rated of the two.
        payload = await search(client, user_headers, q="matr")
        assert payload["top_result"]["tmdb_id"] == 1396

    async def test_a_title_nobody_has_heard_of_does_not_lead(
        self, client, user_headers, search_server
    ):
        # The short called exactly "Zion" has four votes. The film people mean
        # is only a word match, and it still leads.
        payload = await search(client, user_headers, q="zion")
        assert payload["top_result"]["title"] == "The Zion Archive"

    async def test_a_title_the_server_has_counts_as_well_known(
        self, client, user_headers, search_server
    ):
        # Three votes on TMDB, but it's in the library: searching your own
        # shelves shouldn't bury what's on them under better-known strangers.
        payload = await search(client, user_headers, q="chronicle")
        assert payload["top_result"]["tmdb_id"] == 1396

    async def test_titles_that_do_not_match_are_dropped(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix")
        everything = ids(
            [payload["top_result"]] + [c for r in payload["groups"] for c in r["items"]]
        )
        assert 703 not in everything

    async def test_top_result_needs_a_close_match(
        self, client, user_headers, search_server
    ):
        # "ematri" only appears in the middle of a name, so nothing deserves
        # the top-result treatment and the match stays in its group.
        payload = await search(client, user_headers, q="ematri")
        assert payload["top_result"] is None
        assert ids(group(payload, "search-not")["items"]) == [702]


# ---------------------------------------------------------------------------
# Grouping, counts, and the filters
# ---------------------------------------------------------------------------


class TestGrouping:
    async def test_grouped_by_where_each_title_stands(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix")

        assert payload["top_result"]["tmdb_id"] == 700
        # On the server: the ready film and the half-there series.
        assert sorted(ids(group(payload, "search-on")["items"])) == [603, 1396]
        # On the way: monitored, no file, nothing queued - Radarr is looking.
        assert ids(group(payload, "search-way")["items"]) == [605]
        assert sorted(ids(group(payload, "search-not")["items"])) == [701, 702]

    async def test_top_result_is_not_repeated_in_a_group(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix")
        grouped = ids([card for row in payload["groups"] for card in row["items"]])
        assert payload["top_result"]["tmdb_id"] not in grouped

    async def test_groups_are_always_returned(self, client, user_headers, search_server):
        # Empty sections come back rather than being dropped, like the browse
        # rows: the client hides them, and the shape stays the same.
        payload = await search(client, user_headers, q="rematri")
        assert [row["id"] for row in payload["groups"]] == [
            "search-on",
            "search-way",
            "search-not",
        ]

    async def test_availability_comes_from_the_server(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix")
        by_id = {
            card["tmdb_id"]: card
            for row in payload["groups"]
            for card in row["items"]
        }
        assert by_id[603]["availability"]["status"] == "ready"
        assert by_id[1396]["availability"]["episodes_have"] == 4
        assert by_id[1396]["availability"]["episodes_total"] == 10
        assert by_id[605]["availability"]["status"] == "searching"
        assert by_id[701]["availability"]["status"] == "missing"

    async def test_metadata_comes_from_tmdb(self, client, user_headers, search_server):
        payload = await search(client, user_headers, q="matrix")
        assert payload["top_result"]["poster_path"] == "/700-poster.jpg"
        assert payload["top_result"]["genres"] == ["Drama"]

    async def test_top_result_carries_a_synopsis(
        self, client, user_headers, search_server
    ):
        # The groups' cards don't have room for one; the leading card does.
        payload = await search(client, user_headers, q="matrix")
        assert payload["top_result"]["overview"] == "Something happens in Matrix."


class TestCounts:
    async def test_counts_cover_every_type(self, client, user_headers, search_server):
        payload = await search(client, user_headers, q="matrix")
        counts = payload["counts"]
        assert counts["movie"] == 5
        assert counts["show"] == 1
        assert counts["anime"] == 0
        assert counts["people"] == 0
        assert counts["all"] == 6

    async def test_counts_include_people(self, client, user_headers, search_server):
        payload = await search(client, user_headers, q="keanu")
        assert payload["counts"]["people"] == 2
        assert payload["counts"]["movie"] == 1
        # The All chip shows the people too, so its count has to include them.
        assert payload["counts"]["all"] == 3

    async def test_counts_are_taken_before_the_type_filter(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix", kind="show")
        shown = ids(
            [payload["top_result"]] if payload["top_result"] else []
        ) + ids([card for row in payload["groups"] for card in row["items"]])

        assert shown == [1396]
        # The chips still say what pressing them would show.
        assert payload["counts"]["movie"] == 5
        assert payload["counts"]["all"] == 6


class TestOnServerOnly:
    async def test_switch_drops_everything_else(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix", on_server="true")

        assert ids(group(payload, "search-way")["items"]) == []
        assert ids(group(payload, "search-not")["items"]) == []
        kept = [payload["top_result"]["tmdb_id"]] + ids(
            group(payload, "search-on")["items"]
        )
        assert sorted(kept) == [603, 1396]

    async def test_counts_follow_the_switch(self, client, user_headers, search_server):
        payload = await search(client, user_headers, q="matrix", on_server="true")
        assert payload["counts"]["all"] == 2


# ---------------------------------------------------------------------------
# People and genres
# ---------------------------------------------------------------------------


class TestPeople:
    async def test_matching_people_are_returned(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="keanu")
        # Both match the name; the one people mean leads, even though the
        # other is called exactly what was typed.
        assert [person["name"] for person in payload["people"]] == [
            "Keanu Reeves",
            "Keanu",
        ]
        person = payload["people"][0]
        assert person["role"] == "Actor"
        assert person["profile_path"] == "/902-profile.jpg"
        assert person["known_for"] == ["The Matrix", "John Wick"]

    async def test_a_person_listed_twice_appears_once(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="keanu")
        ids_seen = [person["tmdb_id"] for person in payload["people"]]
        assert len(ids_seen) == len(set(ids_seen))
        assert payload["counts"]["people"] == len(ids_seen)

    async def test_people_who_do_not_match_are_dropped(
        self, client, user_headers, search_server
    ):
        # Lana Wachowski comes back in TMDB's results for "matrix" because she
        # directed it; her name isn't what was searched for.
        payload = await search(client, user_headers, q="matrix")
        assert payload["people"] == []

    async def test_a_single_person_match_stands_in_for_the_query(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="wachowski")

        assert payload["via_person"]["name"] == "Lana Wachowski"
        assert payload["via_person"]["role"] == "Director"
        # Her work, grouped by where it stands - and no top result, because
        # the query wasn't a title.
        assert payload["top_result"] is None
        assert ids(group(payload, "search-on")["items"]) == [603]
        assert ids(group(payload, "search-not")["items"]) == [704]


class TestGenres:
    async def test_a_genre_query_offers_a_way_into_browse_all(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="drama")
        assert payload["genres"] == [
            {"kind": "movie", "genre": "Drama"},
            {"kind": "show", "genre": "Drama"},
        ]

    async def test_a_title_query_offers_no_genres(
        self, client, user_headers, search_server
    ):
        payload = await search(client, user_headers, q="matrix")
        assert payload["genres"] == []


# ---------------------------------------------------------------------------
# The person view
# ---------------------------------------------------------------------------


class TestPersonView:
    async def test_person_returns_their_titles_with_availability(
        self, client, user_headers, search_server
    ):
        response = await client.get("/api/people/900", headers=user_headers)
        assert response.status_code == 200, response.text
        payload = response.json()

        assert payload["name"] == "Lana Wachowski"
        assert payload["role"] == "Director"
        # Credited twice on Cloud Atlas, listed once.
        assert payload["title_count"] == 2
        assert payload["on_server"] == 1
        assert ids(group(payload, "search-on")["items"]) == [603]
        assert ids(group(payload, "search-not")["items"]) == [704]

    async def test_unknown_person_is_a_404(self, client, user_headers, search_server):
        response = await client.get("/api/people/999", headers=user_headers)
        assert response.status_code == 404

    async def test_person_requires_auth(self, client, search_server):
        response = await client.get("/api/people/900")
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# The start screen
# ---------------------------------------------------------------------------


class TestSuggestions:
    async def test_popular_searches_carry_availability(
        self, client, user_headers, search_server
    ):
        response = await client.get("/api/search/suggestions", headers=user_headers)
        assert response.status_code == 200, response.text
        payload = response.json()

        assert ids(payload["popular"]) == [603, 701]
        assert payload["popular"][0]["availability"]["status"] == "ready"
        assert payload["popular"][1]["availability"]["status"] == "missing"

    async def test_genre_tiles_lead_with_what_the_server_has(
        self, client, user_headers, search_server
    ):
        response = await client.get("/api/search/suggestions", headers=user_headers)
        tiles = response.json()["genres"]

        # The Matrix is on the server and TMDB files it under Drama, so that
        # tile outranks the ones padded out of TMDB's genre list.
        assert tiles[0] == {"kind": "movie", "genre": "Drama"}
        assert len({(t["kind"], t["genre"]) for t in tiles}) == len(tiles)

    async def test_recent_searches_start_empty(
        self, client, user_headers, search_server
    ):
        response = await client.get("/api/search/suggestions", headers=user_headers)
        assert response.json()["recent"] == []


# ---------------------------------------------------------------------------
# Recent searches
# ---------------------------------------------------------------------------


async def save(client, headers, query: str) -> dict:
    response = await client.post(
        "/api/me/searches", json={"query": query}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


async def recents(client, headers) -> list[str]:
    response = await client.get("/api/search/suggestions", headers=headers)
    assert response.status_code == 200, response.text
    return [entry["query"] for entry in response.json()["recent"]]


class TestRecentSearches:
    async def test_saved_searches_come_back_newest_first(
        self, client, user_headers, search_server
    ):
        await save(client, user_headers, "matrix")
        await save(client, user_headers, "breaking bad")

        assert await recents(client, user_headers) == ["breaking bad", "matrix"]

    async def test_saving_again_moves_it_up_without_repeating(
        self, client, user_headers, search_server
    ):
        await save(client, user_headers, "The Matrix")
        await save(client, user_headers, "breaking bad")
        await save(client, user_headers, "the matrix")

        # Same search, however it was typed - and now the most recent one.
        assert await recents(client, user_headers) == ["the matrix", "breaking bad"]

    async def test_only_the_last_six_are_kept(
        self, client, user_headers, search_server
    ):
        for n in range(RECENT_SEARCH_LIMIT + 2):
            await save(client, user_headers, f"query {n}")

        kept = await recents(client, user_headers)
        assert len(kept) == RECENT_SEARCH_LIMIT
        assert kept[0] == f"query {RECENT_SEARCH_LIMIT + 1}"
        assert "query 0" not in kept

    async def test_a_blank_search_is_rejected(self, client, user_headers):
        response = await client.post(
            "/api/me/searches", json={"query": "   "}, headers=user_headers
        )
        assert response.status_code == 422

    async def test_one_can_be_forgotten(self, client, user_headers, search_server):
        saved = await save(client, user_headers, "matrix")
        await save(client, user_headers, "breaking bad")

        response = await client.delete(
            f"/api/me/searches/{saved['id']}", headers=user_headers
        )
        assert response.status_code == 204
        assert await recents(client, user_headers) == ["breaking bad"]

    async def test_forgetting_one_twice_is_fine(
        self, client, user_headers, search_server
    ):
        saved = await save(client, user_headers, "matrix")
        for _ in range(2):
            response = await client.delete(
                f"/api/me/searches/{saved['id']}", headers=user_headers
            )
            assert response.status_code == 204

    async def test_all_can_be_cleared(self, client, user_headers, search_server):
        await save(client, user_headers, "matrix")
        await save(client, user_headers, "breaking bad")

        response = await client.delete("/api/me/searches", headers=user_headers)
        assert response.status_code == 204
        assert await recents(client, user_headers) == []

    async def test_history_is_per_user(
        self, client, user_headers, make_user, auth_headers, search_server
    ):
        await save(client, user_headers, "matrix")

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        assert await recents(client, other) == []
        assert await recents(client, user_headers) == ["matrix"]

    async def test_saving_requires_auth(self, client):
        response = await client.post("/api/me/searches", json={"query": "matrix"})
        assert response.status_code == 401
