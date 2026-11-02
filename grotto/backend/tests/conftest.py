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
import respx  # noqa: E402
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
from app.services.library import snapshot_cache  # noqa: E402
from app.services.probe import ProbeResult  # noqa: E402
from app.services.rate_limit import ALL_LIMITERS  # noqa: E402
from app.services.stream import encoder_probe, tonemap_probe  # noqa: E402
from app.services.tmdb import detail_cache  # noqa: E402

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
        episodes: list[dict] | None = None,
        delete_status: int = 200,
        lookup: list[dict] | None = None,
        add_status: int = 201,
        added: dict | None = None,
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
        for item in library:
            mock_requests.add(
                responses_lib.DELETE,
                f"{SONARR_URL}/series/{item['id']}",
                body="",
                status=delete_status,
            )

        # The request path: lookup by tvdb id, add, then monitor and search
        # specific episodes. `/series/lookup` is registered after `/series`
        # above because `responses` matches on the full path, not a prefix.
        mock_requests.add(
            responses_lib.GET,
            f"{SONARR_URL}/series/lookup",
            json=lookup if lookup is not None else [SONARR_LOOKUP],
            status=200,
        )
        mock_requests.add(
            responses_lib.POST,
            f"{SONARR_URL}/series",
            json=added if added is not None else {**SONARR_LOOKUP, "id": 99},
            status=add_status,
        )
        mock_requests.add(
            responses_lib.PUT, f"{SONARR_URL}/episode/monitor", body="", status=202
        )
        mock_requests.add(
            responses_lib.POST, f"{SONARR_URL}/command", json={"id": 1}, status=201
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
        delete_status: int = 200,
        lookup: dict | None = None,
        add_status: int = 201,
        added: dict | None = None,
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

        # The request path: lookup by tmdb id, then add.
        mock_requests.add(
            responses_lib.GET,
            f"{RADARR_URL}/movie/lookup/tmdb",
            json=lookup if lookup is not None else RADARR_LOOKUP,
            status=200,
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
def fake_tmdb():
    """
    Strict ``respx`` mock for TMDB.

    Every httpx call is intercepted, and an unmocked one fails the test, so
    nothing here can reach the real TMDB.

        fake_tmdb.get(path="/movie/603").respond(json=tmdb_movie())
    """
    with respx.mock(base_url=TMDB_URL, assert_all_called=False) as mock:
        yield mock


@pytest.fixture(autouse=True)
def clear_caches():
    """
    Empty the process-global caches around every test.

    Both outlive a test by design - TMDB responses for 24 h, the library
    snapshot for 5 minutes - so without this one test's canned payload would
    answer the next test's request, and a test that registers a different
    Sonarr library would never be asked for it.
    """
    detail_cache.clear()
    snapshot_cache.clear()
    encoder_probe.reset()
    tonemap_probe.reset()
    yield
    detail_cache.clear()
    snapshot_cache.clear()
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

SONARR_LIBRARY = [
    {
        "id": 12,
        "tvdbId": 81189,
        # Recent Sonarr versions track a TMDB id alongside the TVDB one,
        # which is the only id the title endpoints accept.
        "tmdbId": 1396,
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


# ---------------------------------------------------------------------------
# Canned TMDB payloads
#
# Trimmed to the fields Grotto reads, but shaped exactly as TMDB returns
# them, including the parts that differ between the movie and TV endpoints
# (title vs name, release_dates vs content_ratings).
# ---------------------------------------------------------------------------


def tmdb_movie(**overrides) -> dict:
    """A movie detail payload with credits, videos, ratings, and ids."""
    payload = {
        "id": 603,
        "title": "The Matrix",
        "release_date": "1999-03-30",
        "overview": "A hacker learns the truth about his reality.",
        "tagline": "Welcome to the real world.",
        "runtime": 136,
        "vote_average": 8.2,
        "original_language": "en",
        "poster_path": "/matrix-poster.jpg",
        "backdrop_path": "/matrix-backdrop.jpg",
        "genres": [{"id": 28, "name": "Action"}, {"id": 878, "name": "Science Fiction"}],
        "credits": {
            "cast": [
                {"name": "Keanu Reeves", "character": "Neo", "profile_path": "/keanu.jpg"},
                {"name": "Carrie-Anne Moss", "character": "Trinity", "profile_path": None},
            ],
            "crew": [
                {"name": "Lana Wachowski", "job": "Director"},
                {"name": "Lilly Wachowski", "job": "Director"},
                {"name": "Joel Silver", "job": "Producer"},
            ],
        },
        "videos": {
            "results": [
                {"site": "YouTube", "type": "Teaser", "key": "teaser-key", "official": True},
                {"site": "YouTube", "type": "Trailer", "key": "trailer-key", "official": True},
                {"site": "Vimeo", "type": "Trailer", "key": "vimeo-key", "official": True},
            ]
        },
        "release_dates": {
            "results": [
                {"iso_3166_1": "GB", "release_dates": [{"certification": "15"}]},
                {"iso_3166_1": "US", "release_dates": [{"certification": "R"}]},
            ]
        },
        "external_ids": {"imdb_id": "tt0133093"},
        "recommendations": {"results": []},
    }
    payload.update(overrides)
    return payload


def tmdb_show(**overrides) -> dict:
    """A TV detail payload. Note TMDB's `name` and `episode_run_time`."""
    payload = {
        "id": 1396,
        "name": "Breaking Bad",
        "first_air_date": "2008-01-20",
        "overview": "A high school chemistry teacher turns to crime.",
        "episode_run_time": [47],
        "vote_average": 8.9,
        "original_language": "en",
        "poster_path": "/bb-poster.jpg",
        "backdrop_path": "/bb-backdrop.jpg",
        "genres": [{"id": 18, "name": "Drama"}, {"id": 80, "name": "Crime"}],
        "created_by": [{"name": "Vince Gilligan"}],
        # TMDB's own count, which excludes the specials bucket below.
        "number_of_seasons": 2,
        "seasons": [
            {"season_number": 0, "name": "Specials", "episode_count": 5},
            {
                "season_number": 1,
                "name": "Season 1",
                "episode_count": 7,
                "air_date": "2008-01-20",
                "poster_path": "/bb-s1.jpg",
            },
            {
                "season_number": 2,
                "name": "Season 2",
                "episode_count": 13,
                "air_date": "2009-03-08",
            },
        ],
        "credits": {"cast": [{"name": "Bryan Cranston", "character": "Walter White"}], "crew": []},
        "videos": {"results": [{"site": "YouTube", "type": "Trailer", "key": "bb-trailer", "official": True}]},
        "content_ratings": {
            "results": [
                {"iso_3166_1": "GB", "rating": "18"},
                {"iso_3166_1": "US", "rating": "TV-MA"},
            ]
        },
        "external_ids": {"tvdb_id": 81189, "imdb_id": "tt0903747"},
        "recommendations": {"results": []},
    }
    payload.update(overrides)
    return payload


def tmdb_season(season_number: int = 1, episodes: list[dict] | None = None, **overrides) -> dict:
    """A season payload with TMDB's half of each episode row."""
    payload = {
        "id": 3572,
        "season_number": season_number,
        "name": f"Season {season_number}",
        "overview": "The first season.",
        "episodes": episodes
        if episodes is not None
        else [
            {
                "episode_number": 1,
                "name": "Pilot",
                "overview": "Walter cooks.",
                "air_date": "2008-01-20",
                "runtime": 58,
                "still_path": "/s1e1.jpg",
            },
            {
                "episode_number": 2,
                "name": "Cat's in the Bag...",
                "overview": "Cleaning up.",
                "air_date": "2008-01-27",
                "runtime": 48,
                "still_path": "/s1e2.jpg",
            },
        ],
    }
    payload.update(overrides)
    return payload


def tmdb_list_entry(
    tmdb_id: int,
    name: str,
    *,
    tv: bool = False,
    year: str = "2024-05-01",
    rating: float = 7.5,
    votes: int = 20000,
    genre_ids: list[int] | None = None,
    language: str = "en",
    **overrides,
) -> dict:
    """
    One entry as TMDB returns it in a *list* (discover, trending, search).

    Shaped like the real thing, which matters in three places: lists carry
    `genre_ids` rather than named genres, only mixed lists carry `media_type`,
    and `vote_count` is how search tells a well-known title from one of the
    many obscure films sharing its name. The default is a well-known one, so
    a test about ranking only has to say which of its titles are obscure.
    """
    entry: dict = {
        "id": tmdb_id,
        "overview": f"Something happens in {name}.",
        "poster_path": f"/{tmdb_id}-poster.jpg",
        "backdrop_path": f"/{tmdb_id}-backdrop.jpg",
        "vote_average": rating,
        "vote_count": votes,
        "original_language": language,
        "genre_ids": genre_ids if genre_ids is not None else [18],
    }
    if tv:
        entry.update({"name": name, "first_air_date": year, "media_type": "tv"})
    else:
        entry.update({"title": name, "release_date": year, "media_type": "movie"})
    entry.update(overrides)
    return entry


def tmdb_anime_entry(tmdb_id: int, name: str, **overrides) -> dict:
    """A list entry that satisfies the anime rule: Animation, Japanese."""
    return tmdb_list_entry(
        tmdb_id, name, tv=True, genre_ids=[16, 10759], language="ja", **overrides
    )


def tmdb_person_entry(
    tmdb_id: int,
    name: str,
    *,
    department: str = "Acting",
    popularity: float = 20.0,
    known_for: list[dict] | None = None,
    **overrides,
) -> dict:
    """
    One person as `search/multi` returns them, alongside titles.

    TMDB scores people by popularity rather than by votes, and search ranks on
    it, so the default is somebody well known.
    """
    entry: dict = {
        "id": tmdb_id,
        "media_type": "person",
        "name": name,
        "known_for_department": department,
        "popularity": popularity,
        "profile_path": f"/{tmdb_id}-profile.jpg",
        "known_for": known_for if known_for is not None else [],
    }
    entry.update(overrides)
    return entry


def tmdb_person(
    tmdb_id: int,
    name: str,
    *,
    department: str = "Acting",
    cast: list[dict] | None = None,
    crew: list[dict] | None = None,
    **overrides,
) -> dict:
    """
    A person detail payload with combined credits.

    Credit entries are list entries carrying a `media_type`, which is what
    makes them renderable as cards without a detail call each.
    """
    payload: dict = {
        "id": tmdb_id,
        "name": name,
        "known_for_department": department,
        "profile_path": f"/{tmdb_id}-profile.jpg",
        "combined_credits": {"cast": cast or [], "crew": crew or []},
    }
    payload.update(overrides)
    return payload


def tmdb_page(results: list[dict], page: int = 1, total_pages: int | None = None) -> dict:
    """A paged TMDB list response (discover)."""
    return {
        "page": page,
        "results": results,
        "total_pages": total_pages if total_pages is not None else page,
        "total_results": len(results),
    }


# TMDB's real genre ids, for the few the tests name.
MOVIE_GENRES = {"genres": [{"id": 18, "name": "Drama"}, {"id": 28, "name": "Action"}]}
TV_GENRES = {
    "genres": [
        {"id": 18, "name": "Drama"},
        {"id": 16, "name": "Animation"},
        {"id": 10759, "name": "Action & Adventure"},
    ]
}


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
    }
    if has_file:
        record["movieFile"] = {
            "quality": {"quality": {"name": "Bluray-1080p"}},
            "mediaInfo": {"audioLanguages": audio, "subtitles": "English"},
            "path": file_path or f"/media/movies/{title} ({year})/{title}.mp4",
            "relativePath": f"{title}.mp4",
        }
    return record


def sonarr_series(
    series_id: int,
    tvdb_id: int,
    title: str,
    *,
    tmdb_id: int | None = None,
    year: int = 2024,
    have: int = 10,
    total: int = 10,
    monitored: bool = True,
    added: str = "2026-01-01T00:00:00Z",
    series_type: str = "standard",
) -> dict:
    """One Sonarr library record, trimmed to what availability reads."""
    return {
        "id": series_id,
        "tvdbId": tvdb_id,
        "tmdbId": tmdb_id,
        "title": title,
        "year": year,
        "monitored": monitored,
        "added": added,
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
        "airDate": air_date,
        "hasFile": has_file,
        "monitored": monitored,
    }
    if (with_file_info or file_path) and has_file:
        record["episodeFile"] = {
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "mediaInfo": {"audioLanguages": "English", "subtitles": "English / Spanish"},
            "path": file_path
            or f"/media/tvshows/Show/Season {season}/S{season:02d}E{number:02d}.mkv",
        }
    return record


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
