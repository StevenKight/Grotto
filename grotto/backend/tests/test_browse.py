"""
test_browse.py

The browse surfaces end to end: Home, the Featured views, and the Browse all
grid, with Sonarr and Radarr faked.

What these guard, beyond "it returns 200":

- **Row composition.** Each surface returns its rows in order, and rows with
  nothing in them come back empty rather than missing, because the client's
  hide-empty-rows behaviour depends on that.
- **The filters.** Each availability chip, the genre filter, all four sorts,
  and anime's dub filter.
- **The bounds.** `has_more` tells the truth at the edges, since it is the
  only thing Load more can read.
"""

import asyncio
import time
from datetime import timedelta

import pytest
import requests
from sqlalchemy import select, text, update

from app.db.models import KnownTitle, utcnow
from app.schemas.titles import TitleKind
from app.services import known_titles
from app.services.browse import ROW_LIMIT, BrowseService
from app.services.library import (
    LOOKUPS_AT_ONCE,
    MAX_STALE_SECONDS,
    LibraryEntry,
    LibrarySnapshot,
    ServerLibrary,
    _reading,
    _SnapshotCache,
    episode_cache,
    release_cache,
    search_cache,
    title_from_series,
)
from app.services.popular import (
    _searches,
    load_saved_popular,
    popular_so_far,
    refresh_popular,
)
from app.services.prowlarr import CATEGORY_TV, ProwlarrClient, ProwlarrError
from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient, SonarrError
from tests.conftest import (
    PROWLARR_URL,
    SONARR_URL,
    radarr_movie,
    release,
    sonarr_episode,
    sonarr_series,
)

# ---------------------------------------------------------------------------
# A small server: two films and two series, one of each not fully there
# ---------------------------------------------------------------------------

RADARR = [
    radarr_movie(1, 603, "The Matrix", year=1999, added="2026-02-01T00:00:00Z"),
    radarr_movie(2, 604, "The Matrix Reloaded", year=2003, rating=6.9,
        added="2026-01-01T00:00:00Z",
   ),
    radarr_movie(3, 605, "Unsearched", has_file=False, added="2026-03-01T00:00:00Z"),
]

SONARR = [
    sonarr_series(11, 81189, "Breaking Bad", added="2026-02-02T00:00:00Z"),
    sonarr_series(
        12, 81190, "Half Here", have=4, total=10, rating=7.1, added="2026-01-02T00:00:00Z"
    ),
    sonarr_series(
        13, 81191, "Cowboy Bebop", series_type="anime",
        genres=("Animation",), rating=8.7,
        added="2026-03-02T00:00:00Z",
    ),
]


@pytest.fixture
async def server(fake_sonarr, fake_radarr):
    fake_radarr(library=RADARR)
    fake_sonarr(library=SONARR)


@pytest.fixture
async def anime_server(fake_sonarr, fake_radarr):
    """
    A server holding two anime films, one dubbed and one not.

    Films: Radarr reports a movie's audio languages in the library record.
    """
    # Radarr has no anime flag: Japanese animation is what counts.
    anime = {"language": "Japanese", "genres": ("Animation",)}
    fake_radarr(
        library=[
            radarr_movie(
                21, 700, "Dubbed Film", added="2026-02-01T00:00:00Z",
                audio="Japanese / English", **anime,
            ),
            radarr_movie(
                22, 701, "Subbed Film", added="2026-01-01T00:00:00Z", audio="Japanese", **anime
            ),
        ]
    )
    fake_sonarr(library=[])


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
            "new",
            "coming",
            "continue",
            "requests",
            "popular-movie",
            "popular-show",
            "popular-anime",
        ]

    async def test_rows_with_nothing_in_them_are_empty_not_absent(
        self, client, user_headers, server
    ):
        """
        The client hides empty rows, so the payload keeps one shape.
        """
        payload = (await client.get("/api/home", headers=user_headers)).json()
        for row_id in ("continue", "requests"):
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

    async def test_coming_soon_puts_a_download_before_a_newer_search(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        """And every one of them is there, past the length of any other row."""
        searching = [
            radarr_movie(100 + n, 900 + n, f"Searching {n}", has_file=False,
                added="2026-03-01T00:00:00Z")
            for n in range(ROW_LIMIT)
        ]
        arriving = radarr_movie(
            4, 606, "Arriving", has_file=False, added="2026-01-01T00:00:00Z"
        )
        fake_radarr(
            library=[*searching, arriving],
            queue=[{"movieId": 4, "status": "downloading", "size": 100, "sizeleft": 40}],
        )
        fake_sonarr(library=[])
        payload = (await client.get("/api/home", headers=user_headers)).json()
        coming = row(payload, "coming")
        assert coming["availability"] == "coming"
        assert titles_in(coming)[0] == "Arriving"
        assert len(coming["items"]) == ROW_LIMIT + 1

    async def test_your_requests_come_first_in_coming_soon_and_only_there(
        self, client, user_headers, make_user, auth_headers, fake_sonarr, fake_radarr
    ):
        fake_radarr(
            library=[
                radarr_movie(4, 606, "Arriving", has_file=False),
                radarr_movie(5, 607, "Mine", has_file=False),
            ],
            queue=[{"movieId": 4, "status": "downloading", "size": 100, "sizeleft": 40}],
        )
        fake_sonarr(library=[])
        asked = await client.post(
            "/api/requests", json={"title_id": "movie-607"}, headers=user_headers
        )
        assert asked.status_code == 200, asked.text

        def coming(payload, row_id):
            return [
                (item["title"], item["requested_by_me"])
                for item in row(payload, row_id)["items"]
            ]

        home = (await client.get("/api/home", headers=user_headers)).json()
        movies = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        assert coming(home, "coming") == [("Mine", True), ("Arriving", False)]
        assert coming(movies, "movie-coming") == [("Mine", True), ("Arriving", False)]
        assert row(home, "requests")["items"] == []
        detail = await client.get("/api/titles/movie-607", headers=user_headers)
        assert detail.json()["requested_at"]

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")
        home = (await client.get("/api/home", headers=other)).json()
        assert coming(home, "coming") == [("Arriving", False), ("Mine", False)]
        detail = await client.get("/api/titles/movie-607", headers=other)
        assert detail.json()["requested_at"] is None

    async def test_hero_leads_with_what_just_landed(self, client, user_headers, server):
        payload = (await client.get("/api/home", headers=user_headers)).json()
        hero = payload["hero"]

        assert [s["kicker"] for s in hero] == [
            "Just added",
            "Top rated on your server",
        ]
        assert hero[0]["title"] == "Cowboy Bebop"
        assert hero[0]["kicker_icon"] == "check"
        # The best thing on the server, and never the slide above it again.
        assert hero[1]["title"] == "Breaking Bad"

    async def test_hero_slides_carry_what_only_the_hero_shows(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/home", headers=user_headers)).json()
        slide = payload["hero"][1]
        assert slide["overview"]
        assert slide["certification"] == "TV-MA"


# ---------------------------------------------------------------------------
# Featured
# ---------------------------------------------------------------------------


class TestFeatured:
    async def test_movies_rows(self, client, user_headers, server):
        payload = (
            await client.get("/api/browse/movie/featured", headers=user_headers)
        ).json()
        ids = [r["id"] for r in payload["rows"]]
        assert ids[:4] == [
            "movie-new",
            "movie-coming",
            "movie-continue",
            "movie-popular",
        ]
        # Empty for a viewer who hasn't watched anything; the client drops it.
        assert row(payload, "movie-continue")["items"] == []
        assert row(payload, "movie-continue")["still"] is True
        assert row(payload, "movie-new")["title"] == "New on Grotto"

    async def test_shows_say_new_episodes(self, client, user_headers, server):
        payload = (
            await client.get("/api/browse/show/featured", headers=user_headers)
        ).json()
        assert row(payload, "show-new")["title"] == "New episodes on Grotto"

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
    async def test_defaults_to_your_library_newest_first(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/browse/movie", headers=user_headers)).json()
        assert titles_in(payload) == [
            "Unsearched",
            "The Matrix",
            "The Matrix Reloaded",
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

    async def test_a_show_with_files_is_on_the_server_while_more_download(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        """And coming soon too. One with nothing here yet is only coming."""
        fake_radarr(library=[])
        fake_sonarr(
            library=[
                sonarr_series(1, 501, "Nearly All Here", have=50, total=51),
                sonarr_series(2, 502, "Nothing Yet", have=0, total=8),
            ],
            queue=[
                {"seriesId": n, "status": "downloading", "size": 100, "sizeleft": 40}
                for n in (1, 2)
            ],
        )

        async def chip(availability):
            response = await client.get(
                "/api/browse/show",
                params={"availability": availability},
                headers=user_headers,
            )
            return sorted(titles_in(response.json()))

        assert await chip("on") == ["Nearly All Here"]
        assert await chip("coming") == ["Nearly All Here", "Nothing Yet"]

        home = (await client.get("/api/home", headers=user_headers)).json()
        assert titles_in(row(home, "new")) == ["Nearly All Here"]
        assert sorted(titles_in(row(home, "coming"))) == ["Nearly All Here", "Nothing Yet"]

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

    async def test_anime_page_only_has_anime(self, client, user_headers, server):
        payload = (await client.get("/api/browse/anime", headers=user_headers)).json()
        assert titles_in(payload) == ["Cowboy Bebop"]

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

    async def test_dub_filter_reads_a_series_from_its_episodes(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_radarr(library=[])
        fake_sonarr(
            library=[SONARR[2]], episodes=[sonarr_episode(1, with_file_info=True)]
        )
        payload = (
            await client.get(
                "/api/browse/anime", params={"audio": "dub"}, headers=user_headers
            )
        ).json()
        assert titles_in(payload) == ["Cowboy Bebop"]

    async def test_dub_filter_reads_a_few_shows_at_a_time(
        self, client, user_headers, fake_sonarr, fake_radarr, monkeypatch
    ):
        """Each read takes a thread, and playback needs some too."""
        fake_radarr(library=[])
        fake_sonarr(library=[sonarr_series(n, n, f"Show {n}") for n in range(1, 31)])
        reading, most = 0, 0

        def get_episodes(*_, **__):
            nonlocal reading, most
            reading += 1
            most = max(most, reading)
            time.sleep(0.02)
            reading -= 1
            return []

        monkeypatch.setattr(SonarrClient, "get_episodes", get_episodes)
        response = await client.get("/api/browse/show?audio=dub", headers=user_headers)
        assert response.status_code == 200, response.text
        assert 1 < most <= LOOKUPS_AT_ONCE

    async def test_episodes_read_while_waiting_are_not_read_again(self, monkeypatch):
        monkeypatch.setattr(
            SonarrClient, "get_episodes", lambda *_, **__: pytest.fail("read again")
        )
        series = SonarrClient(api_key="x")._to_series_result(SONARR[2], None)
        entry = LibraryEntry(title_from_series(series), None, None, series)
        slots = _reading._value
        for _ in range(slots):
            await _reading.acquire()
        waiting = asyncio.create_task(ServerLibrary().with_episodes(entry))
        await asyncio.sleep(0)
        episode_cache.set(entry.title.key, (series, "already read"), 60)
        for _ in range(slots):
            _reading.release()
        assert await waiting == "already read"

    async def test_two_pages_at_once_read_episodes_once(self, monkeypatch):
        reads = []

        def read(_, series):
            reads.append(series.id)
            time.sleep(0.02)
            return "read"

        monkeypatch.setattr(ServerLibrary, "_read_episodes", read)
        series = SonarrClient(api_key="x")._to_series_result(SONARR[2], None)
        entry = LibraryEntry(title_from_series(series), None, None, series)
        pages = [ServerLibrary().with_episodes(entry) for _ in range(2)]
        assert await asyncio.gather(*pages) == ["read", "read"]
        assert len(reads) == 1

    async def test_a_newer_library_record_is_not_given_old_counts(self, fake_sonarr):
        fake_sonarr()

        async def counts(have):
            record = sonarr_series(7, 700, "Growing Show", have=have, total=8)
            series = SonarrClient()._to_series_result(record, None)
            entry = LibraryEntry(title_from_series(series), None, None, series)
            snapshot = await ServerLibrary().with_episodes(entry)
            return snapshot.episodes_have

        assert await counts(3) == 3
        assert await counts(8) == 8

    async def test_a_failed_read_answers_everyone_waiting(self, monkeypatch):
        reads = []

        def read(_, series):
            reads.append(series.id)
            time.sleep(0.02)
            raise SonarrError("no answer")

        monkeypatch.setattr(ServerLibrary, "_read_episodes", read)
        series = SonarrClient(api_key="x")._to_series_result(SONARR[2], None)
        entry = LibraryEntry(title_from_series(series), None, None, series)
        entry.snapshot = "the record alone"
        pages = [ServerLibrary().with_episodes(entry) for _ in range(4)]
        assert await asyncio.gather(*pages) == ["the record alone"] * 4
        assert len(reads) == 1

    async def test_the_genre_menu_offers_what_this_kind_has(
        self, client, user_headers, server
    ):
        payload = (await client.get("/api/browse/movie", headers=user_headers)).json()
        assert payload["genres"] == ["Action", "Science Fiction"]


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
        assert [i.title for i in first.items] == ["Unsearched", "The Matrix"]
        assert first.has_more is True
        assert [i.title for i in second.items] == ["The Matrix Reloaded"]
        assert second.has_more is False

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


# ---------------------------------------------------------------------------
# Popular on the indexers
# ---------------------------------------------------------------------------


def _art(tmdb_id: int, title: str, **fields) -> dict:
    """A Radarr lookup result with a backdrop."""
    images = [{"coverType": "fanart", "remoteUrl": "https://img.test/fanart.jpg"}]
    return {"tmdbId": tmdb_id, "title": title, "year": 2026, "images": images, **fields}


class TestPopular:
    @pytest.fixture
    async def indexers(self, fake_sonarr, fake_radarr, fake_prowlarr):
        """The Matrix on the server, and five titles on an indexer."""
        fake_radarr(
            library=[radarr_movie(1, 603, "The Matrix", year=1999)],
            search=[
                _art(1, "Quiet Film", genres=["Drama"]),
                _art(2, "Loud Film", genres=["Horror"]),
                _art(
                    3, "Anime Film", genres=["Animation"],
                    originalLanguage={"name": "Japanese"},
                ),
            ],
        )
        fake_sonarr(library=[], search=[{"tvdbId": 9, "title": "Some Show"}])
        return fake_prowlarr(
            [
                release("Quiet.Film.2026.1080p", seeders=5),
                release("Loud.Film.2026.1080p", seeders=500),
                release("The.Matrix.1999.1080p", seeders=50),
                release("Anime.Film.2026.1080p", seeders=40),
                release("Some.Show.S01E01.1080p", category=5000),
            ]
        )

    async def get(self, client, headers, path: str, **params) -> dict:
        response = await client.get(f"/api/{path}", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    async def test_home_has_a_row_for_each_kind(self, client, user_headers, indexers):
        home = await self.get(client, user_headers, "home")
        # The most peers first, and what the server has says so.
        films = row(home, "popular-movie")
        assert titles_in(films) == ["Loud Film", "The Matrix", "Quiet Film"]
        assert [c["availability"]["status"] for c in films["items"]] == [
            "missing",
            "ready",
            "missing",
        ]
        assert titles_in(row(home, "popular-show")) == ["Some Show"]
        assert titles_in(row(home, "popular-anime")) == ["Anime Film"]

    async def test_the_hero_offers_what_the_server_has_not_got(
        self, client, user_headers, indexers
    ):
        page = await self.get(client, user_headers, "browse/movie/featured")
        assert [(s["title"], s["kicker"]) for s in page["hero"]] == [
            ("The Matrix", "Top rated movies on your server"),
            ("Loud Film", "Popular right now"),
            ("Quiet Film", "Popular right now"),
        ]

    async def test_genre_rows_and_the_grid_include_them(
        self, client, user_headers, indexers
    ):
        page = await self.get(client, user_headers, "browse/movie/featured")
        # They tie, so the names decide.
        assert [r["genre"] for r in page["rows"] if r["genre"]] == [
            "Action",
            "Drama",
            "Horror",
            "Science Fiction",
        ]
        grid = await self.get(client, user_headers, "browse/movie")
        assert titles_in(grid) == ["The Matrix", "Loud Film", "Quiet Film"]
        missing = await self.get(client, user_headers, "browse/movie", availability="not")
        assert titles_in(missing) == ["Loud Film", "Quiet Film"]

    async def test_one_list_feeds_every_page(self, client, user_headers, indexers):
        for path in ("home", "browse/movie/featured", "browse/show/featured", "browse/anime"):
            await self.get(client, user_headers, path)
        calls = [c for c in indexers.calls if c.request.url.startswith(PROWLARR_URL)]
        assert len(calls) == len(_searches())
        assert {c.request.params["categories"] for c in calls} == {"2000", "5000"}

    async def test_a_failed_refresh_keeps_the_last_list(
        self, client, user_headers, indexers
    ):
        await self.get(client, user_headers, "home")
        indexers.replace("GET", f"{PROWLARR_URL}/search", status=500)
        await refresh_popular()
        home = await self.get(client, user_headers, "home")
        assert titles_in(row(home, "popular-show")) == ["Some Show"]

    async def test_a_refresh_that_loses_the_shows_keeps_the_last_list(
        self, client, user_headers, indexers, monkeypatch
    ):
        await self.get(client, user_headers, "home")
        search = ProwlarrClient.search

        def only_films(self, term, categories, *args):
            if categories == [CATEGORY_TV]:
                raise ProwlarrError("timed out")
            return search(self, term, categories, *args)

        monkeypatch.setattr(ProwlarrClient, "search", only_films)
        await refresh_popular()
        home = await self.get(client, user_headers, "home")
        assert titles_in(row(home, "popular-show")) == ["Some Show"]

    async def test_a_refresh_that_cannot_look_shows_up_keeps_the_last_list(
        self, client, user_headers, indexers
    ):
        await self.get(client, user_headers, "home")
        release_cache.clear()
        indexers.replace("GET", f"{SONARR_URL}/series/lookup", status=503)
        await refresh_popular()
        home = await self.get(client, user_headers, "home")
        assert titles_in(row(home, "popular-show")) == ["Some Show"]

    async def test_titles_whose_lookup_failed_stay_on_the_list(
        self, client, user_headers, indexers, monkeypatch
    ):
        await refresh_popular()
        release_cache.clear()
        indexers.replace(
            "GET",
            f"{PROWLARR_URL}/search",
            json=[
                release("Loud.Film.2026.1080p", seeders=500),
                release("Anime.Film.2026.1080p", seeders=400),
                release("The.Matrix.1999.1080p", seeders=50),
                release("Some.Show.S01E01.1080p", category=5000),
            ],
        )
        search = RadarrClient.search_movies

        def flaky(self, term):
            if term.startswith("Anime"):
                raise requests.ConnectionError("timed out")
            return search(self, term)

        monkeypatch.setattr(RadarrClient, "search_movies", flaky)
        await refresh_popular()
        # Quiet Film left the indexers, so it goes; Anime Film only failed.
        expected = ["Loud Film", "Anime Film", "The Matrix", "Some Show"]
        assert [t.title for t in popular_so_far()] == expected
        assert [t.title for t in await known_titles.load_popular()] == expected

    async def test_searching_for_its_name_does_not_disturb_it(
        self, client, user_headers, indexers
    ):
        await self.get(client, user_headers, "search", q="Popular Titles")
        home = await self.get(client, user_headers, "home")
        assert titles_in(row(home, "popular-show")) == ["Some Show"]
        await self.get(client, user_headers, "search", q="popular titles")

    async def test_it_survives_a_restart(self, client, user_headers, indexers):
        await refresh_popular()
        search_cache.clear()
        indexers.replace("GET", f"{PROWLARR_URL}/search", status=500)
        calls = len(indexers.calls)
        await load_saved_popular()
        assert [t.title for t in popular_so_far()][:2] == ["Loud Film", "The Matrix"]
        home = await self.get(client, user_headers, "home")
        assert titles_in(row(home, "popular-show")) == ["Some Show"]
        assert not [c for c in indexers.calls[calls:] if c.request.url.startswith(PROWLARR_URL)]
        # A failed refresh straight after keeps it, in memory and in the table.
        search_cache.clear()
        await refresh_popular()
        assert len(popular_so_far()) == len(await known_titles.load_popular()) == 5

    async def test_titles_that_drop_out_lose_their_rank_and_old_rows_go(
        self, client, user_headers, indexers, db
    ):
        await refresh_popular()
        indexers.replace(
            "GET",
            f"{PROWLARR_URL}/search",
            json=[
                release("Loud.Film.2026.1080p", seeders=500),
                release("Some.Show.S01E01.1080p", category=5000),
            ],
        )
        await refresh_popular()
        ranked = [t.title for t in await known_titles.load_popular()]
        assert ranked == ["Loud Film", "Some Show"]

        long_ago = utcnow() - timedelta(days=31)
        await db.execute(update(KnownTitle).values(updated_at=long_ago, seen_at=long_ago))
        await db.commit()
        await known_titles.prune()
        left = await db.scalars(select(KnownTitle.title).order_by(KnownTitle.title))
        assert list(left) == ["Loud Film", "Some Show"]

    async def test_it_works_without_the_table(self, client, user_headers, indexers, db):
        await db.execute(text("DROP TABLE known_titles"))
        await db.commit()
        await refresh_popular()
        home = await self.get(client, user_headers, "home")
        assert titles_in(row(home, "popular-show")) == ["Some Show"]

    async def test_browse_all_never_waits_for_it(self, client, user_headers, indexers):
        grid = await self.get(client, user_headers, "browse/movie")
        assert titles_in(grid) == ["The Matrix"]
        assert not [c for c in indexers.calls if c.request.url.startswith(PROWLARR_URL)]

    async def test_the_server_can_answer_first(self, client, user_headers, indexers):
        home = await self.get(client, user_headers, "home", indexers=False)
        assert titles_in(row(home, "new")) == ["The Matrix"]
        assert row(home, "popular-movie")["items"] == []
        assert not [c for c in indexers.calls if c.request.url.startswith(PROWLARR_URL)]


async def test_a_page_does_not_wait_for_a_polls_library_read():
    cache = _SnapshotCache()
    poll_may_finish = asyncio.Event()

    async def read():
        return LibrarySnapshot(radarr_read=True, sonarr_read=True)

    async def slow_read():
        await poll_may_finish.wait()
        return await read()

    first = await cache.get(read, 300)
    poll = asyncio.create_task(cache.get(slow_read, 300, 0))
    await asyncio.sleep(0)
    assert await asyncio.wait_for(cache.get(read, 300), 1) is first

    poll_may_finish.set()
    assert await poll is not first


class TestOutOfDateLibraryCopy:
    """A TTL of 0 makes a copy that is out of date at once."""

    @pytest.fixture
    def cache(self):
        return _SnapshotCache()

    @pytest.fixture
    def reads(self):
        """Every slow read started, each waiting for its event."""
        return []

    @pytest.fixture
    def slow_read(self, reads):
        async def read():
            snapshot = LibrarySnapshot(radarr_read=True, sonarr_read=True)
            reads.append(asyncio.Event())
            await reads[-1].wait()
            return snapshot

        return read

    @staticmethod
    async def read():
        return LibrarySnapshot(radarr_read=True, sonarr_read=True)

    async def test_it_is_served_while_one_new_read_runs(self, cache, reads, slow_read):
        old = await cache.get(self.read, 0)
        for _ in range(3):
            assert await asyncio.wait_for(cache.get(slow_read, 300), 1) is old
            await asyncio.sleep(0)
        assert len(reads) == 1

        reads[0].set()
        await cache._refresh
        assert await cache.get(slow_read, 300) is not old
        assert len(reads) == 1

    async def test_a_change_makes_the_next_caller_wait(self, cache):
        old = await cache.get(self.read, 300)
        cache.expire()
        assert await cache.get(self.read, 300) is not old

    async def test_a_read_that_a_change_overtook_is_not_current(
        self, cache, reads, slow_read
    ):
        await cache.get(self.read, 0)
        await cache.get(slow_read, 300)
        await asyncio.sleep(0)
        cache.expire()
        new = await self.read()

        async def read_new():
            return new

        after = asyncio.create_task(cache.get(read_new, 300))
        await asyncio.sleep(0)
        assert not after.done()

        reads[0].set()
        assert await after is new
        assert await cache.get(slow_read, 300) is new

    async def test_a_very_old_one_is_not_served(self, cache):
        old = await cache.get(self.read, 0)
        old.built_at -= MAX_STALE_SECONDS
        assert await cache.get(self.read, 300) is not old

    async def test_a_caller_with_a_max_age_waits(self, cache):
        old = await cache.get(self.read, 0)
        assert await cache.get(self.read, 300, 60) is not old

    async def test_a_crashed_refresh_keeps_it_and_is_tried_again(self, cache):
        async def crash():
            raise RuntimeError("unexpected")

        old = await cache.get(self.read, 0)
        assert await cache.get(crash, 300) is old
        await cache._refresh
        assert await cache.get(self.read, 300) is old
        await cache._refresh
        assert await cache.get(self.read, 300) is not old

    async def test_clearing_drops_a_running_refresh(self, cache, reads, slow_read):
        await cache.get(self.read, 0)
        await cache.get(slow_read, 300)
        await asyncio.sleep(0)
        refresh = cache._refresh
        cache.clear()
        reads[0].set()
        await asyncio.wait([refresh])
        assert refresh.cancelled()
        assert cache._value is None
