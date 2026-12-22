"""
test_search.py

The relevance tiers, the search page's shape while it has no source, and the
start screen's genre tiles.
"""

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
