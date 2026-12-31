"""
test_titles.py

The title endpoints end to end: details and availability from
Sonarr/Radarr, through the API, with both backends faked.

What these guard, beyond "it returns 200":

- the shape the whole client depends on (the title card), and that the detail
  payload is a superset of it,
- that a title in neither library is looked up by id, and an unknown id is a 404,
- that the cache actually prevents a second read, and outlives an outage.
"""

import asyncio
from urllib.parse import urlparse

import pytest
import requests
from sqlalchemy import event

from app.config import get_settings
from app.db.models import utcnow
from app.services import known_titles
from app.services.library import episode_cache, lookup_cache, snapshot_cache
from app.services.titles import TitleService
from tests.conftest import (
    PROWLARR_URL,
    SHOKO_URL,
    SONARR_LIBRARY,
    SONARR_URL,
    TMDB_URL,
    UNKNOWN_ID,
    radarr_movie,
    sonarr_episode,
    sonarr_queue_entry,
    sonarr_series,
)


def backend_calls(mock_requests, path: str) -> int:
    """How many times a Sonarr/Radarr path was hit."""
    return sum(
        1
        for call in mock_requests.calls
        if urlparse(str(call.request.url)).path.endswith(path)
    )


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


class TestAccess:
    async def test_detail_requires_a_token(self, client):
        response = await client.get("/api/titles/movie-603")
        assert response.status_code == 401

    @pytest.mark.parametrize("title_id", ["603", "film-603", "movie-0", "movie-99999999999"])
    async def test_a_malformed_id_is_refused(self, client, user_headers, title_id):
        response = await client.get(f"/api/titles/{title_id}", headers=user_headers)
        assert response.status_code == 422


@pytest.mark.parametrize("page,method", [("recommended", "get_recommended"), ("anime", "get_anime")])
async def test_one_user_has_a_few_slow_reads_at_once(
    client, user_headers, monkeypatch, page, method
):
    now = most = 0

    async def slow(*_, **__):
        nonlocal now, most
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.02)
        now -= 1
        return [] if page == "recommended" else None

    monkeypatch.setattr(TitleService, method, slow)
    answers = await asyncio.gather(
        *(client.get(f"/api/titles/tv-{i}/{page}", headers=user_headers) for i in range(1, 9))
    )
    assert {r.status_code for r in answers} == {200}
    assert most == 3


# ---------------------------------------------------------------------------
# Anime
# ---------------------------------------------------------------------------


def _anidb(anidb_id: int, **fields) -> dict:
    titles = [
        {"Name": "Fruits Basket", "Language": "en", "Type": "Official"},
        {"Name": "Furuba", "Language": "x-jat", "Type": "Short"},
        {"Name": "Fruits Basket (2019)", "Language": "x-jat", "Type": "Main"},
        {"Name": "フルーツバスケット", "Language": "ja", "Type": "Official"},
    ]
    return {"ID": anidb_id, "Type": "TVSeries", "Titles": titles, **fields}


class TestAnimeDetail:
    @pytest.fixture
    def shoko(self, fake_sonarr, mock_requests, monkeypatch):
        """Two anime of one name, neither of which Shoko has read yet."""
        monkeypatch.setattr(get_settings(), "SHOKO_API_KEY", "test-shoko-key")
        fake_sonarr(
            library=[],
            lookup={"title": "Fruits Basket", "year": 2019, "seriesType": "anime"},
        )
        mock_requests.add(
            "GET",
            f"{SHOKO_URL}/Series/AniDB/Search",
            json={"List": [_anidb(1), _anidb(2), {**_anidb(3), "Type": "Movie"}]},
        )
        return mock_requests

    async def get(self, client, headers, title_id="tv-9"):
        response = await client.get(f"/api/titles/{title_id}/anime", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    async def test_the_one_of_that_year_is_downloaded_once(
        self, client, user_headers, shoko, monkeypatch
    ):
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/1", json=_anidb(1, AirDate="2001-07-05"))
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/2", status=404)
        shoko.add("POST", f"{SHOKO_URL}/Series/AniDB/2/Refresh", json=True)
        record = _anidb(
            2,
            AirDate="2019-04-06",
            EndDate="2019-09",
            EpisodeCount=25,
            Rating={"Value": 850, "MaxValue": 1000, "Votes": 1200},
            ShokoID=7,
        )
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/2", json=record)
        role = {"Staff": {"Name": "Iwami Manaka"}, "Character": {"Name": "Honda Tooru"}}
        shoko.add("GET", f"{SHOKO_URL}/Series/7/Cast", json=[role])

        anime = await self.get(client, user_headers)
        assert anime == {
            "anidb_id": 2,
            "other_titles": ["フルーツバスケット"],
            "rating": 8.5,
            "votes": 1200,
            "aired_from": "2019-04-06",
            "aired_to": "2019-09",
            "episode_count": 25,
            "cast": [
                {"name": "Iwami Manaka", "character": "Honda Tooru"}
            ],
        }
        refresh = next(c for c in shoko.calls if c.request.method == "POST")
        assert refresh.request.params["createSeriesEntry"] == "false"

        # Kept, so it doesn't wait for a turn either.
        monkeypatch.setattr("app.routes.titles.in_turn", None)
        assert await self.get(client, user_headers) == anime
        assert backend_calls(shoko, "/Series/AniDB/Search") == 1

    async def test_a_banned_shoko_is_not_asked_again_at_once(
        self, client, user_headers, shoko
    ):
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/1", status=404)
        shoko.add("POST", f"{SHOKO_URL}/Series/AniDB/1/Refresh", json=False)
        assert await self.get(client, user_headers) is None
        assert await self.get(client, user_headers) is None
        assert backend_calls(shoko, "/Refresh") == 1

    async def test_only_so_many_are_downloaded_a_day(
        self, client, user_headers, shoko, monkeypatch
    ):
        monkeypatch.setattr("app.services.shoko.MAX_DOWNLOADS_A_DAY", 1)
        shoko.add("GET", f"{SHOKO_URL}/Series/AniDB/1", status=404)
        shoko.add("POST", f"{SHOKO_URL}/Series/AniDB/1/Refresh", json=False)
        for title_id in ("tv-9", "tv-10"):
            assert await self.get(client, user_headers, title_id) is None
        assert backend_calls(shoko, "/Series/AniDB/1") == 3
        assert backend_calls(shoko, "/Refresh") == 1

    async def test_other_kinds_have_none(self, client, user_headers, fake_radarr):
        fake_radarr()
        assert await self.get(client, user_headers, "movie-603") is None


# ---------------------------------------------------------------------------
# TMDB
# ---------------------------------------------------------------------------


class TestTmdb:
    @pytest.fixture
    def tmdb(self, mock_requests, monkeypatch):
        monkeypatch.setattr(get_settings(), "TMDB_API_KEY", "secret-key")
        return mock_requests

    async def get(self, client, headers, path, status=200, **params):
        response = await client.get(f"/api/titles/{path}", params=params, headers=headers)
        assert response.status_code == status, response.text
        return response.json()

    async def test_a_show_nobody_has_gets_its_episodes(
        self, client, user_headers, fake_sonarr, tmdb
    ):
        fake_sonarr(library=[])
        tmdb.add("GET", f"{TMDB_URL}/find/1399", json={"tv_results": [{"id": 50}]})
        show = {
            "id": 50,
            "created_by": [{"name": "A Creator"}],
            "credits": {"cast": [{"name": "An Actor", "character": "Somebody"}]},
            "videos": {
                "results": [
                    {"site": "YouTube", "key": "teaser", "type": "Teaser", "official": True},
                    {"site": "YouTube", "key": "trailer", "type": "Trailer"},
                ]
            },
            "seasons": [
                {"season_number": 0, "episode_count": 3},
                {"season_number": 1, "episode_count": 2, "air_date": "2011-04-17"},
            ],
        }
        tmdb.add("GET", f"{TMDB_URL}/tv/50", json=show)
        episodes = [
            {"episode_number": 1, "name": "Pilot", "air_date": "2011-04-17", "still_path": "/a.jpg"},
            {"episode_number": 2, "name": "", "air_date": None},
        ]
        tmdb.add("GET", f"{TMDB_URL}/tv/50/season/1", json={"episodes": episodes})

        detail = await self.get(client, user_headers, "tv-1399")
        assert [s["season_number"] for s in detail["seasons"]] == [1]
        assert detail["crew"] == [{"name": "A Creator", "job": "Creator"}]
        assert detail["cast"][0]["name"] == "An Actor"
        assert detail["trailer_key"] == "trailer"

        season = await self.get(client, user_headers, "tv-1399/seasons/1")
        assert [(e["name"], e["status"]) for e in season["episodes"]] == [
            ("Pilot", "missing"),
            (None, "upcoming"),
        ]
        assert season["episodes"][0]["still_path"] == "https://image.tmdb.org/t/p/w300/a.jpg"

    async def test_episodes_sonarr_cannot_list_are_not_called_missing(
        self, client, user_headers, fake_sonarr, tmdb
    ):
        fake_sonarr(library=[sonarr_series(12, 1399, "Owned Show")])
        tmdb.replace("GET", f"{SONARR_URL}/episode", status=500)
        tmdb.add("GET", f"{TMDB_URL}/find/1399", json={"tv_results": [{"id": 50}]})
        show = {"id": 50, "seasons": [{"season_number": 1, "episode_count": 1}]}
        tmdb.add("GET", f"{TMDB_URL}/tv/50", json=show)

        detail = await self.get(client, user_headers, "tv-1399")
        assert detail["availability"]["status"] == "ready"
        assert detail["seasons"] == []
        await self.get(client, user_headers, "tv-1399/seasons/1", status=503)

    async def test_without_tmdb_the_page_still_works(
        self, client, user_headers, fake_radarr, tmdb, caplog
    ):
        fake_radarr()
        tmdb.add("GET", f"{TMDB_URL}/movie/603", status=500)
        for _ in range(2):
            detail = await self.get(client, user_headers, "movie-603")
            assert detail["title"] == "The Matrix"
        # Left alone for a while, and its key kept out of the log.
        assert backend_calls(tmdb, "/3/movie/603") == 1
        assert "secret-key" not in caplog.text

    async def test_a_refusal_only_costs_its_own_page(
        self, client, user_headers, fake_radarr, tmdb
    ):
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix"), radarr_movie(2, 11, "Other")])
        tmdb.add("GET", f"{TMDB_URL}/movie/603", status=414)
        tmdb.add("GET", f"{TMDB_URL}/movie/11", json={"id": 11, "tagline": "Still here"})
        await self.get(client, user_headers, "movie-603")
        assert (await self.get(client, user_headers, "movie-11"))["tagline"] == "Still here"

    async def test_a_season_number_has_a_limit(self, client, user_headers):
        await self.get(client, user_headers, "tv-1399/seasons/10000", status=422)

    async def test_ten_recommendations_without_asking_an_indexer(
        self, client, user_headers, fake_radarr, fake_prowlarr, tmdb
    ):
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix"), radarr_movie(2, 11, "Owned")])
        fake_prowlarr([])
        results = [
            {"id": number, "title": f"Film {number}", "release_date": "2020-01-01"}
            for number in range(11, 25)
        ]
        tmdb.add(
            "GET", f"{TMDB_URL}/movie/603", json={"recommendations": {"results": results}}
        )
        path = "movie-603/recommended"
        cards = await self.get(client, user_headers, path)
        assert [c["title_id"] for c in cards] == [f"movie-{n}" for n in range(11, 21)]
        assert {c["indexer_state"] for c in cards} == {"unknown"}
        assert not [c for c in tmdb.calls if c.request.url.startswith(PROWLARR_URL)]

        # One no indexer had goes to the end.
        await known_titles.mark(("movie", 12), seen=False, at=utcnow())
        cards = await self.get(client, user_headers, path)
        assert cards[-1]["title_id"] == "movie-12"
        assert cards[-1]["indexer_state"] == "not_found"

    @pytest.mark.parametrize(
        "path, body",
        [
            ("titles/movie-603/recommended", None),
            ("titles/tv-81189", None),
            ("search?q=lost", None),
            ("home", None),
            ("browse/show/featured", None),
            ("browse/show?audio=dub", None),
            ("me/list", None),
            ("titles/availability", {"titles": [{"title_id": "tv-81189"}]}),
            ("requests", {"title_id": "movie-27205"}),
            ("requests/batch", {"titles": [{"title_id": "movie-27205"}] * 2}),
            ("me/progress", {"file_id": "movie-603-1", "position_s": 900, "duration_s": 2000}),
            ("play", {"title_id": "tv-81189"}),
        ],
    )
    async def test_no_connection_is_held_while_another_service_answers(
        self, client, user_headers, fake_radarr, fake_sonarr, fake_prowlarr, tmdb, engine, path, body,
        media_root, fake_probe,
    ):
        """There are 30, so a few slow pages would lock everybody out."""
        media_root.write("tvshows/Show/S01E01.mkv", size=2048)
        fake_probe()
        fake_sonarr(
            library=[sonarr_series(12, 81189, "Show")],
            episodes=[sonarr_episode(1, file_path="/media/tvshows/Show/S01E01.mkv")],
        )
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix")])
        fake_prowlarr([])
        results = [{"id": 12, "title": "Lost Film", "release_date": "2020-01-01"}]
        tmdb.add(
            "GET", f"{TMDB_URL}/movie/603", json={"recommendations": {"results": results}}
        )
        await client.put("/api/me/list/movie-999", headers=user_headers)
        watched = {"file_id": "tv-81189-1-1-1", "position_s": 900, "duration_s": 2000}
        await client.put("/api/me/progress", json=watched, headers=user_headers)
        # Everything has to be asked for again.
        for cache in (snapshot_cache, episode_cache, lookup_cache):
            cache.clear()

        held = 0

        def count(change):
            def listener(_):
                nonlocal held
                held += change

            return listener

        for name, change in (("begin", 1), ("commit", -1), ("rollback", -1)):
            event.listen(engine.sync_engine, name, count(change))
        during = []
        send = requests.Session.request

        def counted(self, *args, **kwargs):
            during.append(held)
            return send(self, *args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(requests.Session, "request", counted)
            method = "GET" if body is None else "PUT" if path == "me/progress" else "POST"
            response = await client.request(
                method, f"/api/{path}", json=body, headers=user_headers
            )
        assert response.status_code == 200, response.text
        assert during and set(during) == {0}


# ---------------------------------------------------------------------------
# Movies
# ---------------------------------------------------------------------------


class TestMovieDetail:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_radarr, fake_sonarr):
        fake_radarr()
        fake_sonarr()

    async def test_metadata_comes_from_radarr(self, client, user_headers):
        response = await client.get(
            "/api/titles/movie-603", headers=user_headers
        )
        assert response.status_code == 200, response.text
        body = response.json()

        assert body["title_id"] == "movie-603"
        assert body["kind"] == "movie"
        assert body["title"] == "The Matrix"
        assert body["year"] == 1999
        assert body["genres"] == ["Action", "Science Fiction"]
        assert body["rating"] == 8.2
        assert body["runtime"] == 136
        assert body["imdb_id"] == "tt0133093"
        assert body["certification"] == "R"
        assert body["poster_path"] == "https://img.test/matrix.jpg"
        # Nothing supplies these at the moment.
        assert body["cast"] == body["crew"] == []
        assert body["trailer_key"] is None

    async def test_availability_comes_from_radarr(self, client, user_headers):
        response = await client.get(
            "/api/titles/movie-603", headers=user_headers
        )
        availability = response.json()["availability"]
        assert availability["status"] == "ready"
        assert availability["quality"] == "Bluray-1080p"

    async def test_languages_come_from_the_file_on_disk(self, client, user_headers):
        response = await client.get(
            "/api/titles/movie-603", headers=user_headers
        )
        body = response.json()
        assert body["audio_languages"] == ["English", "Spanish"]
        assert body["subtitle_languages"] == ["English", "French"]

    async def test_a_movie_has_no_seasons(self, client, user_headers):
        response = await client.get(
            "/api/titles/movie-603", headers=user_headers
        )
        assert response.json()["seasons"] == []

    async def test_not_in_radarr_is_missing(
        self, client, user_headers, fake_radarr, mock_requests
    ):
        """A title Radarr doesn't have reads as requestable, not as an error."""
        mock_requests.reset()
        fake_radarr(library=[])
        response = await client.get(
            "/api/titles/movie-603", headers=user_headers
        )
        assert response.json()["availability"]["status"] == "missing"


# ---------------------------------------------------------------------------
# Shows
# ---------------------------------------------------------------------------


class TestShowDetail:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_radarr, fake_sonarr):
        fake_radarr()
        self.fake_sonarr = fake_sonarr
        fake_sonarr(
            episodes=[
                sonarr_episode(1, season=0, episode_id=900),
                sonarr_episode(1),
                sonarr_episode(2),
                sonarr_episode(1, season=2, episode_id=2001),
            ]
        )

    async def test_metadata_and_ids(self, client, user_headers):
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        assert response.status_code == 200, response.text
        body = response.json()

        assert body["kind"] == "show"
        assert body["title"] == "Breaking Bad"
        assert body["year"] == 2008
        assert body["certification"] == "TV-MA"
        assert body["runtime"] == 47

    async def test_season_picker_skips_specials(self, client, user_headers):
        """
        Sonarr files specials as season 0. A picker that opens on Specials is
        wrong far more often than it's right.
        """
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        seasons = response.json()["seasons"]
        assert [s["season_number"] for s in seasons] == [1, 2]
        assert seasons[0]["episode_count"] == 2

    async def test_availability_counts_come_from_the_episode_records(self, client, user_headers):
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        availability = response.json()["availability"]
        assert availability["status"] == "ready"
        assert availability["episodes_have"] == 3
        assert availability["episodes_total"] == 3

    async def test_partial_show_reports_both_counts(
        self, client, user_headers, fake_sonarr, mock_requests
    ):
        mock_requests.reset()
        library = [{**SONARR_LIBRARY[0], "statistics": {"episodeFileCount": 3, "episodeCount": 8}}]
        fake_sonarr(
            library=library,
            episodes=[sonarr_episode(n, has_file=n <= 3) for n in range(1, 9)],
        )
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        availability = response.json()["availability"]
        assert availability["status"] == "partial"
        assert (availability["episodes_have"], availability["episodes_total"]) == (3, 8)

    async def test_downloading_show_reports_episode_progress(
        self, client, user_headers, fake_sonarr, mock_requests
    ):
        """
        The percentage belongs to an episode, not to the show. Two episodes
        downloading at once must not collapse into one queue entry.
        """
        mock_requests.reset()
        library = [{**SONARR_LIBRARY[0], "statistics": {"episodeFileCount": 0, "episodeCount": 2}}]
        fake_sonarr(
            library=library,
            episodes=[
                sonarr_episode(1, has_file=False, episode_id=1001),
                sonarr_episode(2, has_file=False, episode_id=1002),
            ],
            queue=[
                sonarr_queue_entry(1001, size=1000, left=750),  # 25%
                sonarr_queue_entry(1002, size=1000, left=100),  # 90%
            ],
        )
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        availability = response.json()["availability"]
        assert availability["status"] == "downloading"
        assert availability["progress_pct"] == 90


# ---------------------------------------------------------------------------
# Seasons
# ---------------------------------------------------------------------------


class TestSeasons:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_radarr, fake_sonarr):
        fake_radarr()
        fake_sonarr(
            episodes=[
                sonarr_episode(1, has_file=True),
                sonarr_episode(2, has_file=False, episode_id=1002),
                sonarr_episode(1, season=2, has_file=False, episode_id=2001),
                sonarr_episode(
                    2, season=2, has_file=False, episode_id=2002, air_date="2095-01-01"
                ),
            ]
        )

    async def test_names_and_stills_come_from_sonarr(self, client, user_headers):
        response = await client.get(
            "/api/titles/tv-81189/seasons/1", headers=user_headers
        )
        first = response.json()["episodes"][0]
        assert (first["name"], first["still_path"]) == (
            "Episode 1",
            "https://img.test/still.jpg",
        )

    async def test_opening_a_show_after_browsing_still_lists_its_seasons(
        self, client, user_headers
    ):
        """
        A browse page reads the library without episodes, which must not leave
        the season picker empty.
        """
        await client.get("/api/browse/show", headers=user_headers)
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        assert [s["season_number"] for s in response.json()["seasons"]] == [1, 2]

    async def test_episode_status_comes_from_sonarr(self, client, user_headers):
        """
        Sonarr says whether you can watch each episode.
        """
        await client.get("/api/titles/tv-81189", headers=user_headers)

        response = await client.get(
            "/api/titles/tv-81189/seasons/1", headers=user_headers
        )
        statuses = {e["number"]: e["status"] for e in response.json()["episodes"]}
        assert statuses == {1: "ready", 2: "missing"}

    async def test_counts_reflect_what_is_on_disk(self, client, user_headers):
        await client.get("/api/titles/tv-81189", headers=user_headers)

        response = await client.get(
            "/api/titles/tv-81189/seasons/1", headers=user_headers
        )
        body = response.json()
        assert (body["episodes_have"], body["episodes_total"]) == (1, 2)

    async def test_a_season_opened_directly_still_works(self, client, user_headers):
        """
        A shared link lands on the season endpoint with nothing cached, so it
        has to be able to read the episodes itself.
        """
        response = await client.get(
            "/api/titles/tv-81189/seasons/1", headers=user_headers
        )
        assert response.status_code == 200
        assert len(response.json()["episodes"]) == 2

    async def test_unaired_episodes_are_upcoming(self, client, user_headers):
        """
        An episode that hasn't aired gets no Request
        button, so it can't be lumped in with missing.
        """
        response = await client.get(
            "/api/titles/tv-81189/seasons/2", headers=user_headers
        )
        statuses = {e["number"]: e["status"] for e in response.json()["episodes"]}
        assert statuses == {1: "missing", 2: "upcoming"}

    async def test_movies_have_no_seasons(self, client, user_headers):
        response = await client.get(
            "/api/titles/movie-603/seasons/1", headers=user_headers
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Caching and failure
# ---------------------------------------------------------------------------


class TestCaching:
    async def test_availability_is_not_re_read_within_the_ttl(
        self, client, user_headers, fake_radarr, fake_sonarr, mock_requests
    ):
        """
        The cache exists so opening a title twice doesn't read
        Radarr twice. Without this the browse slice would hammer both
        backends once there is more than one card on screen.
        """
        fake_radarr()
        fake_sonarr()

        await client.get("/api/titles/movie-603", headers=user_headers)
        after_first = backend_calls(mock_requests, "/movie")

        await client.get("/api/titles/movie-603", headers=user_headers)

        assert after_first > 0
        assert backend_calls(mock_requests, "/movie") == after_first

    async def test_stale_availability_is_re_read(
        self, client, user_headers, fake_radarr, fake_sonarr, mock_requests
    ):
        """
        A snapshot that has aged out is refreshed, so a download that
        finished while the page was open is picked up on the next read.
        """
        fake_radarr()
        fake_sonarr()

        await client.get("/api/titles/movie-603", headers=user_headers)
        after_first = backend_calls(mock_requests, "/movie")

        snapshot_cache.expire()

        await client.get("/api/titles/movie-603", headers=user_headers)
        assert backend_calls(mock_requests, "/movie") > after_first

    @pytest.mark.parametrize("namespace", ["movie", "tv"])
    async def test_unknown_title_is_a_404(
        self, client, user_headers, fake_radarr, fake_sonarr, namespace
    ):
        fake_radarr()
        fake_sonarr()
        response = await client.get(
            f"/api/titles/{namespace}-{UNKNOWN_ID}", headers=user_headers
        )
        assert response.status_code == 404

    async def test_a_title_in_neither_library_is_looked_up_once(
        self, client, user_headers, fake_radarr, fake_sonarr, mock_requests
    ):
        fake_radarr()
        fake_sonarr()
        for _ in range(2):
            response = await client.get("/api/titles/movie-27205", headers=user_headers)
            assert response.json()["title"] == "Inception"
            assert response.json()["availability"]["status"] == "missing"
        assert backend_calls(mock_requests, "/movie/lookup/tmdb") == 1

    async def test_an_outage_keeps_serving_the_last_good_copy(
        self, client, user_headers, fake_radarr, fake_sonarr, mock_requests
    ):
        fake_radarr()
        fake_sonarr(episodes=[sonarr_episode(1)])
        await client.get("/api/titles/movie-603", headers=user_headers)

        mock_requests.reset()
        snapshot_cache.expire()
        episode_cache.clear()

        for title_id, name in (("movie-603", "The Matrix"), ("tv-81189", "Breaking Bad")):
            response = await client.get(f"/api/titles/{title_id}", headers=user_headers)
            assert response.status_code == 200, response.text
            assert response.json()["title"] == name
            assert response.json()["availability"]["status"] == "ready"

    async def test_one_app_being_down_does_not_hide_the_other(
        self, client, user_headers, fake_sonarr
    ):
        """Nothing cached and no Radarr: shows work, films say to try again."""
        fake_sonarr()
        show = await client.get("/api/titles/tv-81189", headers=user_headers)
        assert show.status_code == 200
        film = await client.get("/api/titles/movie-603", headers=user_headers)
        assert film.status_code == 503
        assert "Radarr" in film.json()["detail"]


# ---------------------------------------------------------------------------
# The availability poll
# ---------------------------------------------------------------------------


class TestAvailabilityPoll:
    """
    POST /titles/availability, which drives the progress bars.

    The one endpoint that is allowed to ignore both caches, because it exists
    to answer "how far along is this *now*".
    """

    @pytest.fixture
    async def downloading(self, fake_radarr, fake_sonarr):
        """A film Radarr is 60% through."""
        fake_radarr(
            library=[radarr_movie(2, 102, "Downloading Film", has_file=False)],
            queue=[
                {
                    "movieId": 2,
                    "status": "downloading",
                    "size": 1000.0,
                    "sizeleft": 400.0,
                    "title": "Downloading Film",
                }
            ],
        )
        fake_sonarr(library=[])

    async def test_requires_a_token(self, client):
        response = await client.post("/api/titles/availability", json={"titles": []})
        assert response.status_code == 401

    async def test_reports_progress_for_each_title(
        self, client, user_headers, downloading
    ):
        response = await client.post(
            "/api/titles/availability",
            json={"titles": [{"title_id": "movie-102"}]},
            headers=user_headers,
        )
        assert response.status_code == 200
        items = response.json()["items"]
        assert len(items) == 1
        assert items[0]["title_id"] == "movie-102"
        assert items[0]["availability"]["status"] == "downloading"
        assert items[0]["availability"]["progress_pct"] == 60

    async def test_re_reads_radarr_even_when_the_cache_is_fresh(
        self, client, user_headers, downloading, mock_requests
    ):
        """
        The whole point: a cached snapshot is what the bar is lagging behind.

        Every other reader is happy with a snapshot up to a minute old, which
        is why polling the detail endpoint instead would just return the same
        percentage until the TTL expired.
        """
        body = {"titles": [{"title_id": "movie-102"}]}
        await client.post("/api/titles/availability", json=body, headers=user_headers)
        after_first = backend_calls(mock_requests, "/movie")

        snapshot_cache.clear()  # Stands in for the poll floor having passed.
        await client.post("/api/titles/availability", json=body, headers=user_headers)

        assert after_first > 0
        assert backend_calls(mock_requests, "/movie") > after_first

    async def test_an_empty_batch_reads_nothing(
        self, client, user_headers, downloading, mock_requests
    ):
        """Nothing downloading on screen means nothing to ask either backend."""
        response = await client.post(
            "/api/titles/availability", json={"titles": []}, headers=user_headers
        )
        assert response.status_code == 200
        assert response.json()["items"] == []
        assert backend_calls(mock_requests, "/movie") == 0

    async def test_a_title_in_neither_library_is_missing(
        self, client, user_headers, downloading
    ):
        """One id nothing has shouldn't cost the caller the rest of its badges."""
        response = await client.post(
            "/api/titles/availability",
            json={"titles": [{"title_id": "movie-55"}, {"title_id": "movie-102"}]},
            headers=user_headers,
        )
        assert response.status_code == 200
        assert [
            (item["title_id"], item["availability"]["status"])
            for item in response.json()["items"]
        ] == [("movie-55", "missing"), ("movie-102", "downloading")]

    async def test_an_oversized_batch_is_refused(self, client, user_headers):
        limit = get_settings().AVAILABILITY_BATCH_LIMIT
        response = await client.post(
            "/api/titles/availability",
            json={
                "titles": [
                    {"title_id": f"movie-{100 + n}"} for n in range(limit + 1)
                ]
            },
            headers=user_headers,
        )
        assert response.status_code == 413


# ---------------------------------------------------------------------------
# Another show's files
# ---------------------------------------------------------------------------


def episode_of_length(number: int, run_time: str, season: int = 1, file_id: int | None = None):
    """An episode whose file is this long. Two with one file_id share a file."""
    record = sonarr_episode(
        number, season=season, episode_id=season * 100 + number, with_file_info=True
    )
    record["episodeFile"]["id"] = file_id or record["id"]
    record["episodeFile"]["mediaInfo"]["runTime"] = run_time
    return record


@pytest.mark.parametrize(
    "tags,role,expected",
    [
        ([4], "admin", [1]),
        ([4], "user", []),
        # Not known to share its name with anything.
        ([], "admin", []),
    ],
)
async def test_admins_are_told_of_files_that_may_be_another_shows(
    client, make_user, auth_headers, fake_sonarr, fake_radarr, tags, role, expected
):
    await make_user(role=role)
    headers = await auth_headers("user@example.com")
    fake_radarr()
    fake_sonarr(
        library=[
            {**sonarr_series(12, 74852, "Avatar"), "runtime": 24, "tags": tags}
        ],
        tags=[{"id": 4, "label": "grotto-74852"}],
        episodes=[
            episode_of_length(1, "2:00:00", season=0),
            episode_of_length(1, "1:03:51"),
            episode_of_length(2, "48:44"),
            episode_of_length(3, "24:10"),
            # Two episodes in one file, and one long one among normal ones.
            episode_of_length(1, "46:36", season=2, file_id=9),
            episode_of_length(2, "46:36", season=2, file_id=9),
            episode_of_length(3, "24:33", season=2),
            episode_of_length(4, "1:10:00", season=2),
        ],
    )
    response = await client.get("/api/titles/tv-74852", headers=headers)
    assert response.json()["odd_length_seasons"] == expected
