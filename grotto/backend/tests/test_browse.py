"""
test_browse.py

The browse surfaces end to end: Home, the Featured views, and the Browse all
grid, with Sonarr, Radarr, and TMDB all faked.

What these guard, beyond "it returns 200":

- **Row composition.** Each surface returns the rows the design shows, in
  order, built from the right source - and the rows that later slices fill
  come back empty rather than missing, because the client's hide-empty-rows
  behaviour depends on that.
- **The filters.** Each availability chip, the genre filter, all four sorts,
  and anime's dub filter.
- **The library/TMDB join.** A title the server has is never also offered as
  one to request, availability always comes from Sonarr/Radarr, and metadata
  always comes from TMDB.
- **The bounds.** Hydration is capped per request, and `has_more` tells the
  truth at the edges, since it is the only thing Load more can read.
"""

import pytest

from app.schemas.browse import BrowseAvailability
from app.schemas.titles import TitleKind
from app.services.browse import BrowseService
from tests.conftest import (
    MOVIE_GENRES,
    TV_GENRES,
    radarr_movie,
    sonarr_episode,
    sonarr_series,
    tmdb_anime_entry,
    tmdb_list_entry,
    tmdb_movie,
    tmdb_page,
    tmdb_show,
)

# ---------------------------------------------------------------------------
# A small server: two films and two series, one of each not fully there
# ---------------------------------------------------------------------------

RADARR = [
    radarr_movie(1, 603, "The Matrix", year=1999, added="2026-02-01T00:00:00Z"),
    radarr_movie(2, 604, "The Matrix Reloaded", year=2003, added="2026-01-01T00:00:00Z"),
    radarr_movie(3, 605, "Unsearched", has_file=False, added="2026-03-01T00:00:00Z"),
]

SONARR = [
    sonarr_series(11, 81189, "Breaking Bad", tmdb_id=1396, added="2026-02-02T00:00:00Z"),
    sonarr_series(
        12, 81190, "Half Here", tmdb_id=1397, have=4, total=10, added="2026-01-02T00:00:00Z"
    ),
    sonarr_series(
        13, 81191, "Cowboy Bebop", tmdb_id=1398, series_type="anime",
        added="2026-03-02T00:00:00Z",
    ),
]

# TMDB's answer for each of the above. The summary call and the detail call
# share a path, so one registration serves both.
TMDB_TITLES = {
    "/movie/603": tmdb_movie(id=603, title="The Matrix", release_date="1999-03-30"),
    "/movie/604": tmdb_movie(
        id=604, title="The Matrix Reloaded", release_date="2003-05-15", vote_average=6.9
    ),
    "/movie/605": tmdb_movie(
        id=605, title="Unsearched", release_date="2021-01-01", vote_average=5.0
    ),
    "/tv/1396": tmdb_show(id=1396, name="Breaking Bad"),
    "/tv/1397": tmdb_show(id=1397, name="Half Here", vote_average=7.1),
    "/tv/1398": tmdb_show(
        id=1398,
        name="Cowboy Bebop",
        original_language="ja",
        genres=[{"id": 16, "name": "Animation"}],
        vote_average=8.7,
    ),
    # The titles the server doesn't have. A hero slide shows a certification
    # and a runtime, which a list entry doesn't carry, so the one slide built
    # from a TMDB list costs a summary call.
    "/movie/900": tmdb_movie(
        id=900, title="Wanted One", release_date="2025-01-01", vote_average=8.1
    ),
    "/movie/901": tmdb_movie(
        id=901, title="Wanted Two", release_date="2023-01-01", vote_average=7.0
    ),
    "/tv/910": tmdb_show(id=910, name="Wanted Show", vote_average=7.7),
    "/tv/920": tmdb_show(
        id=920,
        name="Wanted Anime",
        original_language="ja",
        genres=[{"id": 16, "name": "Animation"}],
        vote_average=8.4,
    ),
}

# What TMDB offers that the server hasn't got.
DISCOVER_MOVIES = [
    tmdb_list_entry(900, "Wanted One", rating=8.1, year="2025-01-01"),
    tmdb_list_entry(901, "Wanted Two", rating=7.0, year="2023-01-01", genre_ids=[28]),
]
DISCOVER_SHOWS = [tmdb_list_entry(910, "Wanted Show", tv=True, rating=7.7)]
DISCOVER_ANIME = [tmdb_anime_entry(920, "Wanted Anime", rating=8.4)]

TRENDING_ALL = [
    tmdb_list_entry(900, "Wanted One", rating=8.1),
    tmdb_list_entry(603, "The Matrix", year="1999-03-30"),
    {"id": 999, "media_type": "person", "name": "Someone"},
]


@pytest.fixture
def server(fake_sonarr, fake_radarr, fake_tmdb):
    """
    A whole working stack: both libraries, TMDB's titles, and its lists.

    Registered broadly so a test only has to override what it is about. Every
    mock is strict, so anything this doesn't cover fails the test rather than
    reaching the network.
    """
    fake_radarr(library=RADARR)
    fake_sonarr(library=SONARR)

    for path, payload in TMDB_TITLES.items():
        fake_tmdb.get(path=path).respond(json=payload)

    fake_tmdb.get(path="/genre/movie/list").respond(json=MOVIE_GENRES)
    fake_tmdb.get(path="/genre/tv/list").respond(json=TV_GENRES)
    fake_tmdb.get(path="/trending/all/week").respond(json={"results": TRENDING_ALL})
    fake_tmdb.get(path="/trending/movie/week").respond(
        json={"results": DISCOVER_MOVIES}
    )
    fake_tmdb.get(path="/trending/tv/week").respond(
        json={"results": DISCOVER_SHOWS + DISCOVER_ANIME}
    )
    fake_tmdb.get(path="/discover/movie").respond(json=tmdb_page(DISCOVER_MOVIES))
    fake_tmdb.get(path="/discover/tv").respond(
        json=tmdb_page(DISCOVER_SHOWS + DISCOVER_ANIME)
    )
    return fake_tmdb


@pytest.fixture
def anime_server(fake_sonarr, fake_radarr, fake_tmdb):
    """
    A server holding two anime films, one dubbed and one not.

    Films rather than series on purpose: Radarr reports a movie's audio
    languages in the library record itself, which is the only place a browse
    page can learn them without a call per title.
    """
    fake_radarr(
        library=[
            radarr_movie(
                21, 700, "Dubbed Film", added="2026-02-01T00:00:00Z",
                audio="Japanese / English",
            ),
            radarr_movie(
                22, 701, "Subbed Film", added="2026-01-01T00:00:00Z", audio="Japanese"
            ),
        ]
    )
    fake_sonarr(library=[])

    anime_movie = {
        "original_language": "ja",
        "genres": [{"id": 16, "name": "Animation"}],
    }
    fake_tmdb.get(path="/movie/700").respond(
        json=tmdb_movie(id=700, title="Dubbed Film", **anime_movie)
    )
    fake_tmdb.get(path="/movie/701").respond(
        json=tmdb_movie(id=701, title="Subbed Film", **anime_movie)
    )
    fake_tmdb.get(path="/genre/movie/list").respond(json=MOVIE_GENRES)
    fake_tmdb.get(path="/genre/tv/list").respond(json=TV_GENRES)
    fake_tmdb.get(path="/discover/tv").respond(json=tmdb_page([]))
    fake_tmdb.get(path="/trending/tv/week").respond(json={"results": []})
    return fake_tmdb


def row(payload: dict, row_id: str) -> dict:
    """One row out of a surface payload, by id."""
    match = next((r for r in payload["rows"] if r["id"] == row_id), None)
    assert match is not None, f"no row {row_id!r} in {[r['id'] for r in payload['rows']]}"
    return match


def titles_in(payload: dict) -> list[str]:
    return [item["title"] for item in payload["items"]]


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


class TestAccess:
    async def test_home_requires_a_token(self, client):
        assert (await client.get("/api/home")).status_code == 401

    async def test_featured_requires_a_token(self, client):
        assert (await client.get("/api/browse/movie/featured")).status_code == 401

    async def test_browse_requires_a_token(self, client):
        assert (await client.get("/api/browse/movie")).status_code == 401

    async def test_an_unknown_kind_is_rejected(self, client, user_headers, server):
        response = await client.get("/api/browse/documentary", headers=user_headers)
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# Home
# ---------------------------------------------------------------------------


class TestHome:
    async def test_returns_every_row_in_the_designed_order(
        self, client, user_headers, server
    ):
        response = await client.get("/api/home", headers=user_headers)
        assert response.status_code == 200, response.text
        assert [r["id"] for r in response.json()["rows"]] == [
            "continue",
            "requests",
            "trending",
            "loved",
            "new",
        ]

    async def test_rows_for_later_slices_are_empty_not_absent(
        self, client, user_headers, server
    ):
        """
        The client hides empty rows, so an empty row is how "not yet" is
        expressed. Dropping them instead would make the playback and ratings
        slices reshape this payload rather than fill it.
        """
        payload = (await client.get("/api/home", headers=user_headers)).json()
        for row_id in ("continue", "requests", "loved"):
            assert row(payload, row_id)["items"] == []

    async def test_new_on_grotto_is_the_server_newest_first(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/home", headers=user_headers)).json()
        new = row(payload, "new")
        # Cowboy Bebop (Mar 2) is newest, then Breaking Bad (Feb 2), The
        # Matrix (Feb 1), Half Here (Jan 2), The Matrix Reloaded (Jan 1).
        # "Unsearched" has no file, so it isn't on the server at all.
        assert titles_in(new) == [
            "Cowboy Bebop",
            "Breaking Bad",
            "The Matrix",
            "Half Here",
            "The Matrix Reloaded",
        ]

    async def test_trending_comes_from_tmdb_with_this_server_availability(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/home", headers=user_headers)).json()
        trending = row(payload, "trending")

        # People are in TMDB's trending list and are not titles.
        assert titles_in(trending) == ["Wanted One", "The Matrix"]
        statuses = {i["title"]: i["availability"]["status"] for i in trending["items"]}
        assert statuses == {"Wanted One": "missing", "The Matrix": "ready"}

    async def test_hero_leads_with_what_just_landed(self, client, user_headers, server):
        payload = (await client.get("/api/home", headers=user_headers)).json()
        hero = payload["hero"]

        assert [s["kicker"] for s in hero] == [
            "Just added",
            "Top rated on your server",
            "Trending · not on your server",
        ]
        assert hero[0]["title"] == "Cowboy Bebop"
        assert hero[0]["kicker_icon"] == "check"
        # The best thing on the server, and never the slide above it again.
        assert hero[1]["title"] == "Breaking Bad"
        assert hero[2]["title"] == "Wanted One"
        assert hero[2]["availability"]["status"] == "missing"

    async def test_hero_slides_carry_what_only_the_hero_shows(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/home", headers=user_headers)).json()
        slide = payload["hero"][1]
        assert slide["overview"]
        assert slide["certification"] == "TV-MA"
        assert slide["season_count"] == 2


# ---------------------------------------------------------------------------
# Featured
# ---------------------------------------------------------------------------


class TestFeatured:
    async def test_movies_rows(self, client, user_headers, server):
        payload = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        ids = [r["id"] for r in payload["rows"]]
        # Continue watching leads, and is empty for a viewer who hasn't
        # watched anything - the client drops empty rows, so the page still
        # opens on New on Grotto.
        assert ids[0] == "movie-continue"
        assert row(payload, "movie-continue")["items"] == []
        assert row(payload, "movie-continue")["still"] is True
        assert ids[1] == "movie-new"
        assert ids[2] == "movie-coming"
        assert ids[3] == "movie-trending"
        assert ids[-1] == "movie-popular-missing"
        assert row(payload, "movie-new")["title"] == "New on Grotto"

    async def test_shows_say_new_episodes(self, client, user_headers, server):
        payload = (
            await client.get("/api/browse/show/featured", headers=user_headers)
        ).json()
        assert row(payload, "show-new")["title"] == "New episodes on Grotto"

    async def test_anime_gets_airing_this_season_from_tmdb(
        self, client, user_headers, server
    ):
        """
        Anime runs in seasons, so the row is what is airing now whether or not
        the server has it - which is the row you pick a new series from.
        """
        payload = (
            await client.get("/api/browse/anime/featured", headers=user_headers)
        ).json()
        airing = row(payload, "anime-season")
        assert airing["title"] == "Airing this season"
        assert titles_in(airing) == ["Wanted Anime"]

    async def test_coming_soon_holds_what_the_server_is_chasing(
        self, client, user_headers, server
    ):
        payload = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        coming = row(payload, "movie-coming")
        # Monitored with no file and nothing queued is "searching".
        assert titles_in(coming) == ["Unsearched"]
        assert coming["availability"] == "coming"

    async def test_genre_rows_rank_by_what_the_server_has(
        self, client, user_headers, server
    ):
        payload = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        genre_rows = [r for r in payload["rows"] if r["genre"]]
        assert genre_rows, "expected at least one genre row"
        # Every film in the fixture is Action + Science Fiction, so both rank
        # equally and ties break by name.
        assert genre_rows[0]["title"] == "Action"
        assert genre_rows[0]["link_label"] == "See all action"
        assert "The Matrix" in titles_in(genre_rows[0])

    async def test_popular_missing_never_offers_what_you_have(
        self, client, user_headers, server
    ):
        payload = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        missing = row(payload, "movie-popular-missing")
        assert titles_in(missing) == ["Wanted One", "Wanted Two"]
        assert all(i["availability"]["status"] == "missing" for i in missing["items"])
        assert missing["availability"] == "not"

    async def test_anime_is_kept_off_the_shows_page(self, client, user_headers, server):
        """
        Sonarr's series type is the override: Cowboy Bebop is filed as anime
        there, so the shows page must not claim it.
        """
        shows = (
            await client.get("/api/browse/show/featured", headers=user_headers)
        ).json()
        anime = (
            await client.get("/api/browse/anime/featured", headers=user_headers)
        ).json()
        shows_titles = {t for r in shows["rows"] for t in titles_in(r)}
        anime_titles = {t for r in anime["rows"] for t in titles_in(r)}
        assert "Cowboy Bebop" not in shows_titles
        assert "Cowboy Bebop" in anime_titles


# ---------------------------------------------------------------------------
# Browse all
# ---------------------------------------------------------------------------


class TestBrowseFilters:
    async def test_defaults_to_your_library_newest_first_then_tmdb(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/browse/movie", headers=user_headers)).json()
        assert titles_in(payload) == [
            "Unsearched",
            "The Matrix",
            "The Matrix Reloaded",
            "Wanted One",
            "Wanted Two",
        ]

    async def test_on_your_server_chip(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie", params={"availability": "on"}, headers=user_headers
            )
        ).json()
        assert titles_in(payload) == ["The Matrix", "The Matrix Reloaded"]

    async def test_coming_soon_chip(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie",
                params={"availability": "coming"},
                headers=user_headers,
            )
        ).json()
        assert titles_in(payload) == ["Unsearched"]

    async def test_not_on_server_chip_reaches_tmdb(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie", params={"availability": "not"}, headers=user_headers
            )
        ).json()
        assert titles_in(payload) == ["Wanted One", "Wanted Two"]

    async def test_genre_filter(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie",
                params={"genre": "Action", "availability": "on"},
                headers=user_headers,
            )
        ).json()
        assert titles_in(payload) == ["The Matrix", "The Matrix Reloaded"]

        none = (
            await client.get(
                "/api/browse/movie",
                params={"genre": "Drama", "availability": "on"},
                headers=user_headers,
            )
        ).json()
        assert none["items"] == []

    async def test_sort_a_to_z(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie",
                params={"sort": "az", "availability": "on"},
                headers=user_headers,
            )
        ).json()
        assert titles_in(payload) == ["The Matrix", "The Matrix Reloaded"]

    async def test_sort_by_rating(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie",
                params={"sort": "rating", "availability": "on"},
                headers=user_headers,
            )
        ).json()
        # The Matrix is 8.2, Reloaded is 6.9.
        assert titles_in(payload) == ["The Matrix", "The Matrix Reloaded"]

    async def test_sort_by_year(self, client, user_headers, server):
        payload = (
            await client.get(
                "/api/browse/movie",
                params={"sort": "year", "availability": "on"},
                headers=user_headers,
            )
        ).json()
        assert titles_in(payload) == ["The Matrix Reloaded", "The Matrix"]

    async def test_genres_are_offered_for_the_filter(self, client, user_headers, server):
        payload = (await client.get("/api/browse/movie", headers=user_headers)).json()
        assert payload["genres"] == ["Action", "Drama"]

    async def test_anime_page_only_has_anime(self, client, user_headers, server):
        payload = (await client.get("/api/browse/anime", headers=user_headers)).json()
        assert titles_in(payload) == ["Cowboy Bebop", "Wanted Anime"]

    async def test_dub_filter_reads_the_file_on_the_server(
        self, client, user_headers, anime_server
    ):
        """
        Dubbed means the file on the server actually carries another audio
        track. A Japanese-only file is not a dub.
        """
        everything = (
            await client.get(
                "/api/browse/anime",
                params={"availability": "on"},
                headers=user_headers,
            )
        ).json()
        assert titles_in(everything) == ["Dubbed Film", "Subbed Film"]

        dubbed = (
            await client.get(
                "/api/browse/anime",
                params={"availability": "on", "audio": "dub"},
                headers=user_headers,
            )
        ).json()
        assert titles_in(dubbed) == ["Dubbed Film"]

    async def test_dub_filter_never_reaches_titles_you_do_not_have(
        self, client, user_headers, anime_server
    ):
        """
        Whether a title is dubbed is a fact about a file on disk, so a title
        the server hasn't got can't satisfy the filter. Topping the page up
        from TMDB would answer "dubbed only" with titles Grotto knows nothing
        about the audio of.
        """
        payload = (
            await client.get(
                "/api/browse/anime", params={"audio": "dub"}, headers=user_headers
            )
        ).json()
        assert titles_in(payload) == ["Dubbed Film"]
        assert payload["has_more"] is False


class TestBrowsePaging:
    async def test_has_more_is_false_when_everything_fits(
        self, client, user_headers, server
    ):
        payload = (
            await client.get(
                "/api/browse/movie", params={"availability": "on"}, headers=user_headers
            )
        ).json()
        assert payload["page"] == 1
        assert payload["has_more"] is False

    async def test_a_second_page_continues_the_same_sequence(
        self, client, user_headers, server, db
    ):
        """
        Page 2 picks up exactly where page 1 stopped, with no repeats and
        nothing skipped, which is the whole contract Load more relies on.
        """
        service = BrowseService()
        service.page_size = 2

        first = await service.browse(db, TitleKind.MOVIE, page=1)
        second = await service.browse(db, TitleKind.MOVIE, page=2)
        third = await service.browse(db, TitleKind.MOVIE, page=3)

        assert [i.title for i in first.items] == ["Unsearched", "The Matrix"]
        assert first.has_more is True
        assert [i.title for i in second.items] == ["The Matrix Reloaded", "Wanted One"]
        assert second.has_more is True
        assert [i.title for i in third.items] == ["Wanted Two"]
        assert third.has_more is False

    async def test_hydration_is_capped_per_request(self, client, user_headers, server, db):
        """
        A library title costs one TMDB call the first time Grotto sees it, so
        a cold cache against a big library has to be bounded. The page comes
        back short and says there is more, rather than fetching everything.
        """
        service = BrowseService()
        service.hydrate_limit = 1

        page = await service.browse(db, TitleKind.MOVIE, availability=BrowseAvailability.ON_SERVER)

        assert len(page.items) == 1
        assert page.has_more is True

    async def test_a_page_past_the_end_is_empty_rather_than_an_error(
        self, client, user_headers, server
    ):
        payload = (
            await client.get(
                "/api/browse/movie", params={"page": 99}, headers=user_headers
            )
        ).json()
        assert payload["items"] == []
        assert payload["has_more"] is False


class TestDiscoverQuality:
    async def test_discover_asks_tmdb_for_a_vote_quorum(
        self, client, user_headers, server
    ):
        """
        TMDB's catalogue goes all the way down, and without a floor a discover
        call surfaces it - "A to Z" opens on titles named after a single
        punctuation mark. "Highest rated" needs a bigger quorum still, since
        it ranks by the number those votes produce.
        """
        await client.get(
            "/api/browse/movie", params={"sort": "az"}, headers=user_headers
        )
        assert "vote_count.gte=50" in self._last_discover(server)

        await client.get(
            "/api/browse/movie", params={"sort": "rating"}, headers=user_headers
        )
        assert "vote_count.gte=200" in self._last_discover(server)

    @staticmethod
    def _last_discover(mock) -> str:
        urls = [
            str(call.request.url)
            for call in mock.calls
            if "/discover/" in str(call.request.url)
        ]
        assert urls, "expected a discover call"
        return urls[-1]


class TestLanguageCache:
    async def test_a_browse_refresh_does_not_erase_known_languages(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_tmdb, db
    ):
        """
        Sonarr reports languages per episode, so a library read - which is per
        series - never carries them; only opening a title learns them. A
        browse page must not write its empty answer over that, because
        nothing would put it back until someone opened the title again.
        """
        from sqlalchemy import select

        from app.db.models import Title, TitleAvailability

        fake_radarr(library=[])
        fake_sonarr(
            library=SONARR,
            episodes=[
                sonarr_episode(1, episode_id=5001, with_file_info=True),
            ],
        )
        for path in ("/tv/1396", "/tv/1397", "/tv/1398"):
            fake_tmdb.get(path=path).respond(json=TMDB_TITLES[path])
        fake_tmdb.get(path="/genre/tv/list").respond(json=TV_GENRES)
        fake_tmdb.get(path="/discover/tv").respond(json=tmdb_page([]))

        # Opening the title is what learns the languages.
        detail = await client.get(
            "/api/titles/1396", params={"kind": "show"}, headers=user_headers
        )
        assert detail.json()["audio_languages"] == ["English"]

        await client.get("/api/browse/show", headers=user_headers)

        title = await db.scalar(
            select(Title).where(Title.tmdb_id == 1396, Title.tmdb_namespace == "tv")
        )
        row = await db.scalar(
            select(TitleAvailability).where(TitleAvailability.title_id == title.id)
        )
        assert row.audio_languages == ["English"]


class TestExternalCalls:
    async def test_a_second_browse_does_not_re_read_the_libraries(
        self, client, user_headers, server, mock_requests
    ):
        """
        One library read answers every card on the page, and the snapshot is
        shared across requests - otherwise a grid of fifty badges would mean
        fifty lookups.
        """
        await client.get("/api/browse/movie", headers=user_headers)
        after_first = len(mock_requests.calls)
        await client.get("/api/browse/movie", headers=user_headers)

        assert len(mock_requests.calls) == after_first

    async def test_tmdb_being_down_does_not_take_the_page_down(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_tmdb
    ):
        """
        A library title TMDB can't answer for is one card missing, not a
        failed page: the server still knows what it has.
        """
        fake_radarr(library=RADARR)
        fake_sonarr(library=SONARR)
        fake_tmdb.get(path="/genre/movie/list").respond(json=MOVIE_GENRES)
        fake_tmdb.get(path="/genre/tv/list").respond(json=TV_GENRES)
        fake_tmdb.get(path="/discover/movie").respond(json=tmdb_page([]))
        fake_tmdb.route(host="api.themoviedb.org").respond(500)

        response = await client.get(
            "/api/browse/movie", params={"availability": "on"}, headers=user_headers
        )
        assert response.status_code == 200
        assert response.json()["items"] == []

    async def test_a_surface_that_needs_tmdb_reports_a_bad_gateway(
        self, client, user_headers, fake_sonarr, fake_radarr, fake_tmdb
    ):
        """
        Home's Trending row has no local fallback, so when TMDB is down the
        honest answer is 502 - not a 500, and not a page quietly missing a
        row the user asked for.
        """
        fake_radarr(library=RADARR)
        fake_sonarr(library=SONARR)
        fake_tmdb.route(host="api.themoviedb.org").respond(500)

        response = await client.get("/api/home", headers=user_headers)
        assert response.status_code == 502
