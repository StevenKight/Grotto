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
  ``responses``. It is strict: an unregistered request fails the test rather than reaching the network, so no
  test can ever talk to a live service.
"""

import asyncio
import json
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
        "PROWLARR_HOST": "prowlarr.test",
        "PROWLARR_PORT": "9696",
        "PROWLARR_API_KEY": "test-prowlarr-key",
        # No key, so Shoko is only asked by the tests that set one.
        "SHOKO_HOST": "shoko.test",
        "SHOKO_PORT": "8111",
        "SHOKO_API_KEY": "",
        "TMDB_API_KEY": "",
        # Generous limits so ordinary tests aren't throttled. The rate limit
        # test tightens them itself.
        "LOGIN_RATE_LIMIT": "1000",
        "REGISTER_RATE_LIMIT": "1000",
        # Small enough that the quota tests don't have to make ten requests
        # to reach it. The quota test asserts against this number, not the
        # code default.
        "REQUEST_DAILY_LIMIT": "3",
        # Streaming. A signing key has to be present or every stream endpoint
        # refuses to serve, which is the right production behaviour and would
        # make the suite untestable without it. MEDIA_ROOT is replaced
        # per-test by the `media_root` fixture.
        "STREAM_SIGNING_KEY": "test-stream-signing-key",
        # Never shell out to a hardware encoder probe in tests.
        "TRANSCODE_HARDWARE": "none",
        # Low enough that a progress test doesn't have to pretend to watch
        # fifteen seconds of anything.
        "PROGRESS_MIN_SECONDS": "5",
        # Past this, re-opening something finished counts as watching it
        # again. Small enough that a test can express both sides of the
        # rule without pretending to watch two minutes.
        "PROGRESS_REWATCH_SECONDS": "120",
    }
)

import httpx  # noqa: E402
import pytest  # noqa: E402
import responses as responses_lib  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db.database import Base, get_db  # noqa: E402
from app.db.models import ROLE_ADMIN, User  # noqa: E402
from app.main import app  # noqa: E402
from app.services import known_titles  # noqa: E402
from app.services.indexer_check import checks  # noqa: E402
from app.services.library import (  # noqa: E402
    anime_cache,
    episode_cache,
    lookup_cache,
    release_cache,
    search_cache,
    snapshot_cache,
)
from app.services.probe import ProbeResult  # noqa: E402
from app.services.rate_limit import ALL_LIMITERS  # noqa: E402
from app.services.shoko import _downloads  # noqa: E402
from app.services.sonarr import SHOW_PACK  # noqa: E402
from app.services.stream import encoder_probe, open_files, tonemap_probe  # noqa: E402
from app.services.tmdb import tmdb_cache  # noqa: E402

SONARR_URL = "http://sonarr.test:8989/api/v3"
RADARR_URL = "http://radarr.test:7878/api/v3"
PROWLARR_URL = "http://prowlarr.test:9696/api/v1"
# The rule every show request makes sure of.
PACK_PROFILE = {"id": 1, "name": "Grotto: no full-show packs", "ignored": [SHOW_PACK]}
TMDB_URL = "https://api.themoviedb.org/3"
SHOKO_URL = "http://shoko.test:8111/api/v3"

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
async def postgres_sessions():
    """
    Sessions on a real, empty Postgres, for tests of what SQLite can't do.

    Wipes the throwaway database, which test_migrations.py says how to make.
    """
    url = os.environ.get("MIGRATION_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("MIGRATION_TEST_DATABASE_URL is not set")
    engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://"))
    assert engine.url.database.endswith("_test"), "refusing to wipe this database"

    async def reset(conn):
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))

    try:
        async with engine.begin() as conn:
            await reset(conn)
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await reset(conn)
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def no_known_titles(monkeypatch):
    """
    Keep `known_titles` off the app's own engine, whose connections nothing
    closes. `client` points it at the test database instead.
    """
    monkeypatch.setattr(known_titles, "AsyncSessionLocal", None)
    # A lock belongs to one event loop, and every test has its own.
    monkeypatch.setattr(known_titles, "_writing", asyncio.Lock())


@pytest.fixture
async def client(session_factory, monkeypatch):
    """
    An HTTP client bound to the app, with the database dependency overridden.

    Cookies persist across requests on this client, which is what makes the
    refresh flow testable end to end.
    """

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(known_titles, "AsyncSessionLocal", session_factory)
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
# HTTP fakes: Sonarr, Radarr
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
        episodes: list[dict] | None = None,
        lookup: dict | None = None,
        add_status: int = 201,
        added: dict | None = None,
        search: list[dict] | None = None,
        commands: list[dict] | None = None,
        profiles: list[dict] | None = None,
        tags: list[dict] | None = None,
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
        mock_requests.add(
            responses_lib.GET,
            f"{SONARR_URL}/episode",
            json=episodes or [],
            status=200,
        )
        # The request path: lookup by tvdb id, add, then monitor and search
        # specific episodes. `/series/lookup` is registered after `/series`
        # above because `responses` matches on the full path, not a prefix.
        def look_up(request):
            if not request.params["term"].startswith("tvdb:"):
                return 200, {}, json.dumps(search or [])
            tvdb_id = int(request.params["term"].removeprefix("tvdb:"))
            known = {**(lookup or SONARR_LOOKUP), "tvdbId": tvdb_id}
            return 200, {}, json.dumps([] if tvdb_id == UNKNOWN_ID else [known])

        mock_requests.add_callback(
            responses_lib.GET, f"{SONARR_URL}/series/lookup", callback=look_up
        )
        mock_requests.add(
            responses_lib.POST,
            f"{SONARR_URL}/series",
            json=added if added is not None else {**SONARR_LOOKUP, "id": 99, "monitored": True},
            status=add_status,
        )
        mock_requests.add(
            responses_lib.PUT, f"{SONARR_URL}/episode/monitor", body="", status=202
        )
        mock_requests.add(responses_lib.POST, f"{SONARR_URL}/seasonpass", json={}, status=202)
        mock_requests.add(
            responses_lib.POST, f"{SONARR_URL}/command", json={"id": 1}, status=201
        )

        mock_requests.add(
            responses_lib.GET, f"{SONARR_URL}/command", json=commands or [], status=200
        )
        mock_requests.add(
            responses_lib.GET,
            f"{SONARR_URL}/releaseprofile",
            json=[PACK_PROFILE] if profiles is None else profiles,
            status=200,
        )
        mock_requests.add(responses_lib.GET, f"{SONARR_URL}/tag", json=tags or [], status=200)
        mock_requests.add(
            responses_lib.POST, f"{SONARR_URL}/tag", json={"id": 4}, status=201
        )
        mock_requests.add(
            responses_lib.POST, f"{SONARR_URL}/releaseprofile", json={"id": 1}, status=201
        )

        # With no SONARR_QUALITY_PROFILE_ID configured - which is the default -
        # an add falls back to whatever Sonarr's first profile is, so these
        # have to answer or the add fails.
        mock_requests.add(
            responses_lib.GET,
            f"{SONARR_URL}/qualityprofile",
            json=QUALITY_PROFILES,
            status=200,
        )
        mock_requests.add(
            responses_lib.GET,
            f"{SONARR_URL}/rootfolder",
            json=[{"id": 1, "path": "/media/tvshows"}],
            status=200,
        )
        return mock_requests

    return _fake_sonarr


@pytest.fixture
def fake_radarr(mock_requests):
    """Register Radarr endpoints with canned payloads. Mirrors fake_sonarr."""

    def _fake_radarr(
        library: list[dict] | None = None,
        queue: list[dict] | None = None,
        lookup: dict | None = None,
        add_status: int = 201,
        added: dict | None = None,
        search: list[dict] | None = None,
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
        # The request path: lookup by tmdb id, then add.
        def look_up(request):
            tmdb_id = int(request.params["tmdbId"])
            known = {**(lookup or RADARR_LOOKUP), "tmdbId": tmdb_id}
            return 200, {}, json.dumps({} if tmdb_id == UNKNOWN_ID else known)

        mock_requests.add_callback(
            responses_lib.GET, f"{RADARR_URL}/movie/lookup/tmdb", callback=look_up
        )
        mock_requests.add(
            responses_lib.GET, f"{RADARR_URL}/movie/lookup", json=search or []
        )
        mock_requests.add(
            responses_lib.POST,
            f"{RADARR_URL}/movie",
            json=added if added is not None else {**RADARR_LOOKUP, "id": 99},
            status=add_status,
        )
        mock_requests.add(
            responses_lib.GET,
            f"{RADARR_URL}/qualityprofile",
            json=QUALITY_PROFILES,
            status=200,
        )
        mock_requests.add(
            responses_lib.GET,
            f"{RADARR_URL}/rootfolder",
            json=[{"id": 1, "path": "/media/movies"}],
            status=200,
        )
        return mock_requests

    return _fake_radarr


@pytest.fixture
def fake_prowlarr(mock_requests):
    """
    Register Prowlarr's search with canned releases.

    Pages like an indexer that supports it when ``paged``, and like most
    torrent indexers, which answer any later offset with nothing, when not.
    """

    def _fake_prowlarr(releases: list[dict], paged: bool = False):
        def search(request):
            limit, offset = int(request.params["limit"]), int(request.params["offset"])
            if paged:
                found = releases[offset : offset + limit]
            else:
                found = [] if offset else releases
            return 200, {}, json.dumps(found)

        mock_requests.add_callback(
            responses_lib.GET, f"{PROWLARR_URL}/search", callback=search
        )
        return mock_requests

    return _fake_prowlarr


@pytest.fixture(autouse=True)
def clear_caches():
    """
    Empty the process-global caches around every test.

    The library snapshot outlives a test by design, so without this a test
    that registers a different Sonarr library would never be asked for it.
    """
    caches = (
        snapshot_cache,
        episode_cache,
        lookup_cache,
        release_cache,
        search_cache,
        anime_cache,
        checks,
        tmdb_cache,
        open_files,
        _downloads,
    )
    for cache in caches:
        cache.clear()
    encoder_probe.reset()
    tonemap_probe.reset()
    yield
    for cache in caches:
        cache.clear()
    encoder_probe.reset()
    tonemap_probe.reset()


# ---------------------------------------------------------------------------
# Media files on disk
# ---------------------------------------------------------------------------


@pytest.fixture
def media_root(tmp_path, monkeypatch):
    """
    A throwaway MEDIA_ROOT with real files in it.

    Real files rather than mocks because the things worth testing here - byte
    ranges, the path jail, sidecar subtitle discovery - are all about what is
    actually on disk. The content is a few hundred bytes of filler: nothing
    in the suite decodes it, and the one thing that would (ffmpeg) is faked.

    Returns a helper that writes a file and hands back its path:

        path = media_root.write("movies/Heat (1995)/heat.mkv", size=2048)
    """
    root = tmp_path / "media"
    root.mkdir()

    monkeypatch.setenv("MEDIA_ROOT", str(root))
    # Sonarr and Radarr in the fixtures report paths under /media, the way
    # they do in the compose setup, so the map is what the tests exercise.
    monkeypatch.setenv("MEDIA_PATH_MAP", f"/media={root}")
    monkeypatch.setenv("HLS_CACHE_DIR", str(tmp_path / "hls"))
    get_settings.cache_clear()

    class _MediaRoot:
        path = root

        @staticmethod
        def write(relative: str, size: int = 1024, content: bytes | None = None) -> str:
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                # Deterministic filler, so a range test can assert on the
                # exact bytes it asked for.
                content = bytes(i % 256 for i in range(size))
            target.write_bytes(content)
            return str(target)

        @staticmethod
        def write_text(relative: str, text: str) -> str:
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            return str(target)

    yield _MediaRoot()
    get_settings.cache_clear()


@pytest.fixture
def fake_probe(monkeypatch):
    """
    Replace ffprobe with a canned answer.

    Every test that plays something needs a probe result, and none of them
    want to shell out: ffprobe may not be installed on CI, and the filler
    files the suite writes have nothing in them to read. The parsing itself is
    tested directly against canned ffprobe JSON in test_playback.py.

        fake_probe(video_codec="hevc", container="matroska,webm")
    """

    def _fake_probe(**overrides):
        def build() -> ProbeResult:
            result = ProbeResult(
                container=overrides.get("container", "mov,mp4,m4a,3gp,3g2,mj2"),
                video_codec=overrides.get("video_codec", "h264"),
                duration_s=overrides.get("duration_s", 5175.2),
                size=overrides.get("size", 1024),
                audio_tracks=overrides.get(
                    "audio_tracks",
                    [
                        {
                            "index": 1,
                            "codec": "aac",
                            "language": "en",
                            "channels": 6,
                            "title": None,
                            "default": True,
                            "label": "English · 5.1",
                        }
                    ],
                ),
                subtitle_tracks=overrides.get("subtitle_tracks", []),
                intro_start_s=overrides.get("intro_start_s"),
                intro_end_s=overrides.get("intro_end_s"),
                credits_start_s=overrides.get("credits_start_s"),
            )
            return result

        async def _probe_file(path: str) -> ProbeResult:
            return build()

        # Patched where it is used rather than where it is defined, which is
        # what the stream service actually calls.
        monkeypatch.setattr("app.services.stream.probe_file", _probe_file)
        return build()

    return _fake_probe


# ---------------------------------------------------------------------------
# Canned payloads, shaped like the real APIs
# ---------------------------------------------------------------------------

# The one id neither faked lookup recognises. Any other id is echoed back.
UNKNOWN_ID = 999999

SONARR_LIBRARY = [
    {
        "id": 12,
        "tvdbId": 81189,
        "tmdbId": 1396,
        "imdbId": "tt0903747",
        "certification": "TV-MA",
        "seriesType": "standard",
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

# Both backends return the same shape here, and Grotto only reads the id.
QUALITY_PROFILES = [{"id": 4, "name": "HD-1080p"}, {"id": 6, "name": "Any"}]

# What Sonarr's /series/lookup returns for a show it knows but hasn't got.
# No "id", which is how Sonarr says "not in your library".
SONARR_LOOKUP = {
    "tvdbId": 1399,
    "title": "Game of Thrones",
    "year": 2011,
    "seasons": [{"seasonNumber": 1, "monitored": True}],
    "images": [],
    "genres": ["Fantasy"],
}

# Likewise Radarr's /movie/lookup/tmdb, which answers with a bare object.
RADARR_LOOKUP = {
    "tmdbId": 27205,
    "title": "Inception",
    "year": 2010,
    "images": [],
    "genres": ["Action"],
}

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
        "imdbId": "tt0133093",
        "certification": "R",
        "runtime": 136,
        "genres": ["Action", "Science Fiction"],
        "ratings": {"tmdb": {"value": 8.2}},
        "images": [{"coverType": "poster", "remoteUrl": "https://img.test/matrix.jpg"}],
        "movieFile": {
            "quality": {"quality": {"name": "Bluray-1080p"}},
            "mediaInfo": {
                "audioLanguages": "English / Spanish",
                "subtitles": "English / French",
            },
        },
    }
]


def radarr_movie(
    movie_id: int,
    tmdb_id: int,
    title: str,
    *,
    year: int = 2024,
    has_file: bool = True,
    monitored: bool = True,
    added: str = "2026-01-01T00:00:00Z",
    audio: str = "English",
    rating: float = 8.2,
    genres: tuple[str, ...] = ("Action", "Science Fiction"),
    language: str = "English",
    file_added: str | None = None,
    file_id: int = 70,
    file_path: str | None = None,
) -> dict:
    """
    One Radarr library record, trimmed to what availability reads.

    Args:
        file_path: The path Radarr reports for the file, as *Radarr* sees it -
            under `/media`, which is where the compose setup mounts the
            library. The playback tests rely on MEDIA_PATH_MAP translating it
            onto the temporary root, because that is the real behaviour.
    """
    record: dict = {
        "id": movie_id,
        "tmdbId": tmdb_id,
        "title": title,
        "year": year,
        "monitored": monitored,
        "hasFile": has_file,
        "added": added,
        "path": f"/media/movies/{title} ({year})",
        "genres": list(genres),
        "ratings": {"tmdb": {"value": rating}},
        "originalLanguage": {"id": 1, "name": language},
        "images": [{"coverType": "poster", "remoteUrl": "https://img.test/poster.jpg"}],
    }
    if has_file:
        record["movieFile"] = {
            "id": file_id,
            "quality": {"quality": {"name": "Bluray-1080p"}},
            "mediaInfo": {"audioLanguages": audio, "subtitles": "English"},
            "path": file_path or f"/media/movies/{title} ({year})/{title}.mp4",
            "relativePath": f"{title}.mp4",
            "dateAdded": file_added or added,
        }
    return record


def sonarr_series(
    series_id: int,
    tvdb_id: int,
    title: str,
    *,
    year: int = 2024,
    have: int = 10,
    total: int = 10,
    monitored: bool = True,
    added: str = "2026-01-01T00:00:00Z",
    series_type: str = "standard",
    rating: float = 8.9,
    genres: tuple[str, ...] = ("Drama", "Crime"),
) -> dict:
    """One Sonarr library record, trimmed to what availability reads."""
    return {
        "id": series_id,
        "tvdbId": tvdb_id,
        "title": title,
        "year": year,
        "monitored": monitored,
        "added": added,
        "overview": f"What {title} is about.",
        "certification": "TV-MA",
        "genres": list(genres),
        "ratings": {"value": rating},
        "seriesType": series_type,
        "statistics": {"episodeFileCount": have, "episodeCount": total},
    }


def sonarr_episode(
    number: int,
    season: int = 1,
    has_file: bool = True,
    episode_id: int | None = None,
    air_date: str = "2008-01-20",
    monitored: bool = True,
    with_file_info: bool = False,
    file_path: str | None = None,
) -> dict:
    """
    One raw Sonarr episode record.

    Args:
        file_path: The path Sonarr reports, as Sonarr sees it. Passing one
            implies the episode has a file worth playing, so the file info
            comes with it.
    """
    record: dict = {
        "id": episode_id if episode_id is not None else 1000 + number,
        "seriesId": 12,
        "seasonNumber": season,
        "episodeNumber": number,
        "title": f"Episode {number}",
        "images": [{"coverType": "screenshot", "remoteUrl": "https://img.test/still.jpg"}],
        "airDate": air_date,
        "hasFile": has_file,
        "monitored": monitored,
    }
    if (with_file_info or file_path) and has_file:
        record["episodeFile"] = {
            "id": 5000 + record["id"],
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "mediaInfo": {"audioLanguages": "English", "subtitles": "English / Spanish"},
            "dateAdded": "2026-01-01T00:00:00Z",
            "path": file_path
            or f"/media/tvshows/Show/Season {season}/S{season:02d}E{number:02d}.mkv",
        }
    return record


def release(title: str, *, seeders: int = 10, category: int = 2000, **fields) -> dict:
    """One Prowlarr release, trimmed to what the search reads."""
    return {
        "title": title,
        "indexerId": 1,
        "seeders": seeders,
        "leechers": 0,
        "categories": [{"id": category}],
        **fields,
    }


def sonarr_queue_entry(episode_id: int, size: float = 1000.0, left: float = 400.0) -> dict:
    """A Sonarr queue record for one episode. 1000/400 left is 60%."""
    return {
        "id": episode_id * 10,
        "seriesId": 12,
        "episodeId": episode_id,
        "status": "downloading",
        "size": size,
        "sizeleft": left,
        "title": f"Episode {episode_id}",
    }
