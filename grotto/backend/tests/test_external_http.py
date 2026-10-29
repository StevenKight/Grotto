"""
test_external_http.py

Guards on the HTTP fakes themselves.

The riskiest code in Grotto is the part that reads Sonarr, Radarr, and TMDB,
so the test suite has to be able to fake all three with no live calls. These
tests pin that down: a stubbed call returns the canned payload, and an
unstubbed one fails instead of leaving the machine.
"""

import httpx
import pytest
import requests
import respx

from app.services.sonarr import SonarrClient
from tests.conftest import TMDB_URL


async def test_sonarr_client_reads_the_fake(fake_sonarr):
    fake_sonarr()

    library = SonarrClient().get_library_series()

    assert [s.title for s in library] == ["Breaking Bad"]
    assert library[0].tvdb_id == 81189


async def test_unregistered_sonarr_call_fails_instead_of_reaching_the_network(
    mock_requests,
):
    with pytest.raises(requests.exceptions.ConnectionError):
        SonarrClient().get_quality_profiles()


async def test_tmdb_calls_are_intercepted(fake_tmdb):
    fake_tmdb.get("/movie/603").respond(
        json={"id": 603, "title": "The Matrix", "release_date": "1999-03-30"}
    )

    async with httpx.AsyncClient() as client:
        response = await client.get(f"{TMDB_URL}/movie/603")

    assert response.status_code == 200
    assert response.json()["title"] == "The Matrix"


async def test_unregistered_tmdb_call_fails_instead_of_reaching_the_network(fake_tmdb):
    async with httpx.AsyncClient() as client:
        with pytest.raises(respx.models.AllMockedAssertionError):
            await client.get(f"{TMDB_URL}/tv/1396")
