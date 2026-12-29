"""
test_auth.py

Tests for the auth changes this slice brings in: 15-minute access tokens, the
rotating refresh cookie, role assignment, and rate limiting.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException, Response
from jose import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

import manage
from app.config import get_settings
from app.db.database import get_db
from app.db.models import RefreshToken, User, utcnow
from app.routes import auth as auth_routes
from app.schemas.auth import LoginRequest
from app.services.auth import (
    issue_refresh_token,
    revoke_user_refresh_tokens,
    rotate_refresh_token,
)
from manage import _set_password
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


async def test_closed_sign_up_only_lets_the_first_account_in(client, monkeypatch):
    monkeypatch.setattr(settings, "SIGNUP_OPEN", False)
    owner = {"email": "owner@example.com", "username": "owner", "password": PASSWORD}

    first = await client.post("/api/auth/register", json=owner)
    assert first.status_code == 200, first.text
    assert first.json()["role"] == "admin"

    stranger = await client.post(
        "/api/auth/register",
        json={"email": "guest@example.com", "username": "guest", "password": PASSWORD},
    )
    assert stranger.status_code == 403
    assert "Sign-up is closed" in stranger.json()["detail"]

    # The same answer for a taken email, so it doesn't show who has an account.
    taken = await client.post("/api/auth/register", json=owner)
    assert taken.status_code == 403
    assert taken.json() == stranger.json()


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
    second = await client.post("/api/auth/refresh")
    assert second.status_code == 200
    # A cookie of its own would be a lasting session for whoever copied one.
    assert "set-cookie" not in second.headers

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


async def test_logout_with_a_redeemed_token_ends_every_session(client, make_user):
    """Somebody else may have redeemed a copy of it."""
    await make_user(email="watcher@example.com", username="watcher")
    await client.post(
        "/api/auth/login",
        json={"email": "watcher@example.com", "password": PASSWORD},
    )
    mine = client.cookies.get(COOKIE)
    await client.post("/api/auth/refresh")
    theirs = client.cookies.get(COOKIE)

    set_refresh_cookie(client, mine)
    assert (await client.post("/api/auth/logout")).status_code == 200
    set_refresh_cookie(client, theirs)
    assert (await client.post("/api/auth/refresh")).status_code == 401


async def test_only_one_of_many_refreshes_at_once_gets_a_new_token(postgres_sessions):
    """On Postgres, because SQLite ignores the lock this is about."""
    async with postgres_sessions() as session:
        user = User(email="a@b.c", username="a", hashed_password="x")
        session.add(user)
        await session.flush()
        token = await issue_refresh_token(session, user)
        await session.commit()

    async def refresh():
        async with postgres_sessions() as session:
            _, new_token = await rotate_refresh_token(session, token)
            await asyncio.sleep(0.05)
            await session.commit()
            return new_token

    answers = await asyncio.gather(*(refresh() for _ in range(6)))
    assert sum(answer is not None for answer in answers) == 1


async def test_a_refresh_under_way_doesnt_outlive_ending_every_session(
    postgres_sessions,
):
    """On Postgres, because SQLite in memory has only one connection."""
    async with postgres_sessions() as session:
        user = User(email="a@b.c", username="a", hashed_password="x")
        session.add(user)
        await session.flush()
        token = await issue_refresh_token(session, user)
        await session.commit()

    async def end_every_session():
        async with postgres_sessions() as session:
            await revoke_user_refresh_tokens(session, user.id)
            await session.commit()

    async with postgres_sessions() as session:
        await rotate_refresh_token(session, token)
        await session.flush()
        ending = asyncio.create_task(end_every_session())
        await asyncio.sleep(0.2)  # It waits for the row this refresh holds.
        assert not ending.done()
        await session.commit()
    await ending

    async with postgres_sessions() as session:
        assert (await session.execute(select(RefreshToken))).first() is None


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


# ---------------------------------------------------------------------------
# Setting a password from the command line
# ---------------------------------------------------------------------------


async def test_setting_a_password_ends_the_old_sessions(client, db, make_user):
    await make_user(email="watcher@example.com", username="watcher")
    old = {"email": "watcher@example.com", "password": PASSWORD}
    await client.post("/api/auth/login", json=old)

    assert await _set_password(db, "watcher@example.com", "a-new-password")

    assert (await client.post("/api/auth/refresh")).status_code == 401
    assert (await client.post("/api/auth/login", json=old)).status_code == 401
    new = {**old, "password": "a-new-password"}
    assert (await client.post("/api/auth/login", json=new)).status_code == 200


@pytest.mark.parametrize("first", ["sign-in", "new password"])
async def test_a_sign_in_doesnt_survive_a_password_set_meanwhile(
    postgres_sessions, monkeypatch, first
):
    """On Postgres, because SQLite ignores the lock this is about."""
    async with postgres_sessions() as session:
        user = User(email="a@b.c", username="a")
        user.set_password(PASSWORD)
        session.add(user)
        await session.commit()

    async def sign_in():
        # autoflush off, like the app's own sessions.
        async with postgres_sessions(autoflush=False) as session:
            data = LoginRequest(email="a@b.c", password=PASSWORD)
            await auth_routes.login(data, Response(), session)

    async def set_password():
        async with postgres_sessions(autoflush=False) as session:
            await _set_password(session, "a@b.c", "a-new-password")

    # The second one starts when the first is about to commit.
    if first == "sign-in":
        module, step, running, other = (
            auth_routes, "issue_refresh_token", sign_in, set_password
        )
    else:
        module, step, running, other = (
            manage, "revoke_user_refresh_tokens", set_password, sign_in
        )
    original = getattr(module, step)
    started = []

    async def then_the_other(*args):
        result = await original(*args)
        started.append(asyncio.create_task(other()))
        await asyncio.sleep(0.3)
        return result

    monkeypatch.setattr(module, step, then_the_other)
    await running()
    if first == "sign-in":
        await started[0]
    else:
        with pytest.raises(HTTPException) as refused:
            await started[0]
        assert refused.value.status_code == 401

    async with postgres_sessions() as session:
        assert (await session.execute(select(RefreshToken))).first() is None


async def test_setting_a_password_needs_a_known_email(db):
    assert not await _set_password(db, "nobody@example.com", "a-new-password")


async def test_capitals_in_an_email_do_not_matter(client, db):
    body = {"email": "Bob@X.com", "username": "bob", "password": PASSWORD}
    registered = await client.post("/api/auth/register", json=body)
    assert registered.json()["email"] == "bob@x.com"

    for email in ("bob@x.com", "BOB@x.COM"):
        login = await client.post(
            "/api/auth/login", json={"email": email, "password": PASSWORD}
        )
        assert login.status_code == 200, login.text

    again = await client.post(
        "/api/auth/register", json={**body, "email": "bOb@x.com", "username": "bob2"}
    )
    assert again.status_code == 400
    assert again.json()["detail"] == "Email already registered"

    assert await _set_password(db, "BOB@X.com", "a-new-password")


# Not async: the command calls asyncio.run itself.
@pytest.mark.parametrize(
    "email,password",
    [("me@localhost", "a-long-password"), ("me@example.com", "short")],
)
def test_createsuperuser_refuses_what_sign_in_would(email, password):
    args = ["createsuperuser", "--email", email, "--username", "me", "--password", password]
    result = CliRunner().invoke(manage.app, args)

    assert result.exit_code == 2  # refused; a database failure exits 1
    assert password not in result.output


def test_createsuperuser_exits_non_zero_when_nothing_was_made(monkeypatch):
    async def nothing(*args):
        return False

    monkeypatch.setattr(manage, "_create_superuser_async", nothing)
    args = ["createsuperuser", "--email", "me@example.com", "--username", "me"]
    result = CliRunner().invoke(manage.app, [*args, "--password", PASSWORD])

    assert result.exit_code == 1


async def test_creating_a_superuser_says_whether_it_did(session_factory, monkeypatch):
    monkeypatch.setattr(manage, "AsyncSessionLocal", session_factory)

    assert await manage._create_superuser_async("me@example.com", "me", PASSWORD) is True
    assert await manage._create_superuser_async("me@example.com", "me", PASSWORD) is False
    async with session_factory() as session:
        assert (await session.scalars(select(User))).one().is_admin


async def test_signing_in_deletes_only_your_own_expired_tokens(client, db, make_user):
    mine = await make_user(email="watcher@example.com", username="watcher")
    other = await make_user(email="other@example.com", username="other")
    past, future = utcnow() - timedelta(days=1), utcnow() + timedelta(days=1)
    db.add_all(
        [
            RefreshToken(user_id=mine.id, token_hash="expired", expires_at=past),
            RefreshToken(
                user_id=mine.id, token_hash="revoked", expires_at=future, revoked_at=past
            ),
            RefreshToken(user_id=other.id, token_hash="theirs", expires_at=past),
        ]
    )
    await db.commit()

    await client.post(
        "/api/auth/login", json={"email": "watcher@example.com", "password": PASSWORD}
    )

    left = set(await db.scalars(select(RefreshToken.token_hash)))
    assert "expired" not in left
    assert {"revoked", "theirs"} < left


@pytest.mark.parametrize("field,value", [("username", ""), ("password", "short")])
async def test_register_needs_a_name_and_a_long_enough_password(client, field, value):
    body = {"email": "new@example.com", "username": "new", "password": PASSWORD, field: value}
    assert (await client.post("/api/auth/register", json=body)).status_code == 422


async def test_a_refused_request_is_not_logged_as_a_database_error(
    monkeypatch, caplog
):
    """Driven directly, because the `client` fixture replaces `get_db`."""
    rollbacks = []

    async def rollback(self):
        rollbacks.append(self)

    monkeypatch.setattr(AsyncSession, "rollback", rollback)
    sessions = get_db()
    session = await anext(sessions)

    with pytest.raises(HTTPException) as raised:
        await sessions.athrow(HTTPException(401, "Token expired"))

    assert raised.value.status_code == 401
    assert rollbacks == [session]
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
