"""
test_search.py

The relevance tiers, reading release names, finding titles by name, and the
start screen.
"""

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest

from app.config import get_settings
from app.services import known_titles
from app.services import search as search_service
from app.services.indexer_check import checks
from app.services.library import (
    LibraryUnavailableError,
    ServerLibrary,
    release_cache,
    search_cache,
)
from app.services.popular import popular_so_far, refresh_popular
from app.services.prowlarr import normal_name, release_name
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
    RADARR_URL,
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
    assert most == 3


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


def film(tmdb_id: int, title: str, year: int = 2020) -> dict:
    """A Radarr lookup result."""
    return {"tmdbId": tmdb_id, "title": title, "year": year}


def calls_to(mock, url: str) -> int:
    return sum(1 for call in mock.calls if call.request.url.startswith(url))


def shown(payload: dict) -> list[str]:
    """Every title on the page, the top result first."""
    top = [payload["top_result"]] if payload["top_result"] else []
    return [c["title"] for c in top + [c for g in payload["groups"] for c in g["items"]]]


def test_a_junk_release_name_is_read_quickly():
    started = time.perf_counter()
    assert release_name(release("(" * 16000 + "S", category=5000)) is None
    assert time.perf_counter() - started < 0.5


class TestResults:
    async def test_titles_are_found_without_the_indexers(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[])
        mock = fake_radarr(library=[], search=[THE_MATRIX])
        payload = await search(client, user_headers, q=" matrix ")
        assert payload["query"] == "matrix"
        assert payload["top_result"]["title_id"] == "movie-603"
        assert payload["top_result"]["overview"] == "Neo."
        assert payload["top_result"]["availability"]["status"] == "missing"
        assert payload["counts"] == {"all": 1, "movie": 1, "show": 0, "anime": 0}
        assert payload["incomplete"] is False
        assert calls_to(mock, PROWLARR_URL) == 0

    async def test_part_of_a_word_is_enough(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[])
        fake_radarr(
            library=[],
            search=[film(1, "The Odyssey"), film(2, "Odd Thomas"), film(3, "Theodora")],
        )
        assert shown(await search(client, user_headers, q="the od")) == ["The Odyssey"]

    @pytest.mark.parametrize("typed", ["spider m", "SPIDERMAN", "man spider", "spider-man 2002"])
    async def test_punctuation_and_case_are_ignored(
        self, client, user_headers, fake_sonarr, fake_radarr, typed
    ):
        fake_sonarr(library=[])
        fake_radarr(
            library=[],
            search=[film(1, "Spider-Man", 2002), film(2, "The Spiderwick Chronicles", 2008)],
        )
        assert shown(await search(client, user_headers, q=typed)) == ["Spider-Man"]

    @pytest.mark.parametrize(
        "typed",
        ["severance s02", "Severance S02E05", "severance season 2", "severance s2 episode 5"],
    )
    async def test_a_season_in_the_search_still_finds_the_show(
        self, client, user_headers, fake_sonarr, fake_radarr, typed
    ):
        mock = fake_sonarr(library=[])
        fake_radarr(library=[])

        def look_up(request):
            # Sonarr knows shows by name, and no season words are part of one.
            found = request.params["term"].casefold() == "severance"
            return 200, {}, json.dumps([{"tvdbId": 5, "title": "Severance"}] if found else [])

        mock.remove("GET", f"{SONARR_URL}/series/lookup")
        mock.add_callback("GET", f"{SONARR_URL}/series/lookup", callback=look_up)
        payload = await search(client, user_headers, q=typed)
        assert shown(payload) == ["Severance"]
        assert payload["top_result"]["title"] == "Severance"

    async def test_a_title_with_a_season_in_its_name_is_found_in_full(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[film(1, "Open"), film(2, "Open Season 2", 2008)])
        payload = await search(client, user_headers, q="open season 2")
        assert shown(payload) == ["Open Season 2", "Open"]

    async def test_a_popular_film_beats_an_obscure_exact_name(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[film(1, "Matrix", 2003), THE_MATRIX])
        fake_prowlarr(
            [
                release("Matrix.2003.DVDRip", seeders=1),
                release("The.Matrix.1999.1080p", seeders=900),
            ]
        )
        await refresh_popular()
        assert shown(await search(client, user_headers, q="matrix")) == ["The Matrix", "Matrix"]

    async def test_a_check_that_finds_a_shared_title_moves_it_up(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[], search=[{"tvdbId": 7, "title": "Matrix", "year": 1993}])
        fake_radarr(library=[], search=[THE_MATRIX])
        fake_prowlarr([release("The.Matrix.1999.1080p", seeders=900)])
        assert shown(await search(client, user_headers, q="matrix")) == ["Matrix", "The Matrix"]

        response = await client.post(
            "/api/titles/indexer-check",
            json={"titles": [{"title_id": "movie-603"}]},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text
        await checks.worker
        assert shown(await search(client, user_headers, q="matrix")) == ["The Matrix", "Matrix"]

    async def test_a_popular_longer_name_leads_what_was_typed(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[film(1, "The Od", 2003), film(2, "The Odyssey", 2026)])
        fake_prowlarr([release("The.Odyssey.2026.1080p", seeders=900)])
        await refresh_popular()
        payload = await search(client, user_headers, q="the od")
        assert shown(payload) == ["The Odyssey", "The Od"]

    async def test_names_as_shared_are_ranked_by_how_well_they_match(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(
            library=[],
            search=[
                film(1, "Iron Matrix", 2003),
                film(2, "Matrix Zero", 2004),
                film(3, "Matrix Two", 2005),
                film(4, "Matrix", 2006),
            ],
        )
        fake_prowlarr([release("Matrix.Two.2005.1080p", seeders=900)])
        await refresh_popular()
        payload = await search(client, user_headers, q="matrix")
        # The shared one leads even the exact name; the rest go by the name.
        assert shown(payload) == ["Matrix Two", "Matrix", "Matrix Zero", "Iron Matrix"]

    async def test_the_server_is_searched_too(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        """And a film on both is one card, under the server's group."""
        fake_sonarr(library=[sonarr_series(2, 5, "Matrix Makers")])
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix", year=1999)], search=[THE_MATRIX])
        payload = await search(client, user_headers, q="matrix")
        assert sorted(shown(payload)) == ["Matrix Makers", "The Matrix"]
        assert payload["top_result"]["availability"]["status"] == "ready"

    async def test_filters_and_counts(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[sonarr_series(2, 5, "Matrix Makers")])
        mock = fake_radarr(library=[], search=[THE_MATRIX])

        here = await search(client, user_headers, q="matrix", on_server=True)
        assert shown(here) == ["Matrix Makers"]
        assert calls_to(mock, f"{RADARR_URL}/movie/lookup") == 0

        movies = await search(client, user_headers, q="matrix", kind="movie")
        assert shown(movies) == ["The Matrix"]
        assert movies["counts"] == {"all": 2, "movie": 1, "show": 1, "anime": 0}

    async def test_a_show_here_and_downloading_is_shown_once(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        """Under what can be watched now, not again under what is on the way."""
        fake_radarr(library=[])
        fake_sonarr(
            library=[sonarr_series(2, 5, "Matrix Makers", have=50, total=51)],
            queue=[{"seriesId": 2, "status": "downloading", "size": 100, "sizeleft": 40}],
        )
        for where in ({}, {"on_server": True}):
            # Words out of order, so it isn't the top result.
            payload = await search(client, user_headers, q="makers matrix", **where)
            assert payload["top_result"] is None
            groups = {g["id"]: len(g["items"]) for g in payload["groups"]}
            assert groups == {"search-on": 1, "search-way": 0, "search-not": 0}
            assert payload["counts"]["all"] == 1

    async def test_the_instant_answer_asks_neither_app(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        """With what is on its way too, and what was found before."""
        fake_sonarr(library=[sonarr_series(2, 5, "Matrix Makers")])
        mock = fake_radarr(
            library=[radarr_movie(1, 603, "The Matrix", has_file=False)],
            search=[film(9, "Matrix Found Before")],
        )
        await search(client, user_headers, q="matrix")
        search_cache.clear()
        calls = len(mock.calls)
        payload = await search(client, user_headers, q="matr", indexers=False)
        assert sorted(shown(payload)) == ["Matrix Found Before", "Matrix Makers", "The Matrix"]
        assert not [c for c in mock.calls[calls:] if "lookup" in c.request.url]

    async def test_a_hanging_sonarr_does_not_hold_up_the_films(
        self, client, user_headers, fake_sonarr, fake_radarr, monkeypatch
    ):
        monkeypatch.setattr(search_service, "LOOKUP_WAIT_SECONDS", 0.2)
        mock = fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        asked = []

        def slow(request):
            asked.append(request.req_kwargs["timeout"])
            time.sleep(0.6)
            return 200, {}, json.dumps([{"tvdbId": 5, "title": "Matrix Show"}])

        mock.remove("GET", f"{SONARR_URL}/series/lookup")
        mock.add_callback("GET", f"{SONARR_URL}/series/lookup", callback=slow)

        first = await search(client, user_headers, q="matrix")
        assert (shown(first), first["incomplete"]) == (["The Matrix"], True)
        await asyncio.sleep(0.8)
        late = await search(client, user_headers, q="matrix")
        assert sorted(shown(late)) == ["Matrix Show", "The Matrix"]
        assert late["incomplete"] is False
        assert asked == [search_service.LOOKUP_TIMEOUT_SECONDS]

    async def test_films_can_be_had_before_the_shows(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        mock = fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])

        def slow(request):
            time.sleep(0.5)
            return 200, {}, json.dumps([{"tvdbId": 5, "title": "Matrix Show"}])

        mock.remove("GET", f"{SONARR_URL}/series/lookup")
        mock.add_callback("GET", f"{SONARR_URL}/series/lookup", callback=slow)

        first = await search(client, user_headers, q="matrix", films_first=True)
        assert (shown(first), first["incomplete"]) == (["The Matrix"], True)
        both = await search(client, user_headers, q="matrix")
        assert sorted(shown(both)) == ["Matrix Show", "The Matrix"]

    async def test_one_app_down_leaves_the_other_and_is_not_asked_again_yet(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        mock = fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        mock.replace("GET", f"{SONARR_URL}/series/lookup", status=500)
        for _ in range(2):
            payload = await search(client, user_headers, q="matrix")
            assert (shown(payload), payload["incomplete"]) == (["The Matrix"], True)
        assert calls_to(mock, f"{SONARR_URL}/series/lookup") == 1

    async def test_a_genre_links_to_browse(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[radarr_movie(1, 603, "Heat", genres=("Drama",))])
        payload = await search(client, user_headers, q="dram")
        assert payload["genres"] == [{"kind": "movie", "genre": "Drama"}]

    async def test_a_very_long_search_is_refused(self, client, user_headers):
        response = await client.get(
            "/api/search", params={"q": "a" * 101}, headers=user_headers
        )
        assert response.status_code == 422


class TestReleaseMatching:
    """Which title a release is, as the popular list reads it."""

    async def test_a_film_of_another_year_is_not_a_match(
        self, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX])
        fake_prowlarr([release("The.Matrix.2015.1080p")])
        await refresh_popular()
        assert popular_so_far() == []

    async def test_an_id_from_the_indexer_is_used(
        self, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[], lookup={"title": "Dept Q", "genres": []})
        fake_radarr(library=[])
        fake_prowlarr([release("Dept.Q.S01.1080p", category=5000, tvdbId=42)])
        await refresh_popular()
        assert [t.title_id for t in popular_so_far()] == ["tv-42"]


    async def test_a_title_is_placed_by_its_most_shared_release(
        self, client, fake_sonarr, fake_radarr, fake_prowlarr
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[], search=[THE_MATRIX, film(2, "Heat", 1995)])
        year = datetime.now(UTC).year
        # Two of the searches find Heat, one a far less shared release of it.
        found = {
            str(year): [
                release("Heat.1995.2160p", seeders=500),
                release("The.Matrix.1999.1080p", seeders=50),
            ],
            str(year - 1): [release("Heat.1995.720p", seeders=5)],
        }

        def searched(request):
            return 200, {}, json.dumps(found.get(request.params["query"], []))

        mock = fake_prowlarr([])
        mock.remove("GET", f"{PROWLARR_URL}/search")
        mock.add_callback("GET", f"{PROWLARR_URL}/search", callback=searched)
        await refresh_popular()
        assert [t.title for t in popular_so_far()] == ["Heat", "The Matrix"]
        saved = await known_titles.load_popular()
        assert [t.title for t in saved] == ["Heat", "The Matrix"]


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

    async def test_a_japanese_name_finds_the_show(self, shoko):
        titles = [
            {"Name": "俺だけレベルアップな件", "Language": "ja", "Type": "Official"},
            {"Name": "Ore dake Level Up na Ken 2nd Season", "Language": "x-jat", "Type": "Main"},
            {"Name": "Solo Leveling Season 2", "Language": "en", "Type": "Official"},
        ]
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/Search", json={"List": [{"Titles": titles}]})
        await refresh_popular()
        assert [t.title for t in popular_so_far()] == ["Solo Leveling"]
        terms = [
            c.request.params["term"]
            for c in shoko.calls
            if c.request.url.startswith(f"{SONARR_URL}/series/lookup")
        ]
        # Several of the popular searches find it, and no other name is asked for.
        assert set(terms) == {"Solo Leveling"}

    async def test_a_shoko_failure_keeps_the_anime_listed(
        self, client, user_headers, shoko
    ):
        japanese = release(
            "[Group] Ore dake Level Up na Ken 2nd Season - 05 (1080p)",
            category=5040,
            seeders=50,
        )
        releases = [japanese, release("Some.Show.S01E01.1080p", category=5000)]
        english = release("[Group] Solo Leveling - 05 (1080p)", category=5040, seeders=90)
        shoko.replace("GET", f"{PROWLARR_URL}/search", json=[english, *releases])
        shoko.replace(
            "GET",
            f"{SONARR_URL}/series/lookup",
            json=[
                {"tvdbId": 9, "title": "Solo Leveling", "seriesType": "anime"},
                {"tvdbId": 8, "title": "Some Show"},
            ],
        )
        names = [
            {
                "Name": "Ore dake Level Up na Ken 2nd Season",
                "Language": "x-jat",
                "Type": "Main",
            },
            {"Name": "Solo Leveling Season 2", "Language": "en", "Type": "Official"},
        ]
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/Search", json={"List": [{"Titles": names}]})
        await refresh_popular()
        assert len(popular_so_far()) == 2
        # A search saves the show again, as Sonarr alone names it.
        await search(client, user_headers, q="solo leveling")
        # A restart, with only the Japanese name still being shared.
        search_cache.clear()
        release_cache.clear()
        shoko.replace("GET", f"{PROWLARR_URL}/search", json=releases)
        shoko.replace("GET", f"{SHOKO_URL}/Series/AniDB/Search", status=500)
        await refresh_popular()
        assert [t.title for t in popular_so_far()] == ["Solo Leveling", "Some Show"]

    async def test_a_name_two_shows_fit_is_kept_on_neither(self, shoko):
        shoko.replace(
            "GET",
            f"{SONARR_URL}/series/lookup",
            json=[
                {"tvdbId": 7, "title": "Yu Yu Hakusho"},
                {"tvdbId": 6, "title": "Yu Yu Hakusho", "seriesType": "anime"},
            ],
        )
        names = [
            {"Name": "Yuu Yuu Hakusho", "Language": "x-jat", "Type": "Main"},
            {"Name": "Yu Yu Hakusho", "Language": "en", "Type": "Official"},
        ]
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/Search", json={"List": [{"Titles": names}]})
        title = await ServerLibrary().title_for_release(
            release_name(release("[Group] Yuu Yuu Hakusho - 05 (1080p)", category=5040))
        )
        assert title.external_id == 7
        assert title.aliases == []

    async def test_without_shoko_the_rest_still_works(self, shoko):
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/Search", status=500)
        await refresh_popular()
        assert popular_so_far() == []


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
        assert calls_to(mock, PROWLARR_URL) == 0
        await refresh_popular()
        assert await popular() == ["movie-603"]
