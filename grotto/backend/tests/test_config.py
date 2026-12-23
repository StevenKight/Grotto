"""
test_config.py

Tests for what the settings refuse.
"""

import pytest

from app.config import get_settings


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SECRET_KEY", "a-real-one")
    monkeypatch.setenv("STREAM_SIGNING_KEY", "another-real-one")
    # Not through the cache, which the rest of the app shares.
    return get_settings.__wrapped__


def test_production_starts_with_real_secrets(production):
    assert production().SECRET_KEY == "a-real-one"


@pytest.mark.parametrize("name", ["SECRET_KEY", "STREAM_SIGNING_KEY"])
@pytest.mark.parametrize("value", ["", "change_me_to_a_random_secret", "your_key_here"])
def test_production_refuses_an_example_secret(production, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        production()


@pytest.mark.parametrize(("value", "expected"), [("", None), ("4", 4)])
def test_a_quality_profile_can_be_left_empty(production, monkeypatch, value, expected):
    monkeypatch.setenv("SONARR_QUALITY_PROFILE_ID", value)
    assert production().SONARR_QUALITY_PROFILE_ID == expected
