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

from app.db.models import ListItem, Rating, utcnow
from app.services import known_titles
from app.services.indexer_check import checks
from app.services.library import Title, lookup_cache, snapshot_cache
from tests.conftest import (
    RADARR_URL,
    UNKNOWN_ID,
    radarr_movie,
    sonarr_episode,
    sonarr_series,
)


@pytest.fixture
async def library(fake_sonarr, fake_radarr):
    """
    A server with films in different states, so one list can cover every
    availability chip. 999 is on nobody's server: "not on server" and the banner.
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
    fake_sonarr(library=[sonarr_series(12, 81189, "Breaking Bad")])


async def save(client, headers, tmdb_id, namespace="movie", **params):
    return await client.put(
        f"/api/me/list/{namespace}-{tmdb_id}", params=params, headers=headers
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
        response = await client.put("/api/me/list/movie-603")
        assert response.status_code == 401

    async def test_rating_needs_a_token(self, client):
        response = await client.put(
            "/api/me/ratings/movie-603", json={"value": 2}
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
        assert [item["title_id"] for item in page["items"]] == ["movie-101"]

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
        saved = await save(client, user_headers, 101)

        response = await client.delete(
            "/api/me/list/movie-101", headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["in_my_list"] is False
        assert response.json()["added_at"] == saved.json()["added_at"]
        assert (await my_list(client, user_headers))["items"] == []

    async def test_removing_something_not_on_the_list_is_fine(
        self, client, user_headers, library
    ):
        response = await client.delete(
            "/api/me/list/movie-101", headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["added_at"] is None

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

        removed = await client.delete(
            "/api/me/list/movie-101", headers=user_headers
        )
        await save(client, user_headers, 101, added_at=removed.json()["added_at"])

        page = await my_list(client, user_headers)
        # Restored to the bottom, where it was, rather than the top.
        assert [item["title_id"] for item in page["items"]] == ["movie-102", "movie-101"]

    async def test_an_unknown_title_is_not_found(self, client, user_headers, library):
        assert (await save(client, user_headers, UNKNOWN_ID)).status_code == 404

    async def test_a_title_radarr_dropped_can_still_be_seen_and_removed(
        self, client, user_headers, library, mock_requests
    ):
        """The list keeps its own name for it, so it doesn't need Radarr."""
        await save(client, user_headers, 999)
        mock_requests.reset()
        snapshot_cache.clear()

        page = await my_list(client, user_headers)
        assert [item["title"] for item in page["items"]] == ["Inception"]
        response = await client.delete("/api/me/list/movie-999", headers=user_headers)
        assert response.status_code == 200

    async def test_a_title_in_neither_library_has_its_poster_looked_up_once(
        self, client, user_headers, fake_sonarr, fake_radarr, mock_requests
    ):
        poster = "https://image.example/poster.jpg"
        lookup = {
            "title": "Renamed Since",
            "year": 2010,
            "images": [{"coverType": "poster", "remoteUrl": poster}],
        }
        fake_radarr(library=[], lookup=lookup)
        fake_sonarr(library=[])
        await save(client, user_headers, 999)
        lookup_cache.clear()
        mock_requests.calls.reset()

        for _ in range(2):
            page = await my_list(client, user_headers)
            assert page["items"][0]["poster_path"] == poster
        lookups = [c for c in mock_requests.calls if "/movie/lookup/tmdb" in c.request.url]
        assert len(lookups) == 1

    async def test_a_failed_lookup_leaves_the_saved_name(
        self, client, user_headers, library, mock_requests
    ):
        await save(client, user_headers, 999)
        lookup_cache.clear()
        mock_requests.replace("GET", f"{RADARR_URL}/movie/lookup/tmdb", status=500)

        item = (await my_list(client, user_headers))["items"][0]
        assert (item["title"], item["poster_path"]) == ("Inception", None)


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
        assert (await save(client, user_headers, 81189, namespace="tv")).status_code == 200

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
        assert [item["title_id"] for item in page["items"]] == ["movie-999"]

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
        Only what is missing: everything else is here or on its way.
        """
        page = await my_list(client, user_headers)
        assert [r["title_id"] for r in page["requestable"]] == ["movie-999"]

    async def test_a_card_says_what_is_already_known_of_the_indexers(
        self, client, user_headers
    ):
        """So requesting from the card asks first. Nothing is queued from here."""
        title = Title(namespace="movie", external_id=999, kind="movie", title="Nowhere")
        await known_titles.save([title])
        await known_titles.mark(title.key, seen=False, at=utcnow())
        page = await my_list(client, user_headers)
        states = {item["title_id"]: item["indexer_state"] for item in page["items"]}
        assert states["movie-999"] == "not_found"
        assert states["movie-101"] is None
        assert checks.worker is None

    async def test_the_banner_ignores_the_filters(self, client, user_headers):
        """It is a statement about the list, so a chip must not change it."""
        page = await my_list(client, user_headers, availability="on")
        assert page["items"]
        assert [r["title_id"] for r in page["requestable"]] == ["movie-999"]

    async def test_sorting_a_to_z(self, client, user_headers):
        page = await my_list(client, user_headers, sort="az")
        titles = [item["title"] for item in page["items"]]
        assert titles == sorted(titles, key=str.casefold)


# ---------------------------------------------------------------------------
# Arrivals
# ---------------------------------------------------------------------------


class TestArrivals:
    @pytest.fixture(autouse=True)
    def _radarr(self, library, mock_requests):
        self.mock_requests = mock_requests

    async def _arrive(self, client, headers, db, tmdb_id, *, available_at, added_at):
        """Date the file Radarr has, and backdate when the title was saved."""
        self.mock_requests.replace(
            "GET",
            f"{RADARR_URL}/movie",
            json=[
                radarr_movie(
                    1, tmdb_id, "Ready Film", file_added=f"{available_at.isoformat()}Z"
                ),
                radarr_movie(2, 102, "Downloading Film", has_file=False),
            ],
        )
        snapshot_cache.expire()
        item = await db.scalar(select(ListItem).where(ListItem.external_id == tmdb_id))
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
        assert [item["title_id"] for item in page["arrivals"]] == ["movie-101"]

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

    async def test_a_show_that_arrived_stays_while_another_episode_downloads(
        self, client, user_headers, mock_requests, fake_sonarr, fake_radarr
    ):
        arrived = sonarr_episode(1, with_file_info=True)
        arrived["episodeFile"]["dateAdded"] = f"{utcnow().isoformat()}Z"
        mock_requests.reset()
        fake_radarr(library=[])
        fake_sonarr(
            library=[sonarr_series(12, 81189, "Breaking Bad", have=1, total=2)],
            episodes=[arrived, sonarr_episode(2, has_file=False)],
            queue=[
                {
                    "seriesId": 12,
                    "episodeId": 1002,
                    "status": "downloading",
                    "size": 100,
                    "sizeleft": 40,
                }
            ],
        )
        saved = (utcnow() - timedelta(days=30)).isoformat()
        await save(client, user_headers, 81189, namespace="tv", added_at=saved)
        snapshot_cache.expire()

        page = await my_list(client, user_headers)
        assert page["items"][0]["availability"]["status"] == "downloading"
        assert [item["title_id"] for item in page["arrivals"]] == ["tv-81189"]
        assert page["counts"] == {"all": 1, "on": 1, "coming": 1, "not_on_server": 0}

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
        assert [item["title_id"] for item in page["items"]] == ["movie-101", "movie-102"]


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------


class TestRatings:
    async def test_an_unknown_title_cannot_be_rated(self, client, user_headers, library):
        response = await client.put(
            f"/api/me/ratings/movie-{UNKNOWN_ID}", json={"value": 2}, headers=user_headers
        )
        assert response.status_code == 404

    async def test_rating_a_title(self, client, user_headers, library):
        response = await client.put(
            "/api/me/ratings/movie-101",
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
            "/api/me/ratings/movie-101",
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
            "/api/me/ratings/movie-101",
            json={"value": value},
            headers=user_headers,
        )
        assert response.status_code == 422

    async def test_rating_again_replaces_the_rating(
        self, client, user_headers, library, db
    ):
        for value in (1, -2):
            await client.put(
                "/api/me/ratings/movie-101",
                json={"value": value},
                headers=user_headers,
            )

        rows = (await db.scalars(select(Rating))).all()
        assert len(rows) == 1
        assert rows[0].value == -2

    async def test_clearing_a_rating(self, client, user_headers, library, db):
        await client.put(
            "/api/me/ratings/movie-101",
            json={"value": 2},
            headers=user_headers,
        )

        response = await client.delete(
            "/api/me/ratings/movie-101", headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["value"] is None
        assert (await db.scalars(select(Rating))).all() == []

    async def test_clearing_a_rating_that_was_never_set_is_fine(
        self, client, user_headers, library
    ):
        response = await client.delete(
            "/api/me/ratings/movie-101", headers=user_headers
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
            "/api/me/ratings/movie-101",
            json={"value": 2},
            headers=user_headers,
        )

        response = await client.get(
            "/api/titles/movie-101", headers=user_headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["in_my_list"] is True
        assert response.json()["my_rating"] == 2

    async def test_the_detail_page_of_an_unsaved_title_says_so(
        self, client, user_headers, library
    ):
        response = await client.get(
            "/api/titles/movie-101", headers=user_headers
        )
        assert response.json()["in_my_list"] is False
        assert response.json()["my_rating"] is None

    async def test_another_users_rating_is_not_yours(
        self, client, user_headers, library, make_user, auth_headers
    ):
        await save(client, user_headers, 101)
        await client.put(
            "/api/me/ratings/movie-101",
            json={"value": 2},
            headers=user_headers,
        )

        await make_user(email="other@example.com", username="other")
        other = await auth_headers("other@example.com")

        response = await client.get(
            "/api/titles/movie-101", headers=other
        )
        assert response.json()["in_my_list"] is False
        assert response.json()["my_rating"] is None

    async def test_the_browse_grid_carries_them_too(
        self, client, user_headers, library
    ):
        await save(client, user_headers, 101)

        response = await client.get(
            "/api/browse/movie", params={"availability": "on"}, headers=user_headers
        )
        assert response.status_code == 200, response.text

        card = next(i for i in response.json()["items"] if i["title_id"] == "movie-101")
        assert card["in_my_list"] is True


