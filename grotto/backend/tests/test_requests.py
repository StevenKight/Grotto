"""
test_requests.py

POST /requests end to end, with Sonarr and Radarr faked.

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

import asyncio
import json
import re
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app import main
from app.config import get_settings
from app.db.models import (
    REQUEST_CANCELLED,
    REQUEST_FAILED,
    REQUEST_MAX_ATTEMPTS,
    REQUEST_PENDING,
    REQUEST_SENT,
    Request,
    User,
    utcnow,
)
from app.services.availability import (
    AvailabilitySnapshot,
    AvailabilityStatus,
    EpisodeAvailability,
    EpisodeStatus,
)
from app.services.library import snapshot_cache
from app.services.requests import (
    EPISODE_SEARCH_LIMIT,
    RequestQuotaError,
    RequestService,
    _has_arrived,
)
from app.services.sonarr import SHOW_PACK, namesake_patterns
from tests.conftest import (
    PACK_PROFILE,
    RADARR_URL,
    SONARR_LOOKUP,
    SONARR_URL,
    UNKNOWN_ID,
    radarr_movie,
    sonarr_episode,
    sonarr_series,
)

# A show the faked Sonarr knows about but doesn't have, so requesting it is a
# real add rather than a no-op.
GOT_TVDB = SONARR_LOOKUP["tvdbId"]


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
            "/api/requests", json={"title_id": "movie-603"}
        )
        assert response.status_code == 401
        assert not mock_requests.calls

    async def test_a_bare_number_is_refused(self, client, user_headers, mock_requests):
        """A number alone doesn't say whether it means a film or a series."""
        response = await client.post(
            "/api/requests", json={"title_id": "603"}, headers=user_headers
        )
        assert response.status_code == 422
        assert not mock_requests.calls

    @pytest.mark.parametrize(
        "asked",
        [
            {"scope": "episodes", "episodes": [[1, 1]] * 2_001},
            {"scope": "episodes", "episodes": [[1, 10**4000]]},
        ],
    )
    async def test_an_oversized_request_is_refused(self, client, user_headers, asked):
        """It would be read again each time its title is opened."""
        response = await client.post(
            "/api/requests", json={"title_id": "tv-81189", **asked}, headers=user_headers
        )
        assert response.status_code == 422

    async def test_scope_must_be_one_we_know(self, client, user_headers):
        response = await client.post(
            "/api/requests",
            json={"title_id": "movie-603", "scope": "everything"},
            headers=user_headers,
        )
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# Movies
# ---------------------------------------------------------------------------


class TestRequestingAMovie:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_radarr, fake_sonarr):
        fake_radarr()
        fake_sonarr()

    async def test_it_adds_by_tmdb_id_not_by_name(
        self, client, user_headers, mock_requests
    ):
        response = await client.post(
            "/api/requests",
            json={"title_id": "movie-27205"},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

        lookups = calls_to(mock_requests, "GET", "/movie/lookup/tmdb")
        assert lookups
        assert all(query_of(call)["tmdbId"] == ["27205"] for call in lookups)

        # The text search is never touched.
        assert not calls_to(mock_requests, "GET", "/movie/lookup")
        assert len(calls_to(mock_requests, "POST", "/movie")) == 1

    async def test_it_reports_the_new_availability(self, client, user_headers):
        response = await client.post(
            "/api/requests",
            json={"title_id": "movie-27205"},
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
            json={"title_id": "movie-27205"},
            headers=user_headers,
        )

        add = calls_to(mock_requests, "POST", "/movie")[0]
        payload = json.loads(add.request.body)
        assert payload["rootFolderPath"] == "/media/movies"
        assert payload["addOptions"]["searchForMovie"] is True

    async def test_a_movie_already_in_radarr_is_not_added_twice(
        self, client, user_headers, mock_requests
    ):
        """
        Requesting something the server already has is a normal thing to do -
        a stale card, two people at once - and must not be an error.
        """

        response = await client.post(
            "/api/requests", json={"title_id": "movie-603"}, headers=user_headers
        )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == REQUEST_SENT
        assert not calls_to(mock_requests, "POST", "/movie")


# ---------------------------------------------------------------------------
# Shows
# ---------------------------------------------------------------------------


class TestRequestingAShow:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_radarr, fake_sonarr):
        fake_radarr()
        self.sonarr = fake_sonarr

    async def test_it_adds_by_tvdb_id(self, client, user_headers, mock_requests):
        self.sonarr()

        response = await client.post(
            "/api/requests",
            json={"title_id": f"tv-{GOT_TVDB}"},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

        lookups = calls_to(mock_requests, "GET", "/series/lookup")
        # The name is only used to find other shows that have it.
        assert {query_of(call)["term"][0] for call in lookups} == {
            f"tvdb:{GOT_TVDB}",
            SONARR_LOOKUP["title"],
        }
        [add] = calls_to(mock_requests, "POST", "/series")
        assert json.loads(add.request.body)["tvdbId"] == GOT_TVDB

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
                "title_id": f"tv-{GOT_TVDB}",
                "scope": "episodes",
                "episodes": [[1, 2], [1, 3]],
            },
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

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
                "title_id": f"tv-{GOT_TVDB}",
                "scope": "episodes",
                "episodes": [[1, 1], [1, 2]],
            },
            headers=user_headers,
        )

        monitor = json.loads(
            calls_to(mock_requests, "PUT", "/episode/monitor")[0].request.body
        )
        assert monitor["episodeIds"] == [502]

    async def test_an_episode_request_adds_the_show_unmonitored(
        self, client, user_headers, mock_requests
    ):
        """
        Asking for season 2 shouldn't quietly pull all nine seasons, so the
        show goes in with monitoring off and only the episodes asked for are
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
                "title_id": f"tv-{GOT_TVDB}",
                "scope": "episodes",
                "episodes": [[2, 1], [2, 2]],
            },
            headers=user_headers,
        )

        add = json.loads(calls_to(mock_requests, "POST", "/series")[0].request.body)
        assert add["addOptions"]["monitor"] == "none"
        assert add["addOptions"]["searchForMissingEpisodes"] is False

        monitor = json.loads(
            calls_to(mock_requests, "PUT", "/episode/monitor")[0].request.body
        )
        assert sorted(monitor["episodeIds"]) == [601, 602]

    async def test_a_show_whose_episodes_are_not_read_yet_is_tried_again(
        self, client, user_headers
    ):
        """Sonarr has none for a moment after an add."""
        self.sonarr(episodes=[])
        response = await client.post(
            "/api/requests",
            json={"title_id": f"tv-{GOT_TVDB}", "scope": "episodes", "episodes": [[1, 1]]},
            headers=user_headers,
        )
        assert response.json()["status"] == REQUEST_PENDING


class TestAnimeRootFolder:
    async def test_anime_goes_to_its_own_root_folder(
        self, client, user_headers, fake_sonarr, fake_radarr, mock_requests
    ):
        fake_sonarr(lookup={**SONARR_LOOKUP, "genres": ["Anime"]})
        fake_radarr()

        response = await client.post(
            "/api/requests", json={"title_id": f"tv-{GOT_TVDB}"}, headers=user_headers
        )
        assert response.status_code == 200, response.text

        add = json.loads(calls_to(mock_requests, "POST", "/series")[0].request.body)
        assert add["rootFolderPath"] == "/media/anime"


# ---------------------------------------------------------------------------
# Failure and retries
# ---------------------------------------------------------------------------


class TestStoppedTitles:
    """In Radarr or Sonarr, but unmonitored, so nothing is looking for it."""

    @staticmethod
    def sent(mock, method, path):
        return json.loads(calls_to(mock, method, path)[0].request.body)

    async def test_a_film_is_looked_for_again(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr()
        mock = fake_radarr(
            library=[radarr_movie(5, 27205, "Inception", has_file=False, monitored=False)]
        )
        mock.add("PUT", f"{RADARR_URL}/movie/editor", json=[], status=202)
        mock.add("POST", f"{RADARR_URL}/command", json={"id": 1}, status=201)
        await client.post(
            "/api/requests", json={"title_id": "movie-27205"}, headers=user_headers
        )
        assert self.sent(mock, "PUT", "/movie/editor") == {"movieIds": [5], "monitored": True}
        assert self.sent(mock, "POST", "/command") == {"name": "MoviesSearch", "movieIds": [5]}

    @pytest.mark.parametrize("monitored", [True, False])
    async def test_a_show_is_looked_for_again(
        self, client, user_headers, fake_sonarr, fake_radarr, monitored
    ):
        fake_radarr()
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show", monitored=monitored, have=0, total=9)]
        )
        await client.post(
            "/api/requests", json={"title_id": "tv-81189"}, headers=user_headers
        )
        assert self.sent(mock, "POST", "/seasonpass") == {
            "series": [{"id": 12, "monitored": True}],
            "monitoringOptions": {"monitor": "all"},
        }
        assert self.sent(mock, "POST", "/command") == {
            "name": "MissingEpisodeSearch",
            "seriesId": 12,
        }

    @pytest.mark.parametrize("title_id", ["movie-27205", "tv-81189"])
    async def test_a_retry_searches_when_only_the_monitoring_worked(
        self, client, user_headers, fake_sonarr, fake_radarr, title_id
    ):
        """The title is monitored by then, which must not read as all done."""
        fake_sonarr(library=[sonarr_series(12, 81189, "Show", have=0, total=9)])
        mock = fake_radarr(library=[radarr_movie(5, 27205, "Inception", has_file=False)])
        mock.add("POST", f"{RADARR_URL}/command", json={"id": 1}, status=201)
        await client.post("/api/requests", json={"title_id": title_id}, headers=user_headers)
        assert len(calls_to(mock, "POST", "/command")) == 1

    async def test_a_whole_show_request_leaves_specials_watched(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_radarr()
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show", have=0, total=9)],
            episodes=[
                sonarr_episode(1, season=0, has_file=False, episode_id=900),
                sonarr_episode(2, season=0, has_file=False, episode_id=901, monitored=False),
                sonarr_episode(1, has_file=False, episode_id=1001),
            ],
        )
        await client.post("/api/requests", json={"title_id": "tv-81189"}, headers=user_headers)
        assert self.sent(mock, "PUT", "/episode/monitor") == {
            "episodeIds": [900],
            "monitored": True,
        }
        writes = [c.request.url for c in mock.calls if c.request.method != "GET"]
        assert writes.index(f"{SONARR_URL}/seasonpass") < writes.index(
            f"{SONARR_URL}/episode/monitor"
        )

    async def test_part_of_a_show_is_looked_for_without_the_rest(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_radarr()
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show", monitored=False, have=1, total=3)],
            episodes=[
                sonarr_episode(1, episode_id=501, has_file=True),
                sonarr_episode(2, episode_id=502, has_file=False, monitored=False),
                sonarr_episode(3, episode_id=503, has_file=False),
            ],
        )
        mock.add("PUT", f"{SONARR_URL}/series/editor", json=[], status=202)
        await client.post(
            "/api/requests",
            json={"title_id": "tv-81189", "scope": "episodes", "episodes": [[1, 2]]},
            headers=user_headers,
        )
        writes = [
            (c.request.url.removeprefix(SONARR_URL), json.loads(c.request.body))
            for c in mock.calls
            if c.request.method != "GET"
        ]
        assert writes == [
            ("/episode/monitor", {"episodeIds": [501, 503], "monitored": False}),
            ("/episode/monitor", {"episodeIds": [502], "monitored": True}),
            ("/series/editor", {"seriesIds": [12], "monitored": True}),
            ("/command", {"name": "EpisodeSearch", "episodeIds": [502]}),
        ]


def commands_sent(mock_requests) -> list[dict]:
    return [json.loads(c.request.body) for c in calls_to(mock_requests, "POST", "/command")]


class TestSeasonPacks:
    @pytest.fixture(autouse=True)
    async def _radarr(self, fake_radarr):
        fake_radarr()

    async def ask(self, client, headers, *episodes):
        response = await client.post(
            "/api/requests",
            json={"title_id": f"tv-{GOT_TVDB}", "scope": "episodes", "episodes": episodes},
            headers=headers,
        )
        assert response.json()["status"] == REQUEST_SENT, response.text

    async def test_only_whole_seasons_that_are_out_are_searched_as_one(
        self, client, user_headers, db, fake_sonarr
    ):
        mock = fake_sonarr(
            episodes=[
                sonarr_episode(1, season=0, episode_id=1, has_file=False),
                sonarr_episode(1, season=1, episode_id=101, has_file=False),
                sonarr_episode(2, season=1, episode_id=102, has_file=False),
                sonarr_episode(1, season=2, episode_id=201, has_file=False),
                sonarr_episode(2, season=2, episode_id=202, has_file=True),
                sonarr_episode(1, season=3, episode_id=301, has_file=False),
                sonarr_episode(2, season=3, episode_id=302, has_file=False, air_date="2999-01-01"),
                sonarr_episode(1, season=4, episode_id=401, has_file=False),
                sonarr_episode(2, season=4, episode_id=402, has_file=False),
            ]
        )
        await self.ask(
            client, user_headers,
            [0, 1], [1, 1], [1, 2], [2, 1], [2, 2], [3, 1], [3, 2], [4, 1],
        )
        assert commands_sent(mock) == [
            {"name": "SeasonSearch", "seriesId": 99, "seasonNumber": 1},
            {"name": "EpisodeSearch", "episodeIds": [1, 201, 301, 302, 401]},
        ]
        assert (await db.scalar(select(Request))).episode_search_at is not None

    async def test_single_episodes_are_not_followed_up(
        self, client, user_headers, db, fake_sonarr
    ):
        fake_sonarr(
            episodes=[
                sonarr_episode(1, episode_id=101, has_file=False),
                sonarr_episode(2, episode_id=102, has_file=False),
            ]
        )
        await self.ask(client, user_headers, [1, 1])
        assert (await db.scalar(select(Request))).episode_search_at is None

    @staticmethod
    async def searched(db, make_user, **fields) -> Request:
        """A request whose season search is due a follow-up."""
        user = await make_user()
        request = Request(
            **{
                "user_id": user.id,
                "namespace": "tv",
                "external_id": 81189,
                "title": "Show",
                "kind": "show",
                "status": REQUEST_SENT,
                "dispatched_at": utcnow(),
                "episode_search_at": utcnow(),
                **fields,
            }
        )
        db.add(request)
        await db.commit()
        return request

    @pytest.mark.parametrize(
        "fields,expected",
        [
            # A show reads as available from its first episode.
            ({"status": "available"}, [103, 201]),
            # Season 2 wasn't asked for in full, so its episode had its own search.
            ({"scope": "episodes", "episodes": [[1, 1], [1, 2], [1, 3], [2, 1]]}, [103]),
        ],
    )
    async def test_what_a_season_search_missed_is_searched_for_once(
        self, db, make_user, fake_sonarr, fields, expected
    ):
        request = await self.searched(db, make_user, **fields)
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show")],
            queue=[{"seriesId": 12, "episodeId": 102, "status": "downloading"}],
            episodes=[
                sonarr_episode(1, episode_id=101),
                sonarr_episode(2, episode_id=102, has_file=False),
                sonarr_episode(3, episode_id=103, has_file=False),
                sonarr_episode(1, season=2, episode_id=201, has_file=False),
                sonarr_episode(2, season=2, episode_id=202, has_file=False, monitored=False),
                sonarr_episode(3, season=2, episode_id=203, has_file=False, air_date="2999-01-01"),
            ],
            commands=[
                {"name": "SeasonSearch", "status": "completed", "body": {"seriesId": 12}},
                {"name": "SeasonSearch", "status": "started", "body": {"seriesId": 13}},
            ],
        )
        await RequestService().search_missed_episodes(db)
        await RequestService().search_missed_episodes(db)
        assert commands_sent(mock) == [{"name": "EpisodeSearch", "episodeIds": expected}]
        assert request.episode_search_at is None

    async def test_the_background_job_does_it(
        self, db, session_factory, monkeypatch, make_user, fake_sonarr
    ):
        await self.searched(db, make_user)
        monkeypatch.setattr(main, "AsyncSessionLocal", session_factory)
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show")],
            episodes=[sonarr_episode(1, episode_id=101, has_file=False)],
        )
        await main.dispatch_requests_pass()
        assert commands_sent(mock) == [{"name": "EpisodeSearch", "episodeIds": [101]}]

    async def test_it_waits_for_a_new_shows_episodes(self, db, make_user, fake_sonarr):
        request = await self.searched(db, make_user)
        fake_sonarr(library=[sonarr_series(12, 81189, "Show")], episodes=[])
        await RequestService().search_missed_episodes(db)
        assert request.episode_search_at > utcnow()

    async def test_it_gives_up_on_a_show_without_episodes(self, db, make_user, fake_sonarr):
        request = await self.searched(
            db, make_user, dispatched_at=utcnow() - timedelta(days=2)
        )
        fake_sonarr(library=[sonarr_series(12, 81189, "Show")], episodes=[])
        await RequestService().search_missed_episodes(db)
        assert request.episode_search_at is None

    async def test_a_very_long_show_does_not_tie_sonarr_up(self, db, make_user, fake_sonarr):
        await self.searched(db, make_user)
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show")],
            episodes=[
                sonarr_episode(n, has_file=False) for n in range(1, EPISODE_SEARCH_LIMIT + 50)
            ],
        )
        await RequestService().search_missed_episodes(db)
        [command] = commands_sent(mock)
        assert len(command["episodeIds"]) == EPISODE_SEARCH_LIMIT

    async def test_it_waits_for_the_season_search_to_finish(self, db, make_user, fake_sonarr):
        request = await self.searched(db, make_user)
        mock = fake_sonarr(
            library=[sonarr_series(12, 81189, "Show")],
            episodes=[sonarr_episode(1, episode_id=101, has_file=False)],
            commands=[
                {"name": "MissingEpisodeSearch", "status": "started", "body": {"seriesId": 12}}
            ],
        )
        await RequestService().search_missed_episodes(db)
        assert commands_sent(mock) == []
        assert request.episode_search_at > utcnow()

    async def test_it_tries_again_when_sonarr_is_down(self, db, make_user, mock_requests):
        request = await self.searched(db, make_user)
        await RequestService().search_missed_episodes(db)
        assert request.episode_search_at > utcnow()

    async def test_full_show_packs_are_refused(self, client, user_headers, fake_sonarr):
        mock = fake_sonarr(profiles=[])
        await client.post(
            "/api/requests", json={"title_id": f"tv-{GOT_TVDB}"}, headers=user_headers
        )
        writes = [c.request.url for c in mock.calls if c.request.method == "POST"]
        assert writes == [f"{SONARR_URL}/releaseprofile", f"{SONARR_URL}/series"]


def is_refused(name: str, patterns: list[str]) -> bool:
    """What Sonarr does with a release profile's /pattern/i terms."""
    return any(
        re.search(p.removeprefix("/").removesuffix("/i"), name, re.IGNORECASE) for p in patterns
    )


CARTOON = {
    "tvdbId": 74852,
    "title": "Avatar: The Last Airbender",
    "year": 2005,
    "status": "ended",
    "lastAired": "2008-07-19T00:00:00Z",
    "network": "Nickelodeon",
}
LIVE_ACTION = {
    "tvdbId": 385925,
    "title": "Avatar: The Last Airbender (2024)",
    "year": 2024,
    "status": "continuing",
    "lastAired": "2026-06-25T00:00:00Z",
    "network": "Netflix",
}
GALACTICA_1978 = {
    "tvdbId": 71173,
    "title": "Battlestar Galactica",
    "year": 1978,
    "status": "ended",
    "lastAired": "1979-04-29T00:00:00Z",
    "network": "ABC (US)",
}
GALACTICA_2003 = {
    "tvdbId": 73545,
    "title": "Battlestar Galactica (2003)",
    "year": 2005,
    "status": "ended",
    "lastAired": "2009-03-20T00:00:00Z",
    "network": "SYFY",
}


@pytest.mark.parametrize(
    "show,namesake,name,refused",
    [
        (CARTOON, LIVE_ACTION, "Avatar The Last Airbender S01 S01 2024 1080p NF WEBRip", True),
        (CARTOON, LIVE_ACTION, "Avatar.The.Last.Airbender.S03.2027.1080p.WEB", True),
        (CARTOON, LIVE_ACTION, "Avatar_The_Last_Airbender_S01_2024_1080p", True),
        (CARTOON, LIVE_ACTION, "Avatar.The.Last.Airbender.S01.COMPLETE.1080p.NF.WEB-DL", True),
        (CARTOON, LIVE_ACTION, "Avatar The Last Airbender (2005-2008) S01 1080p BluRay", False),
        (CARTOON, LIVE_ACTION, "Avatar The Last Airbender S03E02 1920x1080 BluRay x264-OFT", False),
        (CARTOON, LIVE_ACTION, "Avatar_The_Last_Airbender_S01_1080p_NF_WEB", True),
        (CARTOON, LIVE_ACTION, "Avatar The Last Airbender (2005) S01 1080p NF WEB-DL", False),
        (LIVE_ACTION, CARTOON, "Avatar The Last Airbender 2024 S02 2026 1080p NF WEB-DL", False),
        (LIVE_ACTION, CARTOON, "Avatar The Last Airbender 2005 S01 1080p BluRay", True),
        (CARTOON, LIVE_ACTION, "Avatar The Last Airbender S01 (1920 x 1080)", False),
        (GALACTICA_2003, GALACTICA_1978, "Battlestar Galactica 2003 S01 1080p", False),
        (GALACTICA_2003, GALACTICA_1978, "Battlestar Galactica 1978 S01 1080p", True),
        (GALACTICA_1978, GALACTICA_2003, "Battlestar Galactica S01 2004 1080p", True),
    ],
)
def test_a_namesakes_releases_are_told_apart(show, namesake, name, refused):
    assert is_refused(name, namesake_patterns(show, [namesake])) is refused


class TestNamesakes:
    @pytest.fixture(autouse=True)
    async def _radarr(self, fake_radarr):
        fake_radarr()

    @staticmethod
    async def writes(client, headers, mock, show) -> list[tuple[str, dict]]:
        await client.post(
            "/api/requests", json={"title_id": f"tv-{show['tvdbId']}"}, headers=headers
        )
        return [
            (c.request.url.removeprefix(SONARR_URL), json.loads(c.request.body))
            for c in mock.calls
            if c.request.method != "GET"
        ]

    async def test_the_rule_is_on_the_show_before_it_is_searched_for(
        self, client, user_headers, fake_sonarr
    ):
        mock = fake_sonarr(lookup=CARTOON, search=[CARTOON, LIVE_ACTION])
        tag, profile, add = await self.writes(client, user_headers, mock, CARTOON)
        assert tag == ("/tag", {"label": "grotto-74852"})
        assert profile[0] == "/releaseprofile"
        assert profile[1]["tags"] == [4]
        assert profile[1]["ignored"] == namesake_patterns(CARTOON, [LIVE_ACTION])
        assert add[0] == "/series"
        assert add[1]["tags"] == [4]

    async def test_a_show_nobody_shares_a_name_with_gets_no_rule(
        self, client, user_headers, fake_sonarr
    ):
        korra = {**CARTOON, "tvdbId": 251085, "title": "The Legend of Korra"}
        mock = fake_sonarr(lookup=CARTOON, search=[CARTOON, korra])
        [add] = await self.writes(client, user_headers, mock, CARTOON)
        assert add[0] == "/series"
        assert "tags" not in add[1]

    async def test_a_show_with_nothing_to_tell_it_apart_by_is_still_added(
        self, client, user_headers, fake_sonarr
    ):
        """Sonarr refuses a rule with nothing in it."""
        announced = {**CARTOON, "year": 0, "status": "upcoming", "lastAired": None}
        namesake = {**GALACTICA_1978, "title": CARTOON["title"]}
        mock = fake_sonarr(lookup=announced, search=[announced, namesake])
        [add] = await self.writes(client, user_headers, mock, announced)
        assert add[0] == "/series"

    async def test_a_show_already_in_sonarr_is_given_the_rule(
        self, client, user_headers, fake_sonarr
    ):
        mock = fake_sonarr(
            library=[{**CARTOON, "id": 5, "monitored": True, "tags": [1]}],
            search=[CARTOON, LIVE_ACTION],
        )
        mock.add("PUT", f"{SONARR_URL}/series/editor", json=[], status=202)
        writes = await self.writes(client, user_headers, mock, CARTOON)
        assert [path for path, _ in writes] == [
            "/tag", "/releaseprofile", "/series/editor", "/seasonpass", "/command",
        ]
        assert writes[2][1] == {"seriesIds": [5], "tags": [4], "applyTags": "add"}

    async def test_a_rule_already_there_is_reused(self, client, user_headers, fake_sonarr):
        mock = fake_sonarr(
            library=[{**CARTOON, "id": 5, "monitored": True, "tags": [9]}],
            search=[CARTOON, LIVE_ACTION],
            tags=[{"id": 9, "label": "grotto-74852"}],
            profiles=[PACK_PROFILE, self.rule(namesake_patterns(CARTOON, [LIVE_ACTION]))],
        )
        writes = await self.writes(client, user_headers, mock, CARTOON)
        assert [path for path, _ in writes] == ["/seasonpass", "/command"]

    @staticmethod
    def rule(ignored: list[str]) -> dict:
        name = "Grotto: only Avatar: The Last Airbender (74852)"
        return {"id": 7, "name": name, "enabled": False, "ignored": ignored, "tags": [9]}

    async def test_an_outdated_rule_is_brought_up_to_date(
        self, client, user_headers, fake_sonarr
    ):
        mock = fake_sonarr(
            library=[{**CARTOON, "id": 5, "monitored": True, "tags": [9]}],
            search=[CARTOON, LIVE_ACTION],
            tags=[{"id": 9, "label": "grotto-74852"}],
            profiles=[PACK_PROFILE, self.rule(["old"])],
        )
        mock.add("PUT", f"{SONARR_URL}/releaseprofile/7", json={}, status=202)
        update, *_ = await self.writes(client, user_headers, mock, CARTOON)
        assert update == (
            "/releaseprofile/7",
            self.rule(namesake_patterns(CARTOON, [LIVE_ACTION])),
        )

    @pytest.mark.parametrize("tags,searches", [([9], 1), ([], 0)])
    async def test_only_a_show_with_its_rule_is_searched_for_without_the_lookup(
        self, client, user_headers, fake_sonarr, tags, searches
    ):
        mock = fake_sonarr(
            library=[{**CARTOON, "id": 5, "monitored": True, "tags": tags}],
            tags=[{"id": 9, "label": "grotto-74852"}],
        )
        mock.remove("GET", f"{SONARR_URL}/series/lookup")
        mock.add("GET", f"{SONARR_URL}/series/lookup", json={}, status=503)
        await self.writes(client, user_headers, mock, CARTOON)
        assert len(commands_sent(mock)) == searches

    async def test_nothing_is_searched_for_without_the_rule(
        self, client, user_headers, db, fake_sonarr
    ):
        mock = fake_sonarr(lookup=CARTOON, search=[CARTOON, LIVE_ACTION])
        mock.replace("POST", f"{SONARR_URL}/releaseprofile", json={}, status=500)
        await self.writes(client, user_headers, mock, CARTOON)
        assert calls_to(mock, "POST", "/series") == []
        assert (await db.scalar(select(Request))).status == REQUEST_PENDING


@pytest.mark.parametrize(
    "name,refused",
    [
        ("Avatar: The Last Airbender - S01 to S03 - 1080p - BR 5.1 X264-RG", True),
        ("Show.S01-S03.1080p.BluRay", True),
        ("Show S01+S02 720p", True),
        ("Show.S01.S02.S03.1080p", True),
        ("Show_S01_to_S03_1080p", True),
        ("Show Season 1 to Season 3 1080p", True),
        ("Show Season 1 & Season 2 1080p", True),
        ("Show Season 1 to 3 1080p", True),
        ("Show S01 to 03 1080p", True),
        ("Show Season 1 & 2 1080p", True),
        ("Show S01 and 02 1080p", True),
        ("Show S1 S10 1080p", True),
        ("Show S2 (S02) 1080p", False),
        ("Show Season 2 (S02) 1080p", False),
        ("Show Season 2 - 05 [1080p]", False),
        ("Show Season 10 1080p", False),
        ("Avatar The Last Airbender S01 S01 2024 1080p NF WEBRip", False),
        ("Avatar.The.Last.Airbender.S01.COMPLETE.1080p.NF.WEB-DL.DDP5.1", False),
        ("[Group] Show S2 - 05 [1080p]", False),
        ("Show.S01E01.S02E01.1080p", False),
    ],
)
def test_what_counts_as_a_full_show_pack(name, refused):
    assert is_refused(name, [SHOW_PACK]) is refused


@pytest.mark.parametrize("here,status", [(False, "sent"), (True, "available")])
async def test_part_of_a_show_arrives_when_that_part_is_here(
    client, user_headers, db, fake_sonarr, fake_radarr, here, status
):
    fake_radarr()
    fake_sonarr(
        library=[sonarr_series(12, 81189, "Show", have=1, total=3)],
        episodes=[
            sonarr_episode(1, episode_id=501),
            sonarr_episode(2, episode_id=502, has_file=here),
            sonarr_episode(3, episode_id=503, has_file=False, air_date="2999-01-01"),
        ],
    )
    await client.post(
        "/api/requests",
        json={"title_id": "tv-81189", "scope": "episodes", "episodes": [[1, 2]]},
        headers=user_headers,
    )
    assert (await client.get("/api/home", headers=user_headers)).status_code == 200
    assert (await db.scalar(select(Request))).status == status


def test_a_long_request_is_checked_quickly():
    request = Request(scope="episodes", episodes=[[2, n] for n in range(20_000)])
    snapshot = AvailabilitySnapshot(
        AvailabilityStatus.PARTIAL,
        episodes=[
            EpisodeAvailability(1, n, False, None, True, EpisodeStatus.MISSING, None)
            for n in range(5_000)
        ],
    )
    start = time.perf_counter()
    _has_arrived(request, snapshot)
    assert time.perf_counter() - start < 0.5  # Seconds, if it scans the list each time.


async def test_a_request_is_dated_after_it_was_sent(
    client, user_headers, db, fake_sonarr, fake_radarr, monkeypatch
):
    """Or a library copy read during a slow send could cancel it."""
    fake_sonarr()
    fake_radarr()
    done = []
    monkeypatch.setattr(
        RequestService, "_send", lambda *_: (time.sleep(0.05), done.append(utcnow()))
    )
    await client.post("/api/requests", json={"title_id": "movie-27205"}, headers=user_headers)
    row = await db.scalar(select(Request))
    assert row.dispatched_at.replace(tzinfo=None) >= done[0].replace(tzinfo=None)


async def test_a_failed_request_closes_when_the_title_arrives(
    client, user_headers, db, fake_sonarr, fake_radarr
):
    fake_sonarr()
    fake_radarr(add_status=500, added={"message": "no root folder"})
    await client.post("/api/requests", json={"title_id": "movie-27205"}, headers=user_headers)
    row = await db.scalar(select(Request))
    row.status = REQUEST_FAILED
    await db.commit()

    here = AvailabilitySnapshot(AvailabilityStatus.READY)
    await RequestService.mark_available(db, {("movie", 27205): here})
    assert row.status == "available"


async def test_a_waiting_request_is_not_closed_by_a_partial_show(
    client, user_headers, session_factory, fake_sonarr, fake_radarr
):
    """Home settles requests, and a show with some episodes is on the server."""
    fake_radarr()
    mock = fake_sonarr(
        library=[sonarr_series(12, 81189, "Show", have=1, total=2)],
        episodes=[sonarr_episode(1), sonarr_episode(2, episode_id=502, has_file=False)],
    )
    mock.replace("PUT", f"{SONARR_URL}/episode/monitor", status=500)
    asked = {"title_id": "tv-81189", "scope": "episodes", "episodes": [[1, 2]]}
    response = await client.post("/api/requests", json=asked, headers=user_headers)
    assert response.json()["status"] == REQUEST_PENDING

    await client.get("/api/home", headers=user_headers)

    mock.replace("PUT", f"{SONARR_URL}/episode/monitor", status=202)
    async with session_factory() as session:
        row = await session.scalar(select(Request))
        assert row.status == REQUEST_PENDING
        row.next_attempt_at = utcnow()
        await session.commit()
        assert await RequestService().dispatch_pending(session) == 1


class TestDispatchFailure:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_sonarr, fake_radarr):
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
            json={"title_id": "movie-27205"},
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
            json={"title_id": "movie-27205"},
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
            json={"title_id": "movie-27205"},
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
    async def _fakes(self, fake_sonarr, fake_radarr):
        fake_sonarr()
        fake_radarr()

    async def _request(self, client, headers, tmdb_id):
        return await client.post(
            "/api/requests", json={"title_id": f"movie-{tmdb_id}"}, headers=headers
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


    async def test_requests_sent_together_cannot_beat_it(
        self, monkeypatch, postgres_sessions
    ):
        """On Postgres, because SQLite in memory has only one connection."""
        monkeypatch.setattr(RequestService, "_send", lambda *_: time.sleep(0.2))
        async def ask(user, tmdb_id):
            async with postgres_sessions() as session:
                await RequestService().create(session, user, ("movie", tmdb_id))

        async with postgres_sessions() as session:
            user = User(email="a@b.c", username="a", hashed_password="x")
            session.add(user)
            await session.commit()
        answers = await asyncio.gather(
            *(ask(user, 27205 + n % 4) for n in range(10)), return_exceptions=True
        )
        assert answers.count(None) == 3
        assert sum(isinstance(a, RequestQuotaError) for a in answers) == 7


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------


class TestBatch:
    @pytest.fixture(autouse=True)
    async def _fakes(self, fake_sonarr, fake_radarr):
        fake_sonarr()
        fake_radarr()

    async def test_it_requests_everything_it_is_given(self, client, user_headers):
        response = await client.post(
            "/api/requests/batch",
            json={
                "titles": [
                    {"title_id": "movie-27205"},
                    {"title_id": "movie-27206"},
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
                    {"title_id": f"movie-{i}"}
                    for i in (27205, 27206, 27207, 27208, 27209)
                ]
            },
            headers=user_headers,
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["requested"]) == 3
        assert body["skipped"] == 2

    async def test_an_unknown_title_does_not_sink_the_batch(
        self, client, user_headers
    ):
        response = await client.post(
            "/api/requests/batch",
            json={
                "titles": [
                    {"title_id": f"tv-{UNKNOWN_ID}"},
                    {"title_id": "movie-27205"},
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
            json={"titles": [{"title_id": f"movie-{i}"} for i in range(1, 201)]},
            headers=user_headers,
        )
        assert response.status_code == 413


# ---------------------------------------------------------------------------
# What the rest of the app reads
# ---------------------------------------------------------------------------


class TestAvailabilityIntegration:
    async def test_a_pending_request_makes_a_title_read_as_requested(
        self, client, user_headers, db, fake_sonarr, fake_radarr
    ):
        """
        Rule 3 of the status order. The badge has to change the moment the
        button is pressed, not once Sonarr catches up.
        """
        fake_sonarr()
        fake_radarr(add_status=500, added={"message": "nope"})

        await client.post(
            "/api/requests",
            json={"title_id": "movie-27205"},
            headers=user_headers,
        )

        detail = await client.get(
            "/api/titles/movie-27205", headers=user_headers
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["availability"]["status"] == "requested"

    async def test_your_requests_row_shows_what_you_asked_for(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr()
        fake_radarr()

        await client.post(
            "/api/requests",
            json={"title_id": "movie-27205"},
            headers=user_headers,
        )

        home = await client.get("/api/home", headers=user_headers)
        assert home.status_code == 200, home.text

        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert [item["title_id"] for item in row["items"]] == ["movie-27205"]

    async def test_another_users_requests_are_not_in_your_row(
        self,
        client,
        user_headers,
        make_user,
        auth_headers,
        fake_sonarr,
        fake_radarr,
    ):
        fake_sonarr()
        fake_radarr()

        await client.post(
            "/api/requests",
            json={"title_id": "movie-27205"},
            headers=user_headers,
        )

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")
        home = await client.get("/api/home", headers=other)

        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert row["items"] == []

    async def test_a_title_that_arrives_closes_its_request(
        self, client, user_headers, db, fake_sonarr, fake_radarr
    ):
        """
        The state change slice 7's arrival notification will read. The Matrix
        is in the faked Radarr library with a file, so requesting it is
        immediately fulfilled.
        """
        fake_sonarr()
        fake_radarr()

        await client.post(
            "/api/requests", json={"title_id": "movie-603"}, headers=user_headers
        )
        await client.get(
            "/api/titles/movie-603", headers=user_headers
        )

        row = await db.scalar(select(Request).where(Request.external_id == 603))
        assert row.status == "available"
        assert row.fulfilled_at is not None


# ---------------------------------------------------------------------------
# Leaving "Your requests"
# ---------------------------------------------------------------------------


GRACE = get_settings().REQUEST_CANCELLED_AFTER_SECONDS


class TestRequestsThatGoAway:
    """
    The other way out of "Your requests": the title left the server.

    Arriving used to be the only one, so a title removed from Radarr or
    Sonarr - or unmonitored, so nothing was looking for it any more - left its
    request open and sitting in that row for good.

    The faked Radarr library holds The Matrix and nothing else, so 27205 is a
    title it accepts an add for and then doesn't have, which is exactly the
    shape of a removal.
    """

    async def ask(self, client, headers):
        response = await client.post(
            "/api/requests", json={"title_id": "movie-27205"}, headers=headers
        )
        assert response.status_code == 200, response.text

    async def age_the_dispatch(self, db, seconds: float) -> Request:
        """Move the request's dispatch into the past."""
        request = await db.scalar(select(Request))
        request.dispatched_at = utcnow() - timedelta(seconds=seconds)
        await db.commit()
        return request

    async def test_a_title_no_longer_in_radarr_cancels_the_request(
        self, client, db, user_headers, fake_radarr, fake_sonarr
    ):
        fake_radarr()
        fake_sonarr()
        await self.ask(client, user_headers)
        request = await self.age_the_dispatch(db, GRACE + 60)
        snapshot_cache.clear()

        # Opening the title is a per-title read, which is authoritative.
        await client.get(
            "/api/titles/movie-27205", headers=user_headers
        )

        await db.refresh(request)
        assert request.status == REQUEST_CANCELLED
        assert request.fulfilled_at is None

    async def test_a_cancelled_request_leaves_your_requests(
        self, client, db, user_headers, fake_radarr, fake_sonarr
    ):
        """The row this whole state exists for."""
        fake_radarr()
        fake_sonarr()
        await self.ask(client, user_headers)

        home = await client.get("/api/home", headers=user_headers)
        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert [item["title_id"] for item in row["items"]] == ["movie-27205"]

        await self.age_the_dispatch(db, GRACE + 60)
        snapshot_cache.clear()
        await client.get(
            "/api/titles/movie-27205", headers=user_headers
        )

        home = await client.get("/api/home", headers=user_headers)
        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert row["items"] == []

    async def test_a_request_dispatched_a_moment_ago_is_left_alone(
        self, client, db, user_headers, fake_radarr, fake_sonarr
    ):
        """
        A title can legitimately be absent from the library for a beat after
        the add that put it there, so a fresh dispatch is not judged.
        """
        fake_radarr()
        fake_sonarr()
        await self.ask(client, user_headers)
        request = await self.age_the_dispatch(db, 5)
        snapshot_cache.clear()

        await client.get(
            "/api/titles/movie-27205", headers=user_headers
        )

        await db.refresh(request)
        assert request.status == REQUEST_SENT

    async def test_an_unreachable_radarr_cancels_nothing(
        self, client, db, user_headers, fake_radarr, fake_sonarr, mock_requests
    ):
        """
        "We asked and it isn't there" and "we couldn't ask" are not the same
        fact. Closing everybody's requests out because Radarr was restarting
        would be a spectacular way to lose them.
        """
        fake_radarr()
        fake_sonarr()
        await self.ask(client, user_headers)
        request = await self.age_the_dispatch(db, GRACE + 60)
        snapshot_cache.clear()

        # Radarr stops answering: every registered response is dropped, so the
        # next call raises rather than reporting an empty library.
        mock_requests.reset()
        await client.get(
            "/api/titles/movie-27205", headers=user_headers
        )

        await db.refresh(request)
        assert request.status == REQUEST_SENT

    async def test_a_pending_request_is_never_cancelled(
        self, client, db, user_headers, fake_radarr, fake_sonarr
    ):
        """
        Nothing has been sent anywhere yet, so there is nothing on the server
        to have been removed. The dispatch loop owns this one until it goes
        through or runs out of attempts.
        """
        fake_sonarr()
        fake_radarr(add_status=500, added={"message": "nope"})
        await self.ask(client, user_headers)

        request = await db.scalar(select(Request))
        assert request.status == REQUEST_PENDING
        assert request.dispatched_at is None

        snapshot_cache.clear()

        await client.get(
            "/api/titles/movie-27205", headers=user_headers
        )

        await db.refresh(request)
        assert request.status == REQUEST_PENDING

    async def test_your_requests_sweeps_a_title_already_written_off(
        self, client, db, user_headers, fake_radarr, fake_sonarr
    ):
        """
        Opening a title settles its request, but nobody may ever open it, and
        then the request would sit in the row forever.

        The row itself checks, which is the one place guaranteed to see
        every open request.
        """
        fake_radarr()
        fake_sonarr()
        await self.ask(client, user_headers)

        # Radarr accepted the add and no longer has the title.
        request = await db.scalar(select(Request))
        request.dispatched_at = utcnow() - timedelta(seconds=GRACE + 60)
        await db.commit()

        home = await client.get("/api/home", headers=user_headers)
        assert home.status_code == 200, home.text
        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert row["items"] == []

        await db.refresh(request)
        assert request.status == REQUEST_CANCELLED

    async def test_a_show_left_unmonitored_in_sonarr_is_cancelled(
        self, client, db, user_headers, fake_radarr, fake_sonarr
    ):
        """
        Stopping a show in Sonarr without deleting it.

        The series is still in the library, so it is found - but with no files
        and nothing looking for them, which is rule 8 rather than rule 7. That
        reads as missing, and a missing title nobody is searching for is one
        whose request has been undone, not one still on its way.
        """
        fake_radarr()
        fake_sonarr()

        response = await client.post(
            "/api/requests",
            json={"title_id": f"tv-{GOT_TVDB}"},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text

        # Sonarr now reports it present, unmonitored, and empty.
        snapshot_cache.clear()
        mock = fake_sonarr(
            library=[
                sonarr_series(
                    99, GOT_TVDB, SONARR_LOOKUP["title"], monitored=False, have=0, total=10
                )
            ]
        )
        assert mock is not None

        request = await db.scalar(select(Request))
        request.dispatched_at = utcnow() - timedelta(seconds=GRACE + 60)
        await db.commit()

        home = await client.get("/api/home", headers=user_headers)
        assert home.status_code == 200, home.text
        row = next(r for r in home.json()["rows"] if r["id"] == "requests")
        assert row["items"] == []

        await db.refresh(request)
        assert request.status == REQUEST_CANCELLED

    async def test_a_reading_older_than_the_request_is_not_believed(self, db, make_user):
        """
        A shared library snapshot can be minutes old - old enough to predate
        the add that put the title there. Age is passed in rather than assumed
        so the sweep can use one without cancelling what it can't know about.
        """
        user = await make_user()
        key = ("movie", 27205)
        request = Request(
            user_id=user.id,
            namespace=key[0],
            external_id=key[1],
            title="Inception",
            kind="movie",
            status=REQUEST_SENT,
            dispatched_at=utcnow() - timedelta(seconds=GRACE + 60),
        )
        db.add(request)
        await db.commit()

        # Evidence older than the dispatch: it knows nothing about this add.
        await RequestService.mark_cancelled(
            db, {key}, evidence_age_seconds=GRACE + 600
        )
        await db.refresh(request)
        assert request.status == REQUEST_SENT

        # The same evidence, taken now.
        await RequestService.mark_cancelled(db, {key}, evidence_age_seconds=0)
        await db.refresh(request)
        assert request.status == REQUEST_CANCELLED



async def test_request_all_reads_each_library_once(
    client, admin_headers, fake_sonarr, fake_radarr, mock_requests
):
    fake_sonarr(library=[])
    fake_radarr(library=[])
    titles = [{"title_id": f"movie-{n}"} for n in range(1, 6)]
    response = await client.post(
        "/api/requests/batch", json={"titles": titles}, headers=admin_headers
    )
    assert len(response.json()["requested"]) == 5

    reads = [c.request for c in mock_requests.calls if c.request.method == "GET"]
    whole = [r.url for r in reads if r.url.endswith(("/movie", "/series"))]
    assert len(whole) == 2
