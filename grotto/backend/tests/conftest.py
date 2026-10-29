"""
conftest.py

Shared test fixtures.

Three things are set up here:

- **Environment.** Test settings are written into ``os.environ`` before any
  ``app`` module is imported, so the app reads a throwaway SQLite URL and test
  credentials instead of the real ``.env``.
- **Database.** An in-memory async SQLite database, created from the model
  metadata and torn down per test. Production schema still comes from Alembic;
  tests don't run migrations.
- **HTTP fakes.** Sonarr and Radarr (which use ``requests``) are faked with
  ``responses``, and TMDB (``httpx``) with ``respx``. Both are strict: an
  unregistered request fails the test rather than reaching the network, so no
  test can ever talk to a live service.
"""

import os

# Must happen before importing anything from app: config reads the
# environment at import time, and load_dotenv() won't override what's set.
os.environ.update(
    {
        "ENVIRONMENT": "testing",
        "TEST_DATABASE_URL": "sqlite+aiosqlite:///:memory:",
        "SECRET_KEY": "test-secret-key",
        "SONARR_HOST": "sonarr.test",
        "SONARR_PORT": "8989",
        "SONARR_API_KEY": "test-sonarr-key",
        "RADARR_HOST": "radarr.test",
        "RADARR_PORT": "7878",
        "RADARR_API_KEY": "test-radarr-key",
        "TMDB_API_KEY": "test-tmdb-key",
        # Generous limits so ordinary tests aren't throttled. The rate limit
        # test tightens them itself.
        "LOGIN_RATE_LIMIT": "1000",
        "REGISTER_RATE_LIMIT": "1000",
        "PASSWORD_RESET_RATE_LIMIT": "1000",
    }
)

import httpx  # noqa: E402
import pytest  # noqa: E402
import responses as responses_lib  # noqa: E402
import respx  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.db.database import Base, get_db  # noqa: E402
from app.db.models import ROLE_ADMIN, User  # noqa: E402
from app.main import app  # noqa: E402
from app.services.rate_limit import ALL_LIMITERS  # noqa: E402

SONARR_URL = "http://sonarr.test:8989/api/v3"
RADARR_URL = "http://radarr.test:7878/api/v3"
TMDB_URL = "https://api.themoviedb.org/3"

# The test client's origin. It needs a dot in it: http.cookiejar refuses to
# send a cookie whose domain was set by hand for a dotless host, which would
# make the refresh token flow untestable.
TEST_HOST = "grotto.test"
BASE_URL = f"http://{TEST_HOST}"


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


@pytest.fixture
async def engine():
    """An in-memory SQLite engine with the schema built from the models."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session_factory(engine):
    """Session maker bound to the test engine."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
async def db(session_factory):
    """A session for tests that need to touch the database directly."""
    async with session_factory() as session:
        yield session


@pytest.fixture
async def client(session_factory):
    """
    An HTTP client bound to the app, with the database dependency overridden.

    Cookies persist across requests on this client, which is what makes the
    refresh flow testable end to end.
    """

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as c:
        yield c
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Users and auth helpers
# ---------------------------------------------------------------------------

PASSWORD = "test-password"


@pytest.fixture
async def make_user(db):
    """
    Factory that writes a user straight to the database.

    Bypasses the register route, so tests can create an admin without caring
    about who registered first.
    """

    async def _make_user(
        email: str = "user@example.com",
        username: str = "user",
        password: str = PASSWORD,
        role: str = "user",
    ) -> User:
        user = User(email=email, username=username, role=role)
        user.set_password(password)
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user

    return _make_user


@pytest.fixture
async def auth_headers(client):
    """
    Factory that logs a user in and returns their Authorization header.

    Logging in also leaves the refresh cookie on the client.
    """

    async def _auth_headers(email: str, password: str = PASSWORD) -> dict[str, str]:
        response = await client.post(
            "/api/auth/login", json={"email": email, "password": password}
        )
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    return _auth_headers


@pytest.fixture
async def admin_headers(make_user, auth_headers):
    """Authorization header for a freshly created admin account."""
    await make_user(email="admin@example.com", username="admin", role=ROLE_ADMIN)
    return await auth_headers("admin@example.com")


@pytest.fixture
async def user_headers(make_user, auth_headers):
    """Authorization header for a freshly created regular account."""
    await make_user(email="viewer@example.com", username="viewer")
    return await auth_headers("viewer@example.com")


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_rate_limits():
    """Clear the in-process limiter buckets so tests don't throttle each other."""
    for limiter in ALL_LIMITERS:
        limiter.reset()
    yield
    for limiter in ALL_LIMITERS:
        limiter.reset()


# ---------------------------------------------------------------------------
# HTTP fakes: Sonarr, Radarr, TMDB
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_requests():
    """
    Strict ``responses`` mock covering Sonarr and Radarr.

    Anything not explicitly registered raises a ConnectionError, so a test can
    never reach a real Sonarr or Radarr.
    """
    with responses_lib.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


@pytest.fixture
def fake_sonarr(mock_requests):
    """
    Register Sonarr endpoints with canned payloads.

    Returns a helper so a test can override any of the defaults:

        fake_sonarr(library=[...], queue=[...])
    """

    def _fake_sonarr(
        library: list[dict] | None = None,
        queue: list[dict] | None = None,
        delete_status: int = 200,
    ):
        library = SONARR_LIBRARY if library is None else library
        queue = [] if queue is None else queue

        mock_requests.add(
            responses_lib.GET, f"{SONARR_URL}/series", json=library, status=200
        )
        mock_requests.add(
            responses_lib.GET,
            f"{SONARR_URL}/queue",
            json={"records": queue},
            status=200,
        )
        for item in library:
            mock_requests.add(
                responses_lib.DELETE,
                f"{SONARR_URL}/series/{item['id']}",
                body="",
                status=delete_status,
            )
        return mock_requests

    return _fake_sonarr


@pytest.fixture
def fake_radarr(mock_requests):
    """Register Radarr endpoints with canned payloads. Mirrors fake_sonarr."""

    def _fake_radarr(
        library: list[dict] | None = None,
        queue: list[dict] | None = None,
        delete_status: int = 200,
    ):
        library = RADARR_LIBRARY if library is None else library
        queue = [] if queue is None else queue

        mock_requests.add(
            responses_lib.GET, f"{RADARR_URL}/movie", json=library, status=200
        )
        mock_requests.add(
            responses_lib.GET,
            f"{RADARR_URL}/queue",
            json={"records": queue},
            status=200,
        )
        for item in library:
            mock_requests.add(
                responses_lib.DELETE,
                f"{RADARR_URL}/movie/{item['id']}",
                body="",
                status=delete_status,
            )
        return mock_requests

    return _fake_radarr


@pytest.fixture
def fake_tmdb():
    """
    Strict ``respx`` mock for TMDB.

    TMDB has no service behind it yet (that lands with the metadata slice),
    so this exists to pin the contract now: every httpx call is intercepted,
    and an unmocked one fails the test.

        fake_tmdb.get(f"{TMDB_URL}/movie/603").respond(json={...})
    """
    with respx.mock(base_url=TMDB_URL, assert_all_called=False) as mock:
        yield mock


# ---------------------------------------------------------------------------
# Canned payloads, shaped like the real APIs
# ---------------------------------------------------------------------------

SONARR_LIBRARY = [
    {
        "id": 12,
        "tvdbId": 81189,
        "title": "Breaking Bad",
        "year": 2008,
        "monitored": True,
        "overview": "A high school chemistry teacher turns to crime.",
        "network": "AMC",
        "runtime": 47,
        "genres": ["Crime", "Drama"],
        "ratings": {"value": 9.3},
        "images": [{"coverType": "poster", "remoteUrl": "https://img.test/bb.jpg"}],
        "statistics": {"episodeFileCount": 62, "episodeCount": 62},
    }
]

RADARR_LIBRARY = [
    {
        "id": 7,
        "tmdbId": 603,
        "title": "The Matrix",
        "year": 1999,
        "monitored": True,
        "hasFile": True,
        "overview": "A hacker learns the truth about his reality.",
        "studio": "Warner Bros.",
        "runtime": 136,
        "genres": ["Action", "Science Fiction"],
        "ratings": {"tmdb": {"value": 8.2}},
        "images": [{"coverType": "poster", "remoteUrl": "https://img.test/matrix.jpg"}],
    }
]
