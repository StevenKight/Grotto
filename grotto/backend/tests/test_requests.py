"""
test_requests.py

POST /requests end to end, with Sonarr, Radarr, and TMDB all faked.

What these guard, beyond "it returns 200":

- **Adds are by id, never by name.** The whole reason /media/add was retired
  is that a text search can add the wrong title, so the tests assert on the
  URL Sonarr and Radarr were actually called with.
- **The row outlives a failed send.** A request that Sonarr rejects is still a
  request, with a retry time on it, because the alternative is silently losing
  what somebody asked for.
- **The quota holds, and admins are exempt.**
- **A batch is partial rather than all-or-nothing.** My list can be longer
  than a daily quota.
"""

from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.db.models import (
    REQUEST_FAILED,
    REQUEST_MAX_ATTEMPTS,
    REQUEST_PENDING,
    REQUEST_SENT,
    Request,
    Title,
    utcnow,
)
from app.services.requests import RequestService
from tests.conftest import (
    SONARR_LOOKUP,
    sonarr_episode,
    tmdb_movie,
    tmdb_show,
)

# A show the faked Sonarr knows about but doesn't have, so requesting it is a
# real add rather than a no-op.
GOT_TVDB = SONARR_LOOKUP["tvdbId"]
GOT_TMDB = 1399


def calls_to(mock_requests, method: str, path: str) -> list:
    """Every faked call to one method and path."""
    return [
        call
        for call in mock_requests.calls
        if call.request.method == method
        and urlparse(str(call.request.url)).path.endswith(path)
    ]


def query_of(call) -> dict:
    return parse_qs(urlparse(str(call.request.url)).query)


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


class TestAccess:
    async def test_requesting_needs_a_token(self, client, mock_requests):
        response = await client.post(
            "/api/requests", json={"tmdb_id": 603, "kind": "movie"}
        )
        assert response.status_code == 401
        assert not mock_requests.calls

    async def test_kind_is_required(self, client, user_headers, mock_requests):
        """A TMDB id alone doesn't say whether it means a film or a series."""
        response = await client.post(
            "/api/requests", json={"tmdb_id": 603}, headers=user_headers
        )
        assert response.status_code == 422
        assert not mock_requests.calls

    async def test_scope_must_be_one_we_know(self, client, user_headers):
        response = await client.post(
            "/api/requests",
            json={"tmdb_id": 603, "kind": "movie", "scope": "everything"},
            headers=user_headers,
        )
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# Movies
# ---------------------------------------------------------------------------


class TestRequestingAMovie:
    @pytest.fixture(autouse=True)
    def _fakes(self, fake_tmdb, fake_radarr, fake_sonarr):
        fake_tmdb.get(path="/movie/27205").respond(json=tmdb_movie(id=27205))
        fake_radarr()
        fake_sonarr()

    async def test_it_adds_by_tmdb_id_not_by_name(
        self, client, user_headers, mock_requests
    ):
        response = await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

        lookups = calls_to(mock_requests, "GET", "/movie/lookup/tmdb")
        assert len(lookups) == 1
        assert query_of(lookups[0])["tmdbId"] == ["27205"]

        # The text search is never touched.
        assert not calls_to(mock_requests, "GET", "/movie/lookup")
        assert len(calls_to(mock_requests, "POST", "/movie")) == 1

    async def test_it_reports_the_new_availability(self, client, user_headers):
        response = await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )
        body = response.json()

        assert body["status"] == REQUEST_SENT
        # Radarr has it and is looking, which is rule 7 of the status order
        # rather than rule 3 - the request is no longer merely pending.
        assert body["availability"] == "searching"
        assert body["scope"] == "title"

    async def test_it_uses_the_configured_profile_and_root_folder(
        self, client, user_headers, mock_requests
    ):
        await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )

        add = calls_to(mock_requests, "POST", "/movie")[0]
        import json

        payload = json.loads(add.request.body)
        assert payload["rootFolderPath"] == "/media/movies"
        assert payload["addOptions"]["searchForMovie"] is True

    async def test_a_movie_already_in_radarr_is_not_added_twice(
        self, client, user_headers, mock_requests, fake_tmdb
    ):
        """
        Requesting something the server already has is a normal thing to do -
        a stale card, two people at once - and must not be an error.
        """
        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())

        response = await client.post(
            "/api/requests", json={"tmdb_id": 603, "kind": "movie"}, headers=user_headers
        )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == REQUEST_SENT
        assert not calls_to(mock_requests, "POST", "/movie")


# ---------------------------------------------------------------------------
# Shows
# ---------------------------------------------------------------------------


class TestRequestingAShow:
    @pytest.fixture(autouse=True)
    def _fakes(self, fake_tmdb, fake_radarr, fake_sonarr):
        fake_tmdb.get(path=f"/tv/{GOT_TMDB}").respond(
            json=tmdb_show(id=GOT_TMDB, external_ids={"tvdb_id": GOT_TVDB})
        )
        fake_radarr()
        self.sonarr = fake_sonarr

    async def test_it_adds_by_tvdb_id(self, client, user_headers, mock_requests):
        self.sonarr()

        response = await client.post(
            "/api/requests",
            json={"tmdb_id": GOT_TMDB, "kind": "show"},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

        lookups = calls_to(mock_requests, "GET", "/series/lookup")
        assert len(lookups) == 1
        assert query_of(lookups[0])["term"] == [f"tvdb:{GOT_TVDB}"]
        assert len(calls_to(mock_requests, "POST", "/series")) == 1

    async def test_a_show_with_no_tvdb_id_cannot_be_requested(
        self, client, user_headers, fake_tmdb, mock_requests
    ):
        """
        Sonarr is reached by TVDB id, so there is nothing to add. This is what
        the `unavailable` badge and "Can't be requested yet" mean.
        """
        self.sonarr()
        fake_tmdb.get(path="/tv/4242").respond(
            json=tmdb_show(id=4242, external_ids={"imdb_id": "tt1"})
        )

        response = await client.post(
            "/api/requests", json={"tmdb_id": 4242, "kind": "show"}, headers=user_headers
        )

        assert response.status_code == 409
        assert "TVDB" in response.json()["detail"]
        assert not calls_to(mock_requests, "POST", "/series")

    async def test_requesting_missing_episodes_monitors_and_searches_them(
        self, client, user_headers, mock_requests
    ):
        """
        The detail page's "Request missing" button. Monitoring alone wouldn't
        do anything until Sonarr next happened to look, so both calls matter.
        """
        self.sonarr(
            episodes=[
                sonarr_episode(1, episode_id=501, has_file=True),
                sonarr_episode(2, episode_id=502, has_file=False),
                sonarr_episode(3, episode_id=503, has_file=False),
            ]
        )

        response = await client.post(
            "/api/requests",
            json={
                "tmdb_id": GOT_TMDB,
                "kind": "show",
                "scope": "episodes",
                "episodes": [[1, 2], [1, 3]],
            },
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

        import json

        monitor = json.loads(
            calls_to(mock_requests, "PUT", "/episode/monitor")[0].request.body
        )
        assert sorted(monitor["episodeIds"]) == [502, 503]
        assert monitor["monitored"] is True

        command = json.loads(calls_to(mock_requests, "POST", "/command")[0].request.body)
        assert command["name"] == "EpisodeSearch"
        assert sorted(command["episodeIds"]) == [502, 503]

    async def test_episodes_already_on_disk_are_left_alone(
        self, client, user_headers, mock_requests
    ):
        """
        "Request missing" means the missing ones. Re-searching a file that is
        already there would have Sonarr hunting upgrades nobody asked for.
        """
        self.sonarr(
            episodes=[
                sonarr_episode(1, episode_id=501, has_file=True),
                sonarr_episode(2, episode_id=502, has_file=False),
            ]
        )

        await client.post(
            "/api/requests",
            json={
                "tmdb_id": GOT_TMDB,
                "kind": "show",
                "scope": "episodes",
                "episodes": [[1, 1], [1, 2]],
            },
            headers=user_headers,
        )

        import json

        monitor = json.loads(
            calls_to(mock_requests, "PUT", "/episode/monitor")[0].request.body
        )
        assert monitor["episodeIds"] == [502]

    async def test_a_season_request_adds_the_show_unmonitored(
        self, client, user_headers, mock_requests
    ):
        """
        Asking for season 2 shouldn't quietly pull all nine seasons, so the
        show goes in with monitoring off and only that season's episodes are
        monitored afterwards.
        """
        self.sonarr(
            episodes=[
                sonarr_episode(1, season=1, episode_id=501, has_file=False),
                sonarr_episode(1, season=2, episode_id=601, has_file=False),
                sonarr_episode(2, season=2, episode_id=602, has_file=False),
            ]
        )

        await client.post(
            "/api/requests",
            json={
                "tmdb_id": GOT_TMDB,
                "kind": "show",
                "scope": "season",
                "seasons": [2],
            },
            headers=user_headers,
        )

        import json

        add = json.loads(calls_to(mock_requests, "POST", "/series")[0].request.body)
        assert add["addOptions"]["monitor"] == "none"
        assert add["addOptions"]["searchForMissingEpisodes"] is False

        monitor = json.loads(
            calls_to(mock_requests, "PUT", "/episode/monitor")[0].request.body
        )
        assert sorted(monitor["episodeIds"]) == [601, 602]


class TestAnimeRootFolder:
    async def test_anime_goes_to_its_own_root_folder(
        self, client, user_headers, fake_tmdb, fake_sonarr, fake_radarr, mock_requests
    ):
        fake_sonarr()
        fake_radarr()
        fake_tmdb.get(path="/tv/5555").respond(
            json=tmdb_show(
                id=5555,
                original_language="ja",
                genres=[{"id": 16, "name": "Animation"}],
                external_ids={"tvdb_id": GOT_TVDB},
            )
        )

        response = await client.post(
            "/api/requests", json={"tmdb_id": 5555, "kind": "anime"}, headers=user_headers
        )
        assert response.status_code == 200, response.text

        import json

        add = json.loads(calls_to(mock_requests, "POST", "/series")[0].request.body)
        assert add["rootFolderPath"] == "/media/anime"


# ---------------------------------------------------------------------------
# Failure and retries
# ---------------------------------------------------------------------------


class TestDispatchFailure:
    @pytest.fixture(autouse=True)
    def _fakes(self, fake_tmdb, fake_sonarr, fake_radarr):
        fake_tmdb.get(path="/movie/27205").respond(json=tmdb_movie(id=27205))
        fake_sonarr()
        fake_radarr(add_status=500, added={"message": "no root folder"})

    async def test_a_rejected_add_still_leaves_a_request(
        self, client, user_headers, db
    ):
        """
        The row is written before anything is sent, so a Radarr that says no
        costs the user nothing: the request stands and will be retried.
        """
        response = await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == REQUEST_PENDING
        # Nothing has reached Radarr, so rule 3 applies: requested.
        assert body["availability"] == "requested"

        row = await db.scalar(select(Request).where(Request.id == body["id"]))
        assert row.attempts == 1
        assert row.next_attempt_at is not None
        assert "500" in row.last_error

    async def test_it_gives_up_after_three_attempts(
        self, client, user_headers, db, session_factory
    ):
        response = await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )
        request_id = response.json()["id"]
        service = RequestService()

        # Two more passes, each made due by hand rather than by waiting out
        # the backoff.
        for _ in range(REQUEST_MAX_ATTEMPTS - 1):
            async with session_factory() as session:
                row = await session.scalar(
                    select(Request).where(Request.id == request_id)
                )
                row.next_attempt_at = utcnow()
                await session.commit()
                await service.dispatch_pending(session)

        async with session_factory() as session:
            row = await session.scalar(select(Request).where(Request.id == request_id))
            assert row.attempts == REQUEST_MAX_ATTEMPTS
            assert row.status == REQUEST_FAILED
            # Failed for good: nothing should pick it up again.
            assert row.next_attempt_at is None

    async def test_the_retry_loop_only_takes_what_is_due(
        self, client, user_headers, session_factory
    ):
        """
        A request made a moment ago has already had its inline attempt, so the
        loop must not immediately spend a second one on it.
        """
        await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )

        async with session_factory() as session:
            sent = await RequestService().dispatch_pending(session)
            assert sent == 0
            row = await session.scalar(select(Request))
            assert row.attempts == 1


# ---------------------------------------------------------------------------
# Quota
# ---------------------------------------------------------------------------


class TestQuota:
    """REQUEST_DAILY_LIMIT is 3 in the test environment (see conftest)."""

    @pytest.fixture(autouse=True)
    def _fakes(self, fake_tmdb, fake_sonarr, fake_radarr):
        fake_sonarr()
        fake_radarr()
        for tmdb_id in (27205, 27206, 27207, 27208):
            fake_tmdb.get(path=f"/movie/{tmdb_id}").respond(
                json=tmdb_movie(id=tmdb_id, title=f"Film {tmdb_id}")
            )

    async def _request(self, client, headers, tmdb_id):
        return await client.post(
            "/api/requests", json={"tmdb_id": tmdb_id, "kind": "movie"}, headers=headers
        )

    async def test_the_fourth_request_of_the_day_is_refused(
        self, client, user_headers
    ):
        for tmdb_id in (27205, 27206, 27207):
            assert (await self._request(client, user_headers, tmdb_id)).status_code == 200

        response = await self._request(client, user_headers, 27208)
        assert response.status_code == 429
        assert "3 requests" in response.json()["detail"]

    async def test_admins_are_exempt(self, client, admin_headers):
        for tmdb_id in (27205, 27206, 27207, 27208):
            response = await self._request(client, admin_headers, tmdb_id)
            assert response.status_code == 200, response.text

    async def test_the_quota_is_per_user(self, client, user_headers, make_user, auth_headers):
        for tmdb_id in (27205, 27206, 27207):
            await self._request(client, user_headers, tmdb_id)

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        assert (await self._request(client, other, 27208)).status_code == 200


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------


class TestBatch:
    @pytest.fixture(autouse=True)
    def _fakes(self, fake_tmdb, fake_sonarr, fake_radarr):
        fake_sonarr()
        fake_radarr()
        for tmdb_id in (27205, 27206, 27207, 27208, 27209):
            fake_tmdb.get(path=f"/movie/{tmdb_id}").respond(
                json=tmdb_movie(id=tmdb_id, title=f"Film {tmdb_id}")
            )

    async def test_it_requests_everything_it_is_given(self, client, user_headers):
        response = await client.post(
            "/api/requests/batch",
            json={
                "titles": [
                    {"tmdb_id": 27205, "kind": "movie"},
                    {"tmdb_id": 27206, "kind": "movie"},
                ]
            },
            headers=user_headers,
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["requested"]) == 2
        assert body["skipped"] == 0
        assert body["failed"] == 0

    async def test_it_fills_the_remaining_quota_rather_than_refusing(
        self, client, user_headers
    ):
        """
        Request all is sized by somebody's list, which can easily be longer
        than a day's quota. Doing three of five beats doing none of five.
        """
        response = await client.post(
            "/api/requests/batch",
            json={
                "titles": [
                    {"tmdb_id": i, "kind": "movie"}
                    for i in (27205, 27206, 27207, 27208, 27209)
                ]
            },
            headers=user_headers,
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["requested"]) == 3
        assert body["skipped"] == 2

    async def test_an_unrequestable_title_does_not_sink_the_batch(
        self, client, user_headers, fake_tmdb
    ):
        fake_tmdb.get(path="/tv/4242").respond(
            json=tmdb_show(id=4242, external_ids={"imdb_id": "tt1"})
        )

        response = await client.post(
            "/api/requests/batch",
            json={
                "titles": [
                    {"tmdb_id": 4242, "kind": "show"},
                    {"tmdb_id": 27205, "kind": "movie"},
                ]
            },
            headers=user_headers,
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["failed"] == 1
        assert len(body["requested"]) == 1

    async def test_an_implausible_batch_is_refused(self, client, user_headers):
        response = await client.post(
            "/api/requests/batch",
            json={"titles": [{"tmdb_id": i, "kind": "movie"} for i in range(200)]},
            headers=user_headers,
        )
        assert response.status_code == 413


# ---------------------------------------------------------------------------
# What the rest of the app reads
# ---------------------------------------------------------------------------


class TestAvailabilityIntegration:
    @pytest.fixture
    def quiet_home(self, fake_tmdb):
        """
        Everything Home reads other than the rows under test.

        The faked Radarr and Sonarr libraries hold The Matrix and Breaking
        Bad, which Home hydrates for its "New on Grotto" row and hero, so
        those have to answer even when the test is about something else.
        """
        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())
        fake_tmdb.get(path="/tv/1396").respond(json=tmdb_show())
        fake_tmdb.get(path="/trending/all/week").respond(json={"results": []})
        fake_tmdb.get(path="/genre/movie/list").respond(json={"genres": []})
        fake_tmdb.get(path="/genre/tv/list").respond(json={"genres": []})
        fake_tmdb.get(path="/discover/movie").respond(json={"results": []})
        fake_tmdb.get(path="/discover/tv").respond(json={"results": []})
        return fake_tmdb

    async def test_a_pending_request_makes_a_title_read_as_requested(
        self, client, user_headers, db, fake_tmdb, fake_sonarr, fake_radarr
    ):
        """
        Rule 3 of the status order. The badge has to change the moment the
        button is pressed, not once Sonarr catches up.
        """
        fake_sonarr()
        fake_radarr(add_status=500, added={"message": "nope"})
        fake_tmdb.get(path="/movie/27205").respond(json=tmdb_movie(id=27205))

        await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )

        detail = await client.get(
            "/api/titles/27205", params={"kind": "movie"}, headers=user_headers
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["availability"]["status"] == "requested"

    async def test_your_requests_row_shows_what_you_asked_for(
        self, client, user_headers, quiet_home, fake_sonarr, fake_radarr
    ):
        fake_sonarr()
        fake_radarr()
        quiet_home.get(path="/movie/27205").respond(json=tmdb_movie(id=27205))

        await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )

        home = await client.get("/api/home", headers=user_headers)
        assert home.status_code == 200, home.text

        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert [item["tmdb_id"] for item in row["items"]] == [27205]

    async def test_another_users_requests_are_not_in_your_row(
        self,
        client,
        user_headers,
        make_user,
        auth_headers,
        quiet_home,
        fake_sonarr,
        fake_radarr,
    ):
        fake_sonarr()
        fake_radarr()
        quiet_home.get(path="/movie/27205").respond(json=tmdb_movie(id=27205))

        await client.post(
            "/api/requests",
            json={"tmdb_id": 27205, "kind": "movie"},
            headers=user_headers,
        )

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")
        home = await client.get("/api/home", headers=other)

        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert row["items"] == []

    async def test_a_title_that_arrives_closes_its_request(
        self, client, user_headers, db, fake_tmdb, fake_sonarr, fake_radarr
    ):
        """
        The state change slice 7's arrival notification will read. The Matrix
        is in the faked Radarr library with a file, so requesting it is
        immediately fulfilled.
        """
        fake_sonarr()
        fake_radarr()
        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())

        await client.post(
            "/api/requests", json={"tmdb_id": 603, "kind": "movie"}, headers=user_headers
        )
        await client.get(
            "/api/titles/603", params={"kind": "movie"}, headers=user_headers
        )

        title = await db.scalar(select(Title).where(Title.tmdb_id == 603))
        row = await db.scalar(select(Request).where(Request.title_id == title.id))
        assert row.status == "available"
        assert row.fulfilled_at is not None
