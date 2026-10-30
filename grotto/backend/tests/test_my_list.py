"""
test_my_list.py

My list and the thumbs ratings, end to end.

What these guard, beyond "it returns 200":

- **The writes are idempotent, and Undo really restores.** Saving twice is
  saving once, and Undo carries the original `added_at` back - otherwise an
  accidental removal silently reorders a list sorted by when things were saved.
- **"Arrived" means arrived after you saved it.** A title that was already on
  the server when you added it never arrived, and saying it did would be the
  page's one piece of news being wrong.
- **The counts and the banner describe the whole list**, not the current
  filters, so pressing a chip doesn't change what the banner claims.
- **`in_my_list` and `my_rating` reach every surface**, since that is the only
  reason the fields are on the shared card shape.
- **One user's list is their own.**
"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db.models import ListItem, Rating, Title, TitleAvailability, utcnow
from tests.conftest import (
    radarr_movie,
    sonarr_series,
    tmdb_movie,
    tmdb_show,
)


@pytest.fixture
def library(fake_sonarr, fake_radarr, fake_tmdb):
    """
    A server with four films in different states, and the TMDB payloads for
    them, so one list can cover every availability chip.
    """
    fake_radarr(
        library=[
            radarr_movie(1, 101, "Ready Film", has_file=True),
            radarr_movie(2, 102, "Downloading Film", has_file=False),
            radarr_movie(3, 103, "Searching Film", has_file=False),
        ],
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
    fake_sonarr(library=[sonarr_series(12, 81189, "Breaking Bad", tmdb_id=1396)])

    for tmdb_id, name in ((101, "Ready Film"), (102, "Downloading Film"), (103, "Searching Film")):
        fake_tmdb.get(path=f"/movie/{tmdb_id}").respond(
            json=tmdb_movie(id=tmdb_id, title=name)
        )
    # 999 is on nobody's server: the "not on server" chip and the banner.
    fake_tmdb.get(path="/movie/999").respond(json=tmdb_movie(id=999, title="Absent Film"))
    fake_tmdb.get(path="/tv/1396").respond(json=tmdb_show())
    return fake_tmdb


async def save(client, headers, tmdb_id, kind="movie", **params):
    return await client.put(
        f"/api/me/list/{tmdb_id}", params={"kind": kind, **params}, headers=headers
    )


async def my_list(client, headers, **params):
    response = await client.get("/api/me/list", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


class TestAccess:
    async def test_the_list_needs_a_token(self, client):
        assert (await client.get("/api/me/list")).status_code == 401

    async def test_saving_needs_a_token(self, client):
        response = await client.put("/api/me/list/603", params={"kind": "movie"})
        assert response.status_code == 401

    async def test_kind_is_required(self, client, user_headers):
        """A TMDB id alone doesn't say whether it means a film or a series."""
        response = await client.put("/api/me/list/603", headers=user_headers)
        assert response.status_code == 422

    async def test_rating_needs_a_token(self, client):
        response = await client.put(
            "/api/me/ratings/603", params={"kind": "movie"}, json={"value": 2}
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Saving and removing
# ---------------------------------------------------------------------------


class TestSaving:
    async def test_saving_a_title_puts_it_on_the_list(
        self, client, user_headers, library
    ):
        response = await save(client, user_headers, 101)
        assert response.status_code == 200, response.text
        assert response.json()["in_my_list"] is True

        page = await my_list(client, user_headers)
        assert [item["tmdb_id"] for item in page["items"]] == [101]

    async def test_saving_twice_is_saving_once(self, client, user_headers, library, db):
        await save(client, user_headers, 101)
        first = (await my_list(client, user_headers))["items"][0]["added_at"]

        response = await save(client, user_headers, 101)
        assert response.status_code == 200, response.text

        rows = (await db.scalars(select(ListItem))).all()
        assert len(rows) == 1
        # The original date survives, so pressing + again can't reorder a list.
        assert (await my_list(client, user_headers))["items"][0]["added_at"] == first

    async def test_removing_takes_it_off(self, client, user_headers, library):
        await save(client, user_headers, 101)

        response = await client.delete(
            "/api/me/list/101", params={"kind": "movie"}, headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["in_my_list"] is False
        assert (await my_list(client, user_headers))["items"] == []

    async def test_removing_something_not_on_the_list_is_fine(
        self, client, user_headers, library
    ):
        response = await client.delete(
            "/api/me/list/101", params={"kind": "movie"}, headers=user_headers
        )
        assert response.status_code == 200, response.text

    async def test_undo_restores_the_original_date(
        self, client, user_headers, library
    ):
        """
        Undo is a PUT carrying the date back. Without that, undoing a removal
        would move the title to the top of a list sorted by when it was saved -
        which is a visible wrong answer from an action that means "put it back
        how it was".
        """
        long_ago = (utcnow() - timedelta(days=200)).isoformat()
        await save(client, user_headers, 101, added_at=long_ago)
        await save(client, user_headers, 102)

        await client.delete(
            "/api/me/list/101", params={"kind": "movie"}, headers=user_headers
        )
        await save(client, user_headers, 101, added_at=long_ago)

        page = await my_list(client, user_headers)
        # Restored to the bottom, where it was, rather than the top.
        assert [item["tmdb_id"] for item in page["items"]] == [102, 101]

    async def test_a_title_nobody_has_opened_can_still_be_saved(
        self, client, user_headers, library, db
    ):
        """
        The + button is on a card, so the title may never have been fetched.
        Saving it is what writes it down.
        """
        assert await db.scalar(select(Title).where(Title.tmdb_id == 999)) is None

        assert (await save(client, user_headers, 999)).status_code == 200
        assert await db.scalar(select(Title).where(Title.tmdb_id == 999)) is not None

    async def test_a_title_tmdb_does_not_have_is_not_found(
        self, client, user_headers, fake_tmdb, fake_sonarr, fake_radarr
    ):
        fake_sonarr()
        fake_radarr()
        fake_tmdb.get(path="/movie/404404").respond(status_code=404, json={})

        assert (await save(client, user_headers, 404404)).status_code == 404


class TestIsolation:
    async def test_one_users_list_is_their_own(
        self, client, user_headers, library, make_user, auth_headers
    ):
        await save(client, user_headers, 101)

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        assert (await my_list(client, other))["items"] == []
        assert len((await my_list(client, user_headers))["items"]) == 1


# ---------------------------------------------------------------------------
# Filters, counts, and sort
# ---------------------------------------------------------------------------


class TestFiltersAndCounts:
    @pytest.fixture(autouse=True)
    async def _saved(self, client, user_headers, library):
        for tmdb_id in (101, 102, 103, 999):
            assert (await save(client, user_headers, tmdb_id)).status_code == 200
        assert (await save(client, user_headers, 1396, kind="show")).status_code == 200

    async def test_the_chips_count_every_bucket(self, client, user_headers):
        counts = (await my_list(client, user_headers))["counts"]

        assert counts["all"] == 5
        # Ready Film, plus Breaking Bad which Sonarr reports complete.
        assert counts["on"] == 2
        # Downloading Film (queued) and Searching Film (monitored, no file).
        assert counts["coming"] == 2
        assert counts["not_on_server"] == 1

    async def test_a_chip_narrows_the_grid(self, client, user_headers):
        page = await my_list(client, user_headers, availability="not")
        assert [item["tmdb_id"] for item in page["items"]] == [999]

    async def test_the_counts_do_not_move_when_a_chip_is_pressed(
        self, client, user_headers
    ):
        """
        The numbers say what pressing each chip *would* show. If they were
        counted after the availability filter, three of them would read 0 the
        moment you used one.
        """
        unfiltered = (await my_list(client, user_headers))["counts"]
        filtered = (await my_list(client, user_headers, availability="not"))["counts"]
        assert filtered == unfiltered

    async def test_the_type_filter_does_move_the_counts(self, client, user_headers):
        """
        The chips sit under the type select on screen, so they describe what
        is left after it - "2 ready films" when films are all you asked for.
        """
        counts = (await my_list(client, user_headers, kind="movie"))["counts"]
        assert counts["all"] == 4
        assert counts["on"] == 1

    async def test_the_kind_counts_label_the_type_select(self, client, user_headers):
        counts = (await my_list(client, user_headers))["kind_counts"]
        assert counts == {"movie": 4, "show": 1, "anime": 0}

    async def test_the_banner_only_counts_what_can_be_requested(
        self, client, user_headers
    ):
        """
        `missing` can be requested; `unavailable` can't, and offering to
        request it would be a button that cannot work.
        """
        page = await my_list(client, user_headers)
        assert [r["tmdb_id"] for r in page["requestable"]] == [999]
        # The banner stacks posters, so it carries its own art rather than
        # looking it up among whatever cards happen to be visible.
        assert page["requestable"][0]["poster_path"] is not None

    async def test_the_banner_ignores_the_filters(self, client, user_headers):
        """It is a statement about the list, so a chip must not change it."""
        page = await my_list(client, user_headers, availability="on")
        assert page["items"]
        assert [r["tmdb_id"] for r in page["requestable"]] == [999]

    async def test_sorting_a_to_z(self, client, user_headers):
        page = await my_list(client, user_headers, sort="az")
        titles = [item["title"] for item in page["items"]]
        assert titles == sorted(titles, key=str.casefold)


# ---------------------------------------------------------------------------
# Arrivals
# ---------------------------------------------------------------------------


class TestArrivals:
    async def _arrive(self, client, headers, db, tmdb_id, *, available_at, added_at):
        """
        Stamp a title as having arrived, and backdate when it was saved.

        The list is read once first because that is what creates the
        availability snapshot - a title saved from a card hasn't got one yet -
        and because it leaves the snapshot fresh, so the second read reports
        the stamped date rather than going back to Sonarr for a new one.
        """
        await my_list(client, headers)

        title = await db.scalar(select(Title).where(Title.tmdb_id == tmdb_id))
        row = await db.scalar(
            select(TitleAvailability).where(TitleAvailability.title_id == title.id)
        )
        row.available_at = available_at
        item = await db.scalar(select(ListItem).where(ListItem.title_id == title.id))
        item.added_at = added_at
        await db.commit()

    async def test_a_title_that_arrived_after_you_saved_it_says_so(
        self, client, user_headers, library, db
    ):
        await save(client, user_headers, 101)
        await self._arrive(
            client,
            user_headers,
            db,
            101,
            available_at=utcnow() - timedelta(days=2),
            added_at=utcnow() - timedelta(days=30),
        )

        page = await my_list(client, user_headers)
        assert page["items"][0]["arrived_at"] is not None
        assert [item["tmdb_id"] for item in page["arrivals"]] == [101]

    async def test_a_title_that_was_already_here_never_arrived(
        self, client, user_headers, library, db
    ):
        """
        You saved something that was already on the server. There is no
        arrival to report, and "Arrived 3 weeks ago" would be a strange thing
        to read under it.
        """
        await save(client, user_headers, 101)
        await self._arrive(
            client,
            user_headers,
            db,
            101,
            available_at=utcnow() - timedelta(days=30),
            added_at=utcnow() - timedelta(days=2),
        )

        page = await my_list(client, user_headers)
        assert page["items"][0]["arrived_at"] is None
        assert page["arrivals"] == []

    async def test_old_arrivals_drop_out_of_the_rail(
        self, client, user_headers, library, db
    ):
        """The rail is news. A month ago is not news."""
        await save(client, user_headers, 101)
        await self._arrive(
            client,
            user_headers,
            db,
            101,
            available_at=utcnow() - timedelta(days=30),
            added_at=utcnow() - timedelta(days=60),
        )

        page = await my_list(client, user_headers)
        # Still dated on the card, just not in the rail.
        assert page["items"][0]["arrived_at"] is not None
        assert page["arrivals"] == []

    async def test_recently_arrived_leads_the_default_sort(
        self, client, user_headers, library, db
    ):
        """
        Something that turned up this morning leads the list even if it was
        asked for a year ago. That is the reason to open this page.
        """
        # Saved a week ago, and nothing has happened to it since.
        await save(
            client,
            user_headers,
            102,
            added_at=(utcnow() - timedelta(days=7)).isoformat(),
        )
        await save(client, user_headers, 101)
        await self._arrive(
            client,
            user_headers,
            db,
            101,
            available_at=utcnow() - timedelta(hours=1),
            added_at=utcnow() - timedelta(days=365),
        )

        page = await my_list(client, user_headers)
        assert [item["tmdb_id"] for item in page["items"]] == [101, 102]


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------


class TestRatings:
    async def test_rating_a_title(self, client, user_headers, library):
        response = await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": 2},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["value"] == 2

    @pytest.mark.parametrize("value", [-2, -1, 1, 2])
    async def test_all_four_levels_are_accepted(
        self, client, user_headers, library, value
    ):
        response = await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": value},
            headers=user_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["value"] == value

    @pytest.mark.parametrize("value", [0, 3, -3, 5])
    async def test_anything_else_is_refused(
        self, client, user_headers, library, value
    ):
        """
        There is no neutral rating: clearing one is a DELETE. A 0 that was
        quietly stored would make "Because you loved" have to exclude it.
        """
        response = await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": value},
            headers=user_headers,
        )
        assert response.status_code == 422

    async def test_rating_again_replaces_the_rating(
        self, client, user_headers, library, db
    ):
        for value in (1, -2):
            await client.put(
                "/api/me/ratings/101",
                params={"kind": "movie"},
                json={"value": value},
                headers=user_headers,
            )

        rows = (await db.scalars(select(Rating))).all()
        assert len(rows) == 1
        assert rows[0].value == -2

    async def test_clearing_a_rating(self, client, user_headers, library, db):
        await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": 2},
            headers=user_headers,
        )

        response = await client.delete(
            "/api/me/ratings/101", params={"kind": "movie"}, headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["value"] is None
        assert (await db.scalars(select(Rating))).all() == []

    async def test_clearing_a_rating_that_was_never_set_is_fine(
        self, client, user_headers, library
    ):
        response = await client.delete(
            "/api/me/ratings/101", params={"kind": "movie"}, headers=user_headers
        )
        assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# What the shared card shape carries
# ---------------------------------------------------------------------------


class TestCardFields:
    """
    `in_my_list` and `my_rating` are on TitleCard, which every list endpoint
    returns. If they only worked on My list, there would be no reason for them
    to be on the shared shape at all.
    """

    async def test_the_detail_page_knows_you_saved_it(
        self, client, user_headers, library
    ):
        await save(client, user_headers, 101)
        await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": 2},
            headers=user_headers,
        )

        response = await client.get(
            "/api/titles/101", params={"kind": "movie"}, headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["in_my_list"] is True
        assert response.json()["my_rating"] == 2

    async def test_the_detail_page_of_an_unsaved_title_says_so(
        self, client, user_headers, library
    ):
        response = await client.get(
            "/api/titles/101", params={"kind": "movie"}, headers=user_headers
        )
        assert response.json()["in_my_list"] is False
        assert response.json()["my_rating"] is None

    async def test_another_users_rating_is_not_yours(
        self, client, user_headers, library, make_user, auth_headers
    ):
        await save(client, user_headers, 101)
        await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": 2},
            headers=user_headers,
        )

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        response = await client.get(
            "/api/titles/101", params={"kind": "movie"}, headers=other
        )
        assert response.json()["in_my_list"] is False
        assert response.json()["my_rating"] is None

    async def test_the_browse_grid_carries_them_too(
        self, client, user_headers, library, fake_tmdb
    ):
        fake_tmdb.get(path="/genre/movie/list").respond(json={"genres": []})
        fake_tmdb.get(path="/discover/movie").respond(json={"results": []})
        await save(client, user_headers, 101)

        response = await client.get(
            "/api/browse/movie", params={"availability": "on"}, headers=user_headers
        )
        assert response.status_code == 200, response.text

        card = next(i for i in response.json()["items"] if i["tmdb_id"] == 101)
        assert card["in_my_list"] is True


class TestBecauseYouLoved:
    async def test_the_row_is_named_after_your_highest_rating(
        self, client, user_headers, library, fake_tmdb
    ):
        """
        Strongest rating first, most recent breaking the tie: Love beats a
        Like rated afterwards.
        """
        fake_tmdb.get(path="/trending/all/week").respond(json={"results": []})
        fake_tmdb.get(path="/genre/movie/list").respond(json={"genres": []})
        fake_tmdb.get(path="/genre/tv/list").respond(json={"genres": []})
        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())

        await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": 2},
            headers=user_headers,
        )
        await client.put(
            "/api/me/ratings/102",
            params={"kind": "movie"},
            json={"value": 1},
            headers=user_headers,
        )

        home = await client.get("/api/home", headers=user_headers)
        assert home.status_code == 200, home.text

        row = next(r for r in home.json()["rows"] if r["id"] == "loved")
        assert row["title"] == "Because you loved Ready Film"

    async def test_a_title_you_hated_never_seeds_the_row(
        self, client, user_headers, library, fake_tmdb
    ):
        """A row of more things like the thing you hated is not a feature."""
        fake_tmdb.get(path="/trending/all/week").respond(json={"results": []})
        fake_tmdb.get(path="/genre/movie/list").respond(json={"genres": []})
        fake_tmdb.get(path="/genre/tv/list").respond(json={"genres": []})
        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())

        await client.put(
            "/api/me/ratings/101",
            params={"kind": "movie"},
            json={"value": -2},
            headers=user_headers,
        )

        home = await client.get("/api/home", headers=user_headers)
        row = next(r for r in home.json()["rows"] if r["id"] == "loved")
        assert row["items"] == []
        assert row["title"] == "Because you loved"

    async def test_the_row_is_empty_before_you_rate_anything(
        self, client, user_headers, library, fake_tmdb
    ):
        fake_tmdb.get(path="/trending/all/week").respond(json={"results": []})
        fake_tmdb.get(path="/genre/movie/list").respond(json={"genres": []})
        fake_tmdb.get(path="/genre/tv/list").respond(json={"genres": []})
        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())

        home = await client.get("/api/home", headers=user_headers)
        row = next(r for r in home.json()["rows"] if r["id"] == "loved")
        assert row["items"] == []
