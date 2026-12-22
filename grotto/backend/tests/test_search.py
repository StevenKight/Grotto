"""
test_search.py

The relevance tiers, the search page's shape while it has no source, the start
screen, and recent searches: deduplicated case-insensitively, trimmed to six,
and only ever the calling user's.
"""


from app.db.models import RECENT_SEARCH_LIMIT
from app.services.search import (
    TIER_CONTAINS,
    TIER_EXACT,
    TIER_STARTS,
    TIER_WORD,
    relevance_tier,
)
from tests.conftest import movie_row


async def search(client, headers, **query) -> dict:
    """GET /search, with the query parameters spelled out by the caller."""
    response = await client.get("/api/search", params=query, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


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


# ---------------------------------------------------------------------------
# The start screen
# ---------------------------------------------------------------------------


class TestResults:
    async def test_a_query_answers_with_an_empty_page(self, client, user_headers, store):
        """Nothing is searched yet, but the shape the client reads is whole."""
        await store(movie_row())
        payload = await search(client, user_headers, q=" matrix ")
        assert payload["query"] == "matrix"
        assert payload["top_result"] is None
        assert [row["items"] for row in payload["groups"]] == [[], [], []]
        assert payload["counts"]["all"] == 0


class TestSuggestions:
    async def test_genre_tiles_lead_with_what_the_server_has(
        self, client, user_headers, store, fake_sonarr, fake_radarr
    ):
        fake_sonarr()
        fake_radarr()
        await store(movie_row(genres=["Drama"]))
        # Reading the title is what records that it is on the server.
        await client.get("/api/titles/603", params={"kind": "movie"}, headers=user_headers)

        response = await client.get("/api/search/suggestions", headers=user_headers)
        assert response.json()["genres"] == [{"kind": "movie", "genre": "Drama"}]

    async def test_recent_searches_start_empty(
        self, client, user_headers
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
        self, client, user_headers
    ):
        await save(client, user_headers, "matrix")
        await save(client, user_headers, "breaking bad")

        assert await recents(client, user_headers) == ["breaking bad", "matrix"]

    async def test_saving_again_moves_it_up_without_repeating(
        self, client, user_headers
    ):
        await save(client, user_headers, "The Matrix")
        await save(client, user_headers, "breaking bad")
        await save(client, user_headers, "the matrix")

        # Same search, however it was typed - and now the most recent one.
        assert await recents(client, user_headers) == ["the matrix", "breaking bad"]

    async def test_only_the_last_six_are_kept(
        self, client, user_headers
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

    async def test_one_can_be_forgotten(self, client, user_headers):
        saved = await save(client, user_headers, "matrix")
        await save(client, user_headers, "breaking bad")

        response = await client.delete(
            f"/api/me/searches/{saved['id']}", headers=user_headers
        )
        assert response.status_code == 204
        assert await recents(client, user_headers) == ["breaking bad"]

    async def test_forgetting_one_twice_is_fine(
        self, client, user_headers
    ):
        saved = await save(client, user_headers, "matrix")
        for _ in range(2):
            response = await client.delete(
                f"/api/me/searches/{saved['id']}", headers=user_headers
            )
            assert response.status_code == 204

    async def test_all_can_be_cleared(self, client, user_headers):
        await save(client, user_headers, "matrix")
        await save(client, user_headers, "breaking bad")

        response = await client.delete("/api/me/searches", headers=user_headers)
        assert response.status_code == 204
        assert await recents(client, user_headers) == []

    async def test_history_is_per_user(
        self, client, user_headers, make_user, auth_headers
    ):
        await save(client, user_headers, "matrix")

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        assert await recents(client, other) == []
        assert await recents(client, user_headers) == ["matrix"]

    async def test_saving_requires_auth(self, client):
        response = await client.post("/api/me/searches", json={"query": "matrix"})
        assert response.status_code == 401
