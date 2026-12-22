"""
test_media_roles.py

Tests that the media routes read from faked Sonarr and Radarr instances, and
that all of them are admin-only.

The whole of /media/* is an admin window onto Sonarr and Radarr as they
actually are. Ordinary users never need it - their screens read TMDB metadata
joined with the availability snapshot, and asking for a title is POST
/requests - so the role check is the contract these tests hold onto.

Nothing here touches a real Sonarr or Radarr: the fixtures intercept every
HTTP call, and an unregistered one fails the test.
"""

import pytest

from tests.conftest import RADARR_LIBRARY, SONARR_LIBRARY

# Every route under /media, as (method, path, body).
MEDIA_ROUTES = [
    ("GET", "/api/media/library", None),
    ("GET", "/api/media/search?term=matrix", None),
    ("GET", "/api/media/library/series/12", None),
    ("POST", "/api/media/remove", {"media_type": "series", "id": 12}),
]


async def test_library_reads_from_both_backends(
    client, admin_headers, fake_sonarr, fake_radarr
):
    fake_sonarr()
    fake_radarr()

    response = await client.get("/api/media/library", headers=admin_headers)

    assert response.status_code == 200, response.text
    titles = [item["title"] for item in response.json()]
    assert titles == ["Breaking Bad", "The Matrix"]

    series = next(i for i in response.json() if i["media_type"] == "series")
    assert series["external_id"] == SONARR_LIBRARY[0]["tvdbId"]
    assert series["download_status"] is None

    movie = next(i for i in response.json() if i["media_type"] == "movie")
    assert movie["external_id"] == RADARR_LIBRARY[0]["tmdbId"]


async def test_library_surfaces_queue_progress(
    client, admin_headers, fake_sonarr, fake_radarr
):
    fake_radarr()
    fake_sonarr(
        queue=[
            {
                "seriesId": 12,
                "status": "downloading",
                "trackedDownloadState": "downloading",
                "trackedDownloadStatus": "ok",
                "title": "Breaking Bad S01E02",
                "size": 1000.0,
                "sizeleft": 250.0,
                "timeleft": "00:04:00",
                "protocol": "torrent",
            }
        ]
    )

    response = await client.get("/api/media/library", headers=admin_headers)

    assert response.status_code == 200, response.text
    series = next(i for i in response.json() if i["media_type"] == "series")
    assert series["download_status"]["status"] == "downloading"
    assert series["download_status"]["size_remaining"] == 250.0


@pytest.mark.parametrize(("method", "path", "body"), MEDIA_ROUTES)
async def test_every_media_route_is_admin_only(
    client, user_headers, fake_sonarr, fake_radarr, mock_requests, method, path, body
):
    """
    A signed-in user is not enough for any of these.

    They report Sonarr/Radarr's own metadata, which contradicts the
    TMDB-only rule, and one of them deletes files.
    """
    fake_sonarr()
    fake_radarr()

    response = await client.request(method, path, json=body, headers=user_headers)

    assert response.status_code == 403
    assert response.json()["detail"] == "This action requires an admin account"
    # The role check runs before anything reaches Sonarr or Radarr.
    assert not mock_requests.calls


@pytest.mark.parametrize(("method", "path", "body"), MEDIA_ROUTES)
async def test_every_media_route_requires_a_token(
    client, fake_sonarr, mock_requests, method, path, body
):
    fake_sonarr()

    response = await client.request(method, path, json=body)

    assert response.status_code == 401
    assert not mock_requests.calls


async def test_adding_by_search_is_gone(client, admin_headers, mock_requests):
    """
    /media/add is retired in favour of POST /requests.

    It re-ran a text search to find what to add, which could add the wrong
    title outright; requests add by id, record who asked, and apply a quota.
    Even an admin doesn't get the old route back.
    """
    response = await client.post(
        "/api/media/add",
        json={"media_type": "movie", "term": "matrix", "external_id": 603},
        headers=admin_headers,
    )

    assert response.status_code == 404
    assert not mock_requests.calls


async def test_admin_can_remove_a_series(
    client, admin_headers, fake_sonarr, fake_radarr, mock_requests
):
    fake_sonarr()
    fake_radarr()

    response = await client.post(
        "/api/media/remove",
        json={"media_type": "series", "id": 12, "delete_files": True},
        headers=admin_headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Removed 'Breaking Bad' from the library"

    deletes = [c for c in mock_requests.calls if c.request.method == "DELETE"]
    assert len(deletes) == 1
    assert "/series/12" in deletes[0].request.url
    assert "deleteFiles=True" in deletes[0].request.url


async def test_admin_remove_of_unknown_id_is_not_found(
    client, admin_headers, fake_sonarr, fake_radarr
):
    fake_sonarr()
    fake_radarr()

    response = await client.post(
        "/api/media/remove",
        json={"media_type": "series", "id": 999},
        headers=admin_headers,
    )

    assert response.status_code == 404


async def test_a_library_that_is_down_is_a_502(client, admin_headers, mock_requests):
    """Nothing is registered, so every connection is refused."""
    response = await client.get("/api/media/library", headers=admin_headers)
    assert response.status_code == 502


class TestLibraryIdentifiers:
    """
    /media/library has to say how to reach a title elsewhere in Grotto.

    external_id is whichever id the backend is keyed by - TVDB for a series,
    TMDB for a movie - and the one title ids are made from. A series' tmdb_id
    names a different show there.
    """

    async def test_series_carries_its_tmdb_id_separately(
        self, client, admin_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr()
        fake_radarr(library=[])

        response = await client.get("/api/media/library", headers=admin_headers)
        assert response.status_code == 200, response.text

        series = next(i for i in response.json() if i["media_type"] == "series")
        assert series["external_id"] == 81189  # TVDB, as in "tv-81189"
        assert series["tmdb_id"] == 1396

    async def test_movie_reports_the_same_id_in_both(
        self, client, admin_headers, fake_sonarr, fake_radarr
    ):
        fake_sonarr(library=[])
        fake_radarr()

        response = await client.get("/api/media/library", headers=admin_headers)
        movie = next(i for i in response.json() if i["media_type"] == "movie")
        assert movie["external_id"] == movie["tmdb_id"] == 603

    async def test_a_series_without_a_tmdb_id_reports_none(
        self, client, admin_headers, fake_sonarr, fake_radarr
    ):
        """Older Sonarr versions don't track one, and None is the honest answer."""
        fake_sonarr(library=[{**SONARR_LIBRARY[0], "tmdbId": 0}])
        fake_radarr(library=[])

        response = await client.get("/api/media/library", headers=admin_headers)
        series = next(i for i in response.json() if i["media_type"] == "series")
        assert series["tmdb_id"] is None
