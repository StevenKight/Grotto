"""
test_auth.py

Tests for the auth changes this slice brings in: 15-minute access tokens, the
rotating refresh cookie, hashed and expiring password reset tokens, role
assignment, and rate limiting.
"""

from datetime import UTC, datetime, timedelta

import pytest
from jose import jwt
from sqlalchemy import select

from app.config import get_settings
from app.db.models import RefreshToken, utcnow
from tests.conftest import PASSWORD, TEST_HOST

settings = get_settings()
COOKIE = settings.REFRESH_COOKIE_NAME


def decode(token: str) -> dict:
    """Decode an access token with the test signing key."""
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])


def set_refresh_cookie(client, value: str) -> None:
    """
    Replace whatever is in the client's cookie jar with a specific token.

    Clearing first matters: leaving two cookies of the same name in the jar
    would send both and make it ambiguous which one the server read.
    """
    client.cookies.clear()
    client.cookies.set(
        COOKIE, value, domain=TEST_HOST, path=settings.REFRESH_COOKIE_PATH
    )


# ---------------------------------------------------------------------------
# Registration and roles
# ---------------------------------------------------------------------------


async def test_first_registered_user_is_admin(client):
    first = await client.post(
        "/api/auth/register",
        json={"email": "owner@example.com", "username": "owner", "password": PASSWORD},
    )
    assert first.status_code == 200, first.text
    assert first.json()["role"] == "admin"

    second = await client.post(
        "/api/auth/register",
        json={"email": "guest@example.com", "username": "guest", "password": PASSWORD},
    )
    assert second.status_code == 200, second.text
    assert second.json()["role"] == "user"


async def test_register_rejects_duplicate_email_and_username(client):
    await client.post(
        "/api/auth/register",
        json={"email": "dupe@example.com", "username": "dupe", "password": PASSWORD},
    )

    same_email = await client.post(
        "/api/auth/register",
        json={"email": "dupe@example.com", "username": "other", "password": PASSWORD},
    )
    assert same_email.status_code == 400
    assert same_email.json()["detail"] == "Email already registered"

    same_username = await client.post(
        "/api/auth/register",
        json={"email": "other@example.com", "username": "dupe", "password": PASSWORD},
    )
    assert same_username.status_code == 400
    assert same_username.json()["detail"] == "Username already taken"


# ---------------------------------------------------------------------------
# Login and access tokens
# ---------------------------------------------------------------------------


async def test_login_returns_access_token_and_sets_refresh_cookie(client, make_user):
    await make_user(email="watcher@example.com", username="watcher")

    response = await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token_type"] == "bearer"
    assert response.cookies.get(COOKIE)

    cookie_header = response.headers["set-cookie"]
    assert "HttpOnly" in cookie_header
    assert f"Path={settings.REFRESH_COOKIE_PATH}" in cookie_header


async def test_access_token_carries_role_and_expires_in_fifteen_minutes(
    client, make_user, auth_headers
):
    await make_user(email="watcher@example.com", username="watcher")
    headers = await auth_headers("watcher@example.com")

    payload = decode(headers["Authorization"].removeprefix("Bearer "))
    assert payload["sub"] == "watcher@example.com"
    assert payload["role"] == "user"

    expires_in = datetime.fromtimestamp(payload["exp"], tz=UTC) - datetime.now(
        UTC
    )
    assert timedelta(minutes=14) < expires_in <= timedelta(minutes=15)


async def test_login_with_wrong_password_is_unauthorized(client, make_user):
    await make_user(email="watcher@example.com", username="watcher")

    response = await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": "not-the-password"},
    )

    assert response.status_code == 401
    assert response.cookies.get(COOKIE) is None


async def test_me_requires_a_valid_token(client, make_user, auth_headers):
    await make_user(email="watcher@example.com", username="watcher")

    anonymous = await client.get("/api/auth/me")
    assert anonymous.status_code == 401

    garbage = await client.get(
        "/api/auth/me", headers={"Authorization": "Bearer not-a-jwt"}
    )
    assert garbage.status_code == 401

    headers = await auth_headers("watcher@example.com")
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == "watcher@example.com"


# ---------------------------------------------------------------------------
# Refresh tokens
# ---------------------------------------------------------------------------


async def test_refresh_issues_a_new_access_token_and_rotates_the_cookie(
    client, make_user
):
    await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )
    original_cookie = client.cookies.get(COOKIE)

    response = await client.post("/api/auth/refresh")

    assert response.status_code == 200, response.text
    assert decode(response.json()["access_token"])["sub"] == "watcher@example.com"
    assert client.cookies.get(COOKIE) != original_cookie


async def test_refresh_without_a_cookie_is_unauthorized(client):
    response = await client.post("/api/auth/refresh")

    assert response.status_code == 401
    assert response.json()["detail"] == "No refresh token provided"


async def test_reusing_a_refresh_token_revokes_every_token(client, db, make_user):
    user = await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )
    stolen = client.cookies.get(COOKIE)

    # The legitimate client refreshes, which revokes the token above.
    first = await client.post("/api/auth/refresh")
    assert first.status_code == 200
    rotated = client.cookies.get(COOKIE)

    # Later, someone replays the old cookie.
    redeemed = await db.scalar(
        select(RefreshToken).filter(RefreshToken.revoked_at.is_not(None))
    )
    redeemed.revoked_at = utcnow() - timedelta(minutes=1)
    await db.commit()
    set_refresh_cookie(client, stolen)
    replay = await client.post("/api/auth/refresh")
    assert replay.status_code == 401
    assert replay.json()["detail"] == "Refresh token has already been used"

    # The whole family is burned, so even the good token no longer works.
    set_refresh_cookie(client, rotated)
    after = await client.post("/api/auth/refresh")
    assert after.status_code == 401

    result = await db.execute(
        select(RefreshToken).filter(RefreshToken.user_id == user.id)
    )
    assert result.scalars().all() == []


async def test_two_tabs_refreshing_at_once_both_stay_signed_in(client, make_user):
    await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )
    shared = client.cookies.get(COOKIE)

    assert (await client.post("/api/auth/refresh")).status_code == 200
    first = client.cookies.get(COOKIE)
    set_refresh_cookie(client, shared)
    assert (await client.post("/api/auth/refresh")).status_code == 200

    set_refresh_cookie(client, first)
    assert (await client.post("/api/auth/refresh")).status_code == 200


async def test_refresh_rejects_an_expired_token(client, db, make_user):
    user = await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )

    result = await db.execute(
        select(RefreshToken).filter(RefreshToken.user_id == user.id)
    )
    stored = result.scalar_one()
    stored.expires_at = utcnow() - timedelta(seconds=1)
    await db.commit()

    response = await client.post("/api/auth/refresh")

    assert response.status_code == 401
    assert response.json()["detail"] == "Refresh token has expired"


async def test_logout_revokes_the_refresh_token(client, make_user):
    await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )
    token = client.cookies.get(COOKIE)

    logout = await client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert client.cookies.get(COOKIE) is None

    # Even with the cookie put back by hand, the token is dead.
    set_refresh_cookie(client, token)
    response = await client.post("/api/auth/refresh")
    assert response.status_code == 401

    # Logging out again is harmless.
    assert (await client.post("/api/auth/logout")).status_code == 200


# ---------------------------------------------------------------------------
# Password reset
# ---------------------------------------------------------------------------


async def test_request_password_reset_stores_a_hashed_token(client, db, make_user):
    user = await make_user(email="watcher@example.com", username="watcher")

    response = await client.post(
        "/api/auth/request-password-reset", json={"email": "watcher@example.com"}
    )

    assert response.status_code == 200
    await db.refresh(user)
    assert user.reset_token_hash is not None
    assert len(user.reset_token_hash) == 64  # hex-encoded SHA-256
    assert user.reset_token_expires_at > utcnow()


async def test_request_password_reset_hides_whether_the_account_exists(client):
    known = await client.post(
        "/api/auth/request-password-reset", json={"email": "nobody@example.com"}
    )

    assert known.status_code == 200
    assert "If an account exists" in known.json()["message"]


async def test_reset_password_accepts_a_valid_token_once(client, db, make_user):
    user = await make_user(email="watcher@example.com", username="watcher")
    token = user.generate_reset_token(60)
    await db.commit()

    response = await client.post(
        "/api/auth/reset-password",
        json={"token": token, "new_password": "a-brand-new-password"},
    )
    assert response.status_code == 200, response.text

    # The new password works and the old one doesn't.
    assert (
        await client.post(
            "/api/auth/login",
            json={"email": "watcher@example.com", "password": "a-brand-new-password"},
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/auth/login",
            json={"email": "watcher@example.com", "password": PASSWORD},
        )
    ).status_code == 401

    # The token is single use.
    replay = await client.post(
        "/api/auth/reset-password",
        json={"token": token, "new_password": "another-password"},
    )
    assert replay.status_code == 400


async def test_reset_password_rejects_an_expired_token(client, db, make_user):
    user = await make_user(email="watcher@example.com", username="watcher")
    token = user.generate_reset_token(60)
    user.reset_token_expires_at = utcnow() - timedelta(minutes=1)
    await db.commit()

    response = await client.post(
        "/api/auth/reset-password",
        json={"token": token, "new_password": "a-brand-new-password"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid or expired reset token"


async def test_reset_password_rejects_an_unknown_token(client, make_user):
    await make_user(email="watcher@example.com", username="watcher")

    response = await client.post(
        "/api/auth/reset-password",
        json={"token": "never-issued", "new_password": "a-brand-new-password"},
    )

    assert response.status_code == 400


async def test_reset_password_cuts_off_existing_sessions(client, db, make_user):
    user = await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )

    token = user.generate_reset_token(60)
    await db.commit()
    await client.post(
        "/api/auth/reset-password",
        json={"token": token, "new_password": "a-brand-new-password"},
    )

    response = await client.post("/api/auth/refresh")
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


async def test_login_is_rate_limited(client, make_user, monkeypatch):
    from app.services.rate_limit import login_rate_limit

    await make_user(email="watcher@example.com", username="watcher")
    monkeypatch.setattr(login_rate_limit, "limit", 2)

    credentials = {"email": "watcher@example.com", "password": "wrong"}
    assert (await client.post("/api/auth/login", json=credentials)).status_code == 401
    assert (await client.post("/api/auth/login", json=credentials)).status_code == 401

    throttled = await client.post("/api/auth/login", json=credentials)
    assert throttled.status_code == 429
    assert "Retry-After" in throttled.headers


async def test_a_made_up_address_doesnt_get_around_the_limit(
    client, make_user, monkeypatch
):
    from app.services.rate_limit import login_rate_limit

    monkeypatch.setattr(login_rate_limit, "limit", 2)
    statuses = [
        (
            await client.post(
                "/api/auth/login",
                json={"email": "watcher@example.com", "password": "wrong"},
                # What nginx sends on: the client's own entry comes first.
                headers={
                    "X-Forwarded-For": f"10.0.0.{n}, 192.168.1.50",
                    "X-Real-IP": "192.168.1.50",
                },
            )
        ).status_code
        for n in range(3)
    ]
    assert statuses == [401, 401, 429]


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/auth/request-password-reset", {"email": "watcher@example.com"}),
        ("/api/auth/reset-password", {"token": "x", "new_password": "y" * 12}),
    ],
)
async def test_password_reset_routes_are_rate_limited(
    client, make_user, monkeypatch, path, body
):
    from app.services.rate_limit import password_reset_rate_limit

    await make_user(email="watcher@example.com", username="watcher")
    monkeypatch.setattr(password_reset_rate_limit, "limit", 1)

    await client.post(path, json=body)
    throttled = await client.post(path, json=body)
    assert throttled.status_code == 429
