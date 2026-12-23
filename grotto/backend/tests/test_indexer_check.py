"""
test_indexer_check.py

Whether the indexers have a title: the queue, how long each answer is believed,
and what may say a title isn't there.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.db.models import utcnow
from app.services import indexer_check, known_titles, library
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


class TestSharing:
    """What one user may have waiting, and that the others get their turn."""

    async def test_a_new_term_and_open_title_replace_the_old_ones(self, searches):
        one, two = movie(1, "One"), movie(2, "Two")
        await checks.ask([one], term="first", opened=one.key, user_id=1)
        await checks.ask([two], term="second", opened=two.key, user_id=1)
        await finish()
        assert searches == ["Two", "second"]

    async def test_a_title_another_user_wants_stays(self, searches):
        one, two = movie(1, "One"), movie(2, "Two")
        await checks.ask([one], opened=one.key, user_id=1)
        await checks.ask([one], user_id=2)
        await checks.ask([two], opened=two.key, user_id=1)
        await finish()
        assert sorted(searches) == ["One", "Two"]

    async def test_one_user_has_only_so_many_waiting(self, searches):
        for first in (0, 100):
            await checks.ask([movie(first + i, f"{first + i}") for i in range(18)], user_id=1)
        await finish()
        assert searches == [str(i) for i in range(100, 118)]

    async def test_a_constantly_replaced_term_does_not_starve_others(
        self, searches, monkeypatch
    ):
        search_term = checks._search_term
        again = []

        async def and_search_again(term):
            await search_term(term)
            if len(again) < 5:
                again.append(f"again {len(again)}")
                await checks.ask([movie(1, "One")], term=again[-1], user_id=1)

        monkeypatch.setattr(checks, "_search_term", and_search_again)
        await checks.ask([movie(1, "One")], term="start", user_id=1)
        await checks.ask([movie(2, "Two"), movie(3, "Three")], user_id=2)
        await finish()
        assert searches[:4] == ["start", "Two", "again 0", "Three"]


def unrelated(count: int = 100) -> list[dict]:
    """A full page from one indexer, none of it the title asked for."""
    return [release(f"Other.{i}.2020.1080p") for i in range(count)]


class TestShortNames:
    """Names so common that other titles can fill every indexer's page."""

    async def check(self, title: Title) -> str:
        await checks.ask([title])
        await finish()
        return (await checks.states([title.key]))[title.key]

    async def test_still_full_with_the_year_is_unknown(self, searches):
        searches.found = {"It": unrelated(), "It 2020": unrelated()}
        assert await self.check(movie(1, "It")) == "unknown"
        assert searches == ["It", "It 2020"]

    async def test_found_with_the_year(self, searches):
        searches.found = {"Up": unrelated(), "Up 2020": [release("Up.2020.1080p")]}
        assert await self.check(movie(1, "Up")) == "available"

    show = Title(namespace="tv", external_id=1, kind="show", title="Her", year=2020)

    async def test_a_show_is_narrowed_by_its_first_season(self, searches):
        # Many releases don't say "S01", so finding none under it proves nothing.
        searches.found = {"Her": unrelated()}
        assert await self.check(self.show) == "unknown"
        assert searches == ["Her", "Her S01"]

    async def test_a_show_found_with_its_first_season(self, searches):
        searches.found = {"Her": unrelated(), "Her S01": [release("Her.S01.1080p")]}
        assert await self.check(self.show) == "available"

    async def test_a_show_missing_from_a_page_with_room_is_not_found(self, searches):
        searches.found = {"Her": unrelated(99)}
        assert await self.check(self.show) == "not_found"
        assert searches == ["Her"]

    @pytest.mark.parametrize("common", ["Monster", "Monsutaa"])
    async def test_one_name_of_an_anime_that_cant_say_is_enough(
        self, searches, mock_requests, monkeypatch, common
    ):
        monkeypatch.setattr(get_settings(), "SHOKO_API_KEY", "test-shoko-key")
        names = [
            {"Name": "Monster", "Language": "en", "Type": "Official"},
            {"Name": "Monsutaa", "Language": "x-jat", "Type": "Main"},
        ]
        mock_requests.add(
            "GET", f"{SHOKO_URL}/Series/AniDB/Search", json={"List": [{"Titles": names}]}
        )
        searches.found = {common: unrelated()}
        title = Title(namespace="tv", external_id=2, kind="anime", title="Monster")
        assert await self.check(title) == "unknown"
        assert {"Monster", "Monsutaa", f"{common} S01"} == set(searches)

    async def test_cant_say_is_remembered_longer_than_a_failure(
        self, searches, monkeypatch
    ):
        now = [1000.0]
        monkeypatch.setattr(library, "time", SimpleNamespace(monotonic=lambda: now[0]))
        search = ProwlarrClient.search

        def down_for_one(self, term, *args, **kwargs):
            if term == "Down":
                raise ValueError("broken")
            return search(self, term, *args, **kwargs)

        monkeypatch.setattr(ProwlarrClient, "search", down_for_one)
        searches.found = {"Her": unrelated()}
        titles = [self.show, movie(2, "Down")]

        async def asked_again() -> list[str]:
            states = await checks.ask(titles)
            await finish()
            return [states[t.key] for t in titles]

        await asked_again()
        now[0] += 61
        assert await asked_again() == ["unknown", "checking"]
        now[0] += 3600
        assert await asked_again() == ["checking", "checking"]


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

    async def test_a_noted_release_raises_peers_and_never_lowers_them(self, client):
        await known_titles.save([movie(1, "One")])
        for seeders in (900, 3):
            noted = release("One.2020.1080p", seeders=seeders)
            await known_titles.note_releases([indexer_check.release_name(noted)])
            assert [peers for _, peers in await known_titles.find(["one"])] == [900]

    async def test_shows_of_one_name_share_no_peers(self, client):
        shows = [
            Title("tv", number, "show", "Ghosts", year)
            for number, year in ((1, 2019), (2, 2021))
        ]
        await known_titles.save(shows)

        async def note(name: str, seeders: int) -> dict[int, int]:
            noted = release(name, category=5000, seeders=seeders)
            await known_titles.note_releases([indexer_check.release_name(noted)])
            found = await known_titles.find(["ghosts"])
            return {title.year: peers for title, peers in found}

        assert await note("Ghosts.S04.1080p", 900) == {2019: 0, 2021: 0}
        seen = await known_titles.dates([show.key for show in shows])
        assert [seen[show.key][0] is not None for show in shows] == [True, True]
        assert await note("Ghosts.2022.S04.1080p", 500) == {2019: 0, 2021: 500}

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
