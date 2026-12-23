"""
test_indexer_check.py

Whether the indexers have a title: the queue, how long each answer is believed,
and what may say a title isn't there.
"""

from datetime import timedelta

import pytest

from app.config import get_settings
from app.db.models import utcnow
from app.services import indexer_check, known_titles
from app.services.indexer_check import checks
from app.services.library import Title
from app.services.prowlarr import ProwlarrClient
from tests.conftest import (
    PROWLARR_URL,
    SHOKO_URL,
    radarr_movie,
    release,
)


def movie(number: int, title: str, **fields) -> Title:
    return Title(
        namespace="movie", external_id=number, kind="movie", title=title, year=2020, **fields
    )


@pytest.fixture
def searches(monkeypatch):
    """Every indexer search made, in order, answering with `searches.found`."""

    class Searches(list):
        found: dict[str, list[dict]] = {}

    made = Searches()

    def search(self, term, categories, limit, offset=0):
        made.append(term)
        return made.found.get(term, [])

    monkeypatch.setattr(ProwlarrClient, "search", search)
    return made


async def finish() -> None:
    await checks.worker


class TestQueue:
    async def test_the_open_title_then_the_term_then_the_screen(self, searches):
        titles = [movie(1, "One"), movie(2, "Two"), movie(3, "Three")]
        states = await checks.ask(titles, term="some term", opened=("movie", 3))
        assert set(states.values()) == {"checking"}
        await finish()
        assert searches == ["Three", "some term", "One", "Two"]

    async def test_two_viewers_share_one_check(self, searches):
        await checks.ask([movie(1, "One")])
        await checks.ask([movie(1, "One")])
        await finish()
        assert searches == ["One"]

    async def test_a_title_nobody_asks_about_leaves(self, searches, monkeypatch):
        await checks.ask([movie(1, "One")])
        monkeypatch.setattr(indexer_check, "ABANDONED_SECONDS", -1)
        await finish()
        assert searches == []
        assert (await checks.states([("movie", 1)]))[("movie", 1)] == "unknown"


class TestAnswers:
    async def state(self, title: Title) -> str:
        return (await checks.states([title.key]))[title.key]

    async def test_found_and_not_found_each_expire(self, searches, monkeypatch):
        here, gone = movie(1, "Here"), movie(2, "Gone")
        searches.found["Here"] = [release("Here.2020.1080p")]
        await checks.ask([here, gone])
        await finish()
        assert [await self.state(t) for t in (here, gone)] == ["available", "not_found"]

        later = utcnow() + timedelta(hours=7)
        monkeypatch.setattr(indexer_check, "utcnow", lambda: later)
        assert [await self.state(t) for t in (here, gone)] == ["available", "unknown"]
        later += timedelta(hours=18)
        assert await self.state(here) == "unknown"

    async def test_the_newer_of_the_two_dates_wins(self, client, searches):
        title = movie(1, "One")
        await known_titles.save([title])
        now = utcnow()
        await known_titles.mark(title.key, seen=True, at=now - timedelta(hours=2))
        await known_titles.mark(title.key, seen=False, at=now - timedelta(hours=1))
        assert await self.state(title) == "not_found"
        # Any search that turns it up says otherwise.
        await known_titles.note_releases(
            [indexer_check.release_name(release("One.2020.1080p"))]
        )
        assert await self.state(title) == "available"

    async def test_a_term_search_never_says_a_title_is_missing(self, client, searches):
        found, other = movie(1, "Matrix"), movie(2, "Matrix Two")
        await known_titles.save([found, other])
        searches.found["matrix"] = [release("Matrix.2020.1080p")]
        await checks._search_term("matrix")
        assert await self.state(found) == "available"
        assert await self.state(other) == "unknown"

    async def test_prowlarr_down_is_unknown(self, mock_requests):
        mock_requests.add("GET", f"{PROWLARR_URL}/search", status=500)
        titles = [movie(1, "One"), movie(2, "Two")]
        await checks.ask(titles)
        await finish()
        assert [await self.state(t) for t in titles] == ["unknown", "unknown"]
        # And isn't asked again at once, or a page would say "checking" forever.
        assert set((await checks.ask(titles)).values()) == {"unknown"}
        assert len(mock_requests.calls) == 1

    async def test_an_anime_is_tried_under_its_other_names(
        self, searches, mock_requests, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "SHOKO_API_KEY", "test-shoko-key")
        names = [
            {"Name": "Solo Leveling", "Language": "en", "Type": "Official"},
            {"Name": "Ore dake Level Up na Ken", "Language": "x-jat", "Type": "Main"},
        ]
        mock_requests.add(
            "GET", f"{SHOKO_URL}/Series/AniDB/Search", json={"List": [{"Titles": names}]}
        )
        title = Title(namespace="tv", external_id=9, kind="anime", title="Solo Leveling")
        searches.found["Ore dake Level Up na Ken"] = [
            release("[Group] Ore dake Level Up na Ken - 05 (1080p)", category=5070)
        ]
        await checks.ask([title])
        await finish()
        assert searches == ["Solo Leveling", "Ore dake Level Up na Ken"]
        assert await self.state(title) == "available"


class TestEndpoint:
    async def post(self, client, headers, *ids: str, **fields):
        body = {"titles": [{"title_id": i} for i in ids], **fields}
        return await client.post("/api/titles/indexer-check", json=body, headers=headers)

    async def test_it_checks_what_the_server_has_not_got(
        self, client, user_headers, fake_radarr, fake_sonarr, searches
    ):
        fake_sonarr(library=[])
        fake_radarr(library=[radarr_movie(1, 603, "The Matrix")])
        response = await self.post(client, user_headers, "movie-603", "movie-5")
        assert [i["state"] for i in response.json()["items"]] == ["unknown", "checking"]
        await finish()
        assert searches == ["Inception"]
        response = await self.post(client, user_headers, "movie-5")
        assert response.json()["items"] == [{"title_id": "movie-5", "state": "not_found"}]
        detail = await client.get("/api/titles/movie-5", headers=user_headers)
        assert detail.json()["indexer_state"] == "not_found"

    async def test_eighteen_at_most(self, client, user_headers):
        ids = [f"movie-{i}" for i in range(1, 20)]
        assert (await self.post(client, user_headers, *ids)).status_code == 413
