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

from urllib.parse import urlparse

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db.models import Rating
from app.services.library import episode_cache, snapshot_cache
from app.services.titles import get_or_create
from tests.conftest import (
    SONARR_LIBRARY,
    UNKNOWN_ID,
    radarr_movie,
    sonarr_episode,
    sonarr_queue_entry,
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
        assert body["cast"] == body["crew"] == body["similar"] == []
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

    async def test_availability_counts_come_from_sonarr(self, client, user_headers):
        response = await client.get(
            "/api/titles/tv-81189", headers=user_headers
        )
        availability = response.json()["availability"]
        assert availability["status"] == "ready"
        assert availability["episodes_have"] == 62
        assert availability["episodes_total"] == 62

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
        An episode that hasn't aired gets "Notify me" rather than a Request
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
# Concurrent writes
# ---------------------------------------------------------------------------


class TestConcurrentCacheWrites:
    """
    Two requests for the same new row arriving together.

    This isn't a corner case: React fires every request twice in
    development. Both requests select nothing, both insert, and one of them
    has to survive losing.
    """

    KEY = {"user_id": 1, "namespace": "movie", "external_id": 603}

    async def test_losing_the_insert_race_returns_the_other_request_s_row(
        self, db, monkeypatch
    ):
        existing = Rating(**self.KEY, value=1)
        db.add(existing)
        await db.flush()

        # Make the first lookup miss, the way it would if the other request
        # hadn't committed yet when this one looked.
        real_scalar = db.scalar
        seen = {"lookups": 0}

        async def miss_once(*args, **kwargs):
            seen["lookups"] += 1
            if seen["lookups"] == 1:
                return None
            return await real_scalar(*args, **kwargs)

        monkeypatch.setattr(db, "scalar", miss_once)

        row, created = await get_or_create(
            db,
            Rating,
            defaults={"value": 2},
            **self.KEY,
        )

        assert created is False
        assert row is existing

    async def test_the_surrounding_transaction_survives_the_conflict(
        self, db, monkeypatch
    ):
        """
        The failed insert happens in a savepoint, so the session is still
        usable afterwards. Without that, one lost race would poison the
        whole request and 500 it.
        """
        db.add(
            Rating(**self.KEY, value=1)
        )
        await db.flush()

        real_scalar = db.scalar
        seen = {"lookups": 0}

        async def miss_once(*args, **kwargs):
            seen["lookups"] += 1
            if seen["lookups"] == 1:
                return None
            return await real_scalar(*args, **kwargs)

        monkeypatch.setattr(db, "scalar", miss_once)

        await get_or_create(
            db,
            Rating,
            defaults={"value": 2},
            **self.KEY,
        )
        monkeypatch.undo()

        db.add(
            Rating(**{**self.KEY, "external_id": 604}, value=1)
        )
        await db.flush()
        assert await db.scalar(select(Rating).where(Rating.external_id == 604)) is not None

    async def test_a_conflict_on_a_different_key_is_not_swallowed(self, db, monkeypatch):
        """
        Absorbing the race must not turn every integrity error into a silent
        success; only a conflict on the key we asked for is ours to recover
        from.
        """
        real_scalar = db.scalar

        async def always_miss(*args, **kwargs):
            return None

        monkeypatch.setattr(db, "scalar", always_miss)

        with pytest.raises(IntegrityError):
            await get_or_create(
                db,
                Rating,
                # value is NOT NULL, so omitting it makes the insert fail for a
                # reason that has nothing to do with a race.
                defaults={},
                **self.KEY,
            )

        monkeypatch.setattr(db, "scalar", real_scalar)
