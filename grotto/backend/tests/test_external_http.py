"""
test_external_http.py

Guards on the HTTP fakes themselves.

The riskiest code in Grotto is the part that reads Sonarr and Radarr, so
the test suite has to be able to fake both with no live calls. These
tests pin that down: a stubbed call returns the canned payload, and an
unstubbed one fails instead of leaving the machine.
"""

import pytest
import requests

from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient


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


async def test_the_whole_queue_is_asked_for(fake_sonarr, fake_radarr, mock_requests):
    fake_sonarr()
    fake_radarr()

    SonarrClient().get_queue()
    RadarrClient().get_queue()

    sizes = [int(call.request.params["pageSize"]) for call in mock_requests.calls]
    assert sizes == [10000, 10000]
