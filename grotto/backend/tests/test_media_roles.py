"""
test_media_roles.py

Tests that the media routes read from faked Sonarr and Radarr instances, and
that removing a library item — which can delete files off the disk — is
restricted to admin accounts.

Nothing here touches a real Sonarr or Radarr: the fixtures intercept every
HTTP call, and an unregistered one fails the test.
"""

from tests.conftest import RADARR_LIBRARY, SONARR_LIBRARY


async def test_library_reads_from_both_backends(
    client, user_headers, fake_sonarr, fake_radarr
):
    fake_sonarr()
    fake_radarr()

    response = await client.get("/api/media/library", headers=user_headers)

    assert response.status_code == 200, response.text
    titles = [item["title"] for item in response.json()]
    assert titles == ["Breaking Bad", "The Matrix"]

    series = next(i for i in response.json() if i["media_type"] == "series")
    assert series["external_id"] == SONARR_LIBRARY[0]["tvdbId"]
    assert series["download_status"] is None

    movie = next(i for i in response.json() if i["media_type"] == "movie")
    assert movie["external_id"] == RADARR_LIBRARY[0]["tmdbId"]


async def test_library_surfaces_queue_progress(
    client, user_headers, fake_sonarr, fake_radarr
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

    response = await client.get("/api/media/library", headers=user_headers)

    assert response.status_code == 200, response.text
    series = next(i for i in response.json() if i["media_type"] == "series")
    assert series["download_status"]["status"] == "downloading"
    assert series["download_status"]["size_remaining"] == 250.0


async def test_remove_is_forbidden_for_regular_users(
    client, user_headers, fake_sonarr, mock_requests
):
    fake_sonarr()

    response = await client.post(
        "/api/media/remove",
        json={"media_type": "series", "id": 12, "delete_files": True},
        headers=user_headers,
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "This action requires an admin account"
    # The role check runs before anything reaches Sonarr.
    assert not mock_requests.calls


async def test_remove_requires_authentication(client, fake_sonarr, mock_requests):
    fake_sonarr()

    response = await client.post(
        "/api/media/remove", json={"media_type": "series", "id": 12}
    )

    assert response.status_code == 401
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
