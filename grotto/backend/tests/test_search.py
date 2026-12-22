"""
test_search.py

The relevance tiers, reading release names, the results and their paging, and
the start screen.
"""

import asyncio
import time

import pytest

from app.config import get_settings
from app.services.library import LibraryUnavailableError
from app.services.popular import refresh_popular
from app.services.prowlarr import (
    ProwlarrClient,
    ProwlarrError,
    _searching,
    normal_name,
    release_name,
)
from app.services.search import (
    TIER_CONTAINS,
    TIER_EXACT,
    TIER_STARTS,
    TIER_WORD,
    SearchService,
    relevance_tier,
)
from tests.conftest import (
    PROWLARR_URL,
    SHOKO_URL,
    SONARR_URL,
    radarr_movie,
    release,
    sonarr_series,
)


async def search(client, headers, **query) -> dict:
    """GET /search, with the query parameters spelled out by the caller."""
    response = await client.get("/api/search", params=query, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def test_one_user_leaves_a_slot_for_others(client, user_headers, monkeypatch):
    now = most = here = 0

    async def slow(*_, indexers, on_server, **__):
        nonlocal now, most, here
        if on_server or not indexers:
            here += 1
        else:
            now += 1
            most = max(most, now)
            # Searches of the server alone never wait for these.
            while here < 16:
                await asyncio.sleep(0.01)
            now -= 1
        raise LibraryUnavailableError("done")

    monkeypatch.setattr(SearchService, "search", slow)
    ask = [
        client.get("/api/search", params={"q": f"{i}", **where}, headers=user_headers)
        for i in range(8)
        for where in ({}, {"indexers": False}, {"on_server": True})
    ]
    answers = await asyncio.wait_for(asyncio.gather(*ask), timeout=5)
    assert {r.status_code for r in answers} == {503}
    assert most == 3 < _searching._value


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
# Reading release names
# ---------------------------------------------------------------------------


class TestReleaseName:
    @pytest.mark.parametrize(
        "title,expected",
        [
            ("The.Matrix.1999.1080p.BluRay.x264-GRP", ("movie", "The Matrix", 1999)),
            ("Heat (1995) [1080p] [BluRay]", ("movie", "Heat", 1995)),
            ("2001.A.Space.Odyssey.1968.2160p", ("movie", "2001 A Space Odyssey", 1968)),
            ("Blade.Runner.2049.2017.1080p", ("movie", "Blade Runner 2049", 2017)),
            ("Heat.1995.1920x1080.x264", ("movie", "Heat", 1995)),
            ("The.Matrix.1999.1080p.BluRay.DD5.1x264-GRP", ("movie", "The Matrix", 1999)),
            ("Severance.1x05.1080p", ("tv", "Severance", None)),
            ("Severance.S02E03.1080p.WEB", ("tv", "Severance", None)),
            ("Severance.S01E01E02.1080p", ("tv", "Severance", None)),
            ("Shogun.2024.S01.2160p", ("tv", "Shogun", 2024)),
            ("Breaking Bad Season 3 Complete", ("tv", "Breaking Bad", None)),
            ("www.site.org - Severance S01E01", ("tv", "Severance", None)),
        ],
    )
    def test_films_and_shows(self, title, expected):
        found = release_name(release(title))
        assert (found.namespace, found.name, found.year) == expected

    def test_an_anime_episode_number_only_counts_for_anime(self):
        title = "[SubsPlease] Frieren - 12 (1080p) [ABCD].mkv"
        assert release_name(release(title, category=5070)).name == "Frieren"
        assert release_name(release(title)) is None
        # Another kind of television has to be checked with Shoko.
        assert release_name(release(title, category=5040)).unsure is True

    def test_a_date_is_an_episode_of_a_daily_show(self):
        found = release_name(release("The.Daily.Show.2026.12.15.1080p", category=5000))
        assert (found.namespace, found.name, found.year) == ("tv", "The Daily Show", None)

    def test_television_is_never_a_film_unless_it_is_anime(self):
        title = "Planet.Earth.2006.COMPLETE"
        assert release_name(release(title, category=5000)).namespace == "tv"
        assert release_name(release(title, category=5070)).namespace == "movie"
        assert release_name(release(title)).namespace == "movie"

    def test_a_name_with_neither_year_nor_season_is_skipped(self):
        assert release_name(release("matrix wallpapers")) is None

    def test_spellings_of_one_name_agree(self):
        assert normal_name("Shōgun (2024)") == normal_name("Shogun")
        assert normal_name("Ocean's Eleven") == normal_name("Oceans Eleven")
        assert normal_name("Fast & Furious") == normal_name("Fast and Furious")


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

THE_MATRIX = {"tmdbId": 603, "title": "The Matrix", "year": 1999, "overview": "Neo."}


def films(count: int) -> tuple[list[dict], list[dict]]:
    """Releases of that many different films, and Radarr's entry for each."""
    years = [(f"Matrix {chr(65 + n // 26)}{chr(65 + n % 26)}", n + 1) for n in range(count)]
    return (
        [release(f"{name}.2010.1080p") for name, _ in years],
        [{"tmdbId": n, "title": name, "year": 2010} for name, n in years],
    )


def prowlarr_calls(mock) -> int:
    return sum(1 for call in mock.calls if call.request.url.startswith(PROWLARR_URL))


def shown(payload: dict) -> list[str]:
    """Every title on the page, the top result first."""
    top = [payload["top_result"]] if payload["top_result"] else []
    return [c["title"] for c in top + [c for g in payload["groups"] for c in g["items"]]]


def test_a_junk_release_name_is_read_quickly():
    started = time.perf_counter()
    assert release_name(release("(" * 16000 + "S", category=5000)) is None
    assert time.perf_counter() - started < 0.5


class TestResults:
    async def test_releases_of_one_film_are_one_result(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        fake_prowlarr(
            [
                release("The.Matrix.1999.1080p.BluRay"),
                release("The Matrix (1999) 2160p"),
                release("Some.Camcorder.Thing.2020"),
            ]
        )
        payload = await search(client, user_headers, q=" matrix ")
        assert payload["query"] == "matrix"
        assert payload["top_result"]["title_id"] == "movie-603"
        assert payload["top_result"]["overview"] == "Neo."
        assert payload["top_result"]["availability"]["status"] == "missing"
        assert shown(payload) == ["The Matrix"]
        assert payload["counts"] == {"all": 1, "movie": 1, "show": 0, "anime": 0}
        assert payload["indexers_searched"] is True
        assert payload["has_more"] is False

    async def test_an_id_from_the_indexer_is_used(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[], lookup={"title": "Dept Q", "genres": []})
        fake_radarr(library=[])
        fake_prowlarr([release("Dept.Q.S01.1080p", category=5000, tvdbId=42)])
        payload = await search(client, user_headers, q="dept q")
        assert payload["top_result"]["title_id"] == "tv-42"

    async def test_a_film_of_another_year_is_not_a_match(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        fake_prowlarr([release("The.Matrix.2015.1080p")])
        assert shown(await search(client, user_headers, q="matrix")) == []

    async def test_the_server_is_searched_too(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        """And a film on both is one card, under the server's group."""
        fake_sonarr(library=[sonarr_series(2, 5, "Matrix Makers")])
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix", year=1999)])
        fake_prowlarr([release("The.Matrix.1999.1080p")])
        payload = await search(client, user_headers, q="matrix")
        assert sorted(shown(payload)) == ["Matrix Makers", "The Matrix"]
        assert payload["top_result"]["availability"]["status"] == "ready"

    async def test_an_episode_with_that_name_is_not_a_result(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        """Nor looked up, which is the slowest part of a search."""
        fake_sonarr(library=[], search=[{"tvdbId": 5, "title": "The Simpsons"}])
        fake_radarr(library=[], search=[THE_MATRIX])
        mock = fake_prowlarr(
            [
                release("The.Simpsons.S30E01.The.Matrix.1080p", category=5000),
                release("The.Matrix.1999.1080p"),
            ]
        )
        assert shown(await search(client, user_headers, q="matrix 1999")) == ["The Matrix"]
        assert not [c for c in mock.calls if "/series/lookup" in c.request.url]

    async def test_a_season_in_the_search_still_finds_the_show(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[], search=[{"tvdbId": 5, "title": "Severance"}])
        fake_radarr(library=[])
        fake_prowlarr([release("Severance.S02E01.1080p", category=5000)])
        assert shown(await search(client, user_headers, q="severance s02")) == ["Severance"]

    async def test_filters_and_counts(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[sonarr_series(2, 5, "Matrix Makers")])
        fake_radarr(library=[], search=[THE_MATRIX])
        mock = fake_prowlarr([release("The.Matrix.1999.1080p")])

        here = await search(client, user_headers, q="matrix", on_server=True)
        assert shown(here) == ["Matrix Makers"]
        assert prowlarr_calls(mock) == 0

        movies = await search(client, user_headers, q="matrix", kind="movie")
        assert shown(movies) == ["The Matrix"]
        assert movies["counts"] == {"all": 2, "movie": 1, "show": 1, "anime": 0}

    async def test_the_server_can_answer_first(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        """With what is on its way too, and without asking an indexer."""
        fake_sonarr(library=[sonarr_series(2, 5, "Matrix Makers")])
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix", has_file=False)])
        mock = fake_prowlarr([release("The.Matrix.Reloaded.2003.1080p")])
        payload = await search(client, user_headers, q="matrix", indexers=False)
        assert sorted(shown(payload)) == ["Matrix Makers", "The Matrix"]
        assert prowlarr_calls(mock) == 0

    async def test_a_popular_film_beats_an_obscure_exact_name(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(
            library=[],
            search=[{"tmdbId": 1, "title": "Matrix", "year": 2003}, THE_MATRIX],
        )
        fake_prowlarr(
            [
                release("Matrix.2003.DVDRip", seeders=1),
                release("The.Matrix.1999.1080p", seeders=900),
            ]
        )
        payload = await search(client, user_headers, q="matrix")
        assert shown(payload) == ["The Matrix", "Matrix"]

    async def test_without_prowlarr_the_server_still_answers(
        self, client, user_headers, fake_sonarr, fake_radarr, mock_requests
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix")])
        mock_requests.add("GET", f"{PROWLARR_URL}/search", status=500)
        payload = await search(client, user_headers, q="matrix")
        assert shown(payload) == ["The Matrix"]
        assert payload["indexers_searched"] is False

    async def test_a_genre_links_to_browse(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[radarr_movie(1, 603, "Heat", genres=("Drama",))])
        fake_prowlarr([])
        payload = await search(client, user_headers, q="dram")
        assert payload["genres"] == [{"kind": "movie", "genre": "Drama"}]


class TestFansubReleases:
    """Ones named "Title - 05", which only Shoko can say are anime."""

    @pytest.fixture
    def shoko(self, fake_sonarr, fake_radarr, fake_prowlarr, monkeypatch):
        monkeypatch.setattr(get_settings(), "SHOKO_API_KEY", "test-shoko-key")
        fake_radarr(library=[])
        fake_sonarr(
            library=[],
            search=[{"tvdbId": 9, "title": "Solo Leveling", "seriesType": "anime"}],
        )
        return fake_prowlarr(
            [
                release("[Group] Ore dake Level Up na Ken 2nd Season - 05 (1080p)", category=5040),
                release("Next Level Chef - 05 (1080p)", category=5040),
            ]
        )

    async def test_a_japanese_name_finds_the_show(self, client, user_headers, shoko):
        titles = [
            {"Name": "俺だけレベルアップな件", "Language": "ja", "Type": "Official"},
            {"Name": "Ore dake Level Up na Ken 2nd Season", "Language": "x-jat", "Type": "Main"},
            {"Name": "Solo Leveling Season 2", "Language": "en", "Type": "Official"},
        ]
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/Search", json={"List": [{"Titles": titles}]})
        # The words of the name, so the search keeps the release.
        payload = await search(client, user_headers, q="level")
        assert payload["counts"]["anime"] == payload["counts"]["all"] == 1
        terms = [
            c.request.params["term"]
            for c in shoko.calls
            if c.request.url.startswith(f"{SONARR_URL}/series/lookup")
        ]
        assert terms == ["Solo Leveling"]

    async def test_without_shoko_the_rest_still_works(self, client, user_headers, shoko):
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/Search", status=500)
        payload = await search(client, user_headers, q="level")
        assert payload["counts"]["all"] == 0
        assert payload["indexers_searched"] is True


class TestPaging:
    async def test_pages_come_from_one_search(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        """Most indexers can't page, so the first answer has to be paged here."""
        releases, known = films(30)
        fake_sonarr(library=[])
        fake_radarr(library=[], search=known)
        mock = fake_prowlarr(releases)

        first = await search(client, user_headers, q="matrix")
        assert (len(shown(first)), first["has_more"]) == (24, True)
        both = await search(client, user_headers, q="matrix", pages=2)
        assert (len(shown(both)), both["has_more"]) == (30, False)
        assert prowlarr_calls(mock) == 1

    async def test_a_full_batch_is_followed_by_the_next_offset(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        releases, known = films(110)
        fake_sonarr(library=[])
        fake_radarr(library=[], search=known)
        mock = fake_prowlarr(releases, paged=True)

        first = await search(client, user_headers, q="matrix")
        assert first["has_more"] is True
        assert prowlarr_calls(mock) == 1
        everything = await search(client, user_headers, q="matrix", pages=5)
        assert (len(shown(everything)), everything["has_more"]) == (110, False)
        assert prowlarr_calls(mock) == 2

    async def test_an_answered_search_waits_for_no_other(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        fake_prowlarr([release("The.Matrix.1999.1080p")])
        await search(client, user_headers, q="matrix")
        slots = _searching._value
        try:
            for _ in range(slots):
                await _searching.acquire()
            async with asyncio.timeout(5):
                found = await search(client, user_headers, q="matrix")
        finally:
            for _ in range(slots):
                _searching.release()
        assert shown(found) == ["The Matrix"]

    async def test_a_failed_second_batch_keeps_the_first(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr, monkeypatch
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        fake_prowlarr([release("The.Matrix.1999.1080p", indexerId=1)] * 100)
        search_first = ProwlarrClient.search

        def fails_later(self, term, categories, limit, offset=0):
            if offset:
                raise ProwlarrError("timed out")
            return search_first(self, term, categories, limit, offset)

        monkeypatch.setattr(ProwlarrClient, "search", fails_later)
        found = await search(client, user_headers, q="matrix")
        assert shown(found) == ["The Matrix"]
        assert found["indexers_searched"] is True

    async def test_a_very_long_search_is_refused(self, client, user_headers):
        response = await client.get(
            "/api/search", params={"q": "a" * 101}, headers=user_headers
        )
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# The start screen
# ---------------------------------------------------------------------------


class TestSuggestions:
    async def test_genre_tiles_lead_with_what_the_server_has(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[radarr_movie(1, 603, "Heat", genres=("Drama",))])

        response = await client.get("/api/search/suggestions", headers=user_headers)
        assert response.json()["genres"] == [{"kind": "movie", "genre": "Drama"}]

    async def test_popular_titles_show_once_they_are_known(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[radarr_movie(1, 603, "Heat", year=1995)])
        mock = fake_prowlarr([release("Heat.1995.1080p")])

        async def popular() -> list[str]:
            response = await client.get("/api/search/suggestions", headers=user_headers)
            return [card["title_id"] for card in response.json()["popular"]["items"]]

        # Opening the page must not wait for the indexers.
        assert await popular() == []
        assert prowlarr_calls(mock) == 0
        await refresh_popular()
        assert await popular() == ["movie-603"]
