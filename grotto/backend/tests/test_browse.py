"""
test_browse.py

The browse surfaces end to end: Home, the Featured views, and the Browse all
grid, over stored titles, with Sonarr and Radarr faked.

What these guard, beyond "it returns 200":

- **Row composition.** Each surface returns its rows in order, and rows with
  nothing in them come back empty rather than missing, because the client's
  hide-empty-rows behaviour depends on that.
- **The filters.** Each availability chip, the genre filter, all four sorts,
  and anime's dub filter.
- **The bounds.** `has_more` tells the truth at the edges, since it is the
  only thing Load more can read.
"""

import pytest

from app.schemas.titles import TitleKind
from app.services.browse import BrowseService
from tests.conftest import (
    movie_row,
    radarr_movie,
    show_row,
    sonarr_episode,
    sonarr_series,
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

def stored_titles() -> list:
    """A stored title for each of the above. Built fresh: rows are per session."""
    return [
        movie_row(),
        movie_row(tmdb_id=604, title="The Matrix Reloaded", year=2003, tmdb_rating=6.9),
        movie_row(tmdb_id=605, title="Unsearched", year=2021, tmdb_rating=5.0),
        show_row(),
        show_row(tmdb_id=1397, tvdb_id=81190, title="Half Here", tmdb_rating=7.1),
        show_row(
            tmdb_id=1398,
            tvdb_id=81191,
            title="Cowboy Bebop",
            kind="anime",
            genres=["Animation"],
            tmdb_rating=8.7,
        ),
    ]


@pytest.fixture
async def server(fake_sonarr, fake_radarr, store):
    """Both libraries, and a stored title for everything in them."""
    fake_radarr(library=RADARR)
    fake_sonarr(library=SONARR)
    await store(*stored_titles())


@pytest.fixture
async def anime_server(fake_sonarr, fake_radarr, store):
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

    anime = {"kind": "anime", "genres": ["Animation"]}
    await store(
        movie_row(tmdb_id=700, title="Dubbed Film", **anime),
        movie_row(tmdb_id=701, title="Subbed Film", **anime),
    )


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
            "new",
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
        # Continue watching leads, and is empty for a viewer who hasn't
        # watched anything - the client drops empty rows, so the page still
        # opens on New on Grotto.
        assert ids[0] == "movie-continue"
        assert row(payload, "movie-continue")["items"] == []
        assert row(payload, "movie-continue")["still"] is True
        assert ids[1] == "movie-new"
        assert ids[2] == "movie-coming"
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


class TestLanguageCache:
    async def test_a_browse_refresh_does_not_erase_known_languages(
        self, client, user_headers, fake_sonarr, fake_radarr, store, db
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
        await store(*stored_titles())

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


    async def test_a_library_title_with_no_stored_row_is_left_out(
        self, client, user_headers, fake_sonarr, fake_radarr
    ):
        fake_radarr(library=RADARR)
        fake_sonarr(library=SONARR)

        response = await client.get("/api/home", headers=user_headers)
        assert response.status_code == 200, response.text
        assert response.json()["hero"] == []
        assert row(response.json(), "new")["items"] == []
