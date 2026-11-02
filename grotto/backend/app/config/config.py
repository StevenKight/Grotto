import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings

ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()

# Tests are hermetic: they set what they need in the environment and read code
# defaults for everything else, so a developer's .env can't change what the
# suite asserts.
IS_TESTING = ENVIRONMENT == "testing"
ENV_FILE = None if IS_TESTING else ".env"

if not IS_TESTING:
    load_dotenv()


class Settings(BaseSettings):
    APP_VERSION: str = "1.0.0"
    APP_NAME: str = "FastAPI"
    APP_DESCRIPTION: str = "FastAPI"
    ENVIRONMENT: str = "development"
    DATABASE_URL: str = ""
    TEST_DATABASE_URL: str | None = "sqlite+aiosqlite:///./test_app.db"
    CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://localhost:3000"]
    API_PREFIX: str = "/api"

    # Database settings
    DB_NAME: str | None = None
    DB_USER: str | None = None
    DB_PASSWORD: str | None = None
    DB_HOST: str | None = None
    DB_PORT: int | None = None
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_ECHO: bool = False
    DB_SSL_MODE: str | None = None

    # JWT Settings
    SECRET_KEY: str | None = None
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15

    # Refresh token settings
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    REFRESH_COOKIE_NAME: str = "grotto_refresh"
    REFRESH_COOKIE_PATH: str = "/api/auth"
    REFRESH_COOKIE_SECURE: bool = False
    REFRESH_COOKIE_SAMESITE: str = "lax"
    REFRESH_COOKIE_DOMAIN: str | None = None

    # Password reset settings
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 60

    # Rate limiting (requests per window, per client IP, per route)
    RATE_LIMIT_ENABLED: bool = True
    LOGIN_RATE_LIMIT: int = 10
    LOGIN_RATE_LIMIT_WINDOW_SECONDS: int = 300
    REGISTER_RATE_LIMIT: int = 5
    REGISTER_RATE_LIMIT_WINDOW_SECONDS: int = 3600
    PASSWORD_RESET_RATE_LIMIT: int = 5
    PASSWORD_RESET_RATE_LIMIT_WINDOW_SECONDS: int = 3600

    # Sonarr Settings
    SONARR_HOST: str = "localhost"
    SONARR_PORT: int = 8989
    SONARR_API_KEY: str = ""
    SONARR_QUALITY_PROFILE_ID: int | None = None
    SONARR_ROOT_FOLDER: str = "/media/tvshows"
    SONARR_ANIME_ROOT_FOLDER: str = "/media/anime"

    # Radarr Settings
    RADARR_HOST: str = "localhost"
    RADARR_PORT: int = 7878
    RADARR_API_KEY: str = ""
    RADARR_QUALITY_PROFILE_ID: int | None = None
    RADARR_ROOT_FOLDER: str = "/media/movies"

    # TMDB Settings
    TMDB_API_KEY: str = ""
    TMDB_BASE_URL: str = "https://api.themoviedb.org/3"
    TMDB_IMAGE_BASE_URL: str = "https://image.tmdb.org/t/p"
    TMDB_LANGUAGE: str = "en-US"
    # Which country's age rating to show. TMDB returns every region's.
    TMDB_REGION: str = "US"
    # How long a cached TMDB detail response stays usable. The plan's 24 h.
    TMDB_DETAIL_TTL_SECONDS: int = 86400
    # How long a cached TMDB *list* response (trending, discover, genres)
    # stays usable. The plan's 1 h: these change daily, not yearly.
    TMDB_LIST_TTL_SECONDS: int = 3600
    # How long a cached TMDB search response stays usable. The plan's 10 min:
    # a debounced field re-reads the same prefixes within seconds, and nobody
    # expects a search to be a day old.
    TMDB_SEARCH_TTL_SECONDS: int = 600

    # Availability cache
    # A title_availability row older than this is re-read from Sonarr/Radarr
    # the next time someone opens the title. There is no background sweep yet:
    # availability is written through on demand.
    AVAILABILITY_TTL_SECONDS: int = 60
    # How long one read of the whole Sonarr/Radarr library is reused. The
    # browse surfaces need every title's availability at once, which is one
    # library read rather than one call per card.
    LIBRARY_TTL_SECONDS: int = 300
    # The floor between two forced library reads. The availability poll asks
    # for a fresh snapshot rather than a cached one, and this is what stops
    # several open tabs from each triggering their own read seconds apart.
    LIBRARY_POLL_MIN_SECONDS: int = 5
    # How many titles one availability poll may ask about. The client only
    # polls what is both on screen and mid-flight, so this is a ceiling on a
    # misbehaving caller rather than a limit anybody should reach.
    AVAILABILITY_BATCH_LIMIT: int = 24

    # Browse surfaces
    # Cards per page in Browse all.
    BROWSE_PAGE_SIZE: int = 36
    # How many library titles a single request may fetch TMDB metadata for.
    # A title is only ever hydrated once - the `titles` row outlives its TTL -
    # so this caps the cost of the first browse against a large library
    # instead of the steady state. The grid fills in over the first few loads.
    BROWSE_HYDRATE_LIMIT: int = 60
    # How deep Load more pages into TMDB discover. TMDB's catalogue is
    # effectively unbounded, so something has to stop.
    BROWSE_DISCOVER_MAX_PAGES: int = 5

    # Media and streaming
    MEDIA_ROOT: str = "/media"
    HLS_CACHE_DIR: str = "/tmp/grotto-hls"
    STREAM_SIGNING_KEY: str = ""
    # Rewrites the paths Sonarr and Radarr report onto where this process can
    # actually read them, as `from=to` pairs separated by `;`.
    #
    # Empty in production, where the media root is mounted at the same path
    # the *arrs use and no translation is needed. It exists for the case where
    # it isn't: running the API on the host while Sonarr and Radarr are in
    # containers, where they say `/media/movies/...` and the file is really at
    # `$MEDIA_ROOT/movies/...`.
    MEDIA_PATH_MAP: str = ""
    # ffmpeg and ffprobe. Names rather than paths by default, so PATH decides.
    FFMPEG_PATH: str = "ffmpeg"
    FFPROBE_PATH: str = "ffprobe"
    # Which hardware encoder the HLS fallback should try: "nvenc", "vaapi",
    # "qsv", or "none" for software only. Grotto probes the encoder once at
    # first use and falls back to libx264 if it isn't actually usable, so a
    # box that loses its GPU degrades rather than stops playing.
    TRANSCODE_HARDWARE: str = "nvenc"
    # Seconds per HLS segment. Short enough that seeking lands quickly,
    # long enough that a 2-hour film isn't thousands of files.
    HLS_SEGMENT_SECONDS: int = 6
    # How long one ffmpeg transcode may sit idle - nobody has asked for a
    # segment - before it is killed and its cache swept.
    HLS_IDLE_TIMEOUT_SECONDS: int = 120
    # How long a signed stream URL stays valid. The plan's 6 hours: long
    # enough to cover a film without re-signing, short enough that a URL
    # leaking out of a browser history is not a permanent grant.
    STREAM_URL_TTL_SECONDS: int = 21600
    # Past this percentage a title counts as watched: it leaves Continue
    # watching, and a show advances to the next episode.
    PROGRESS_COMPLETE_PCT: int = 90
    # Below this, nothing is remembered. Starting a film and closing it two
    # seconds later shouldn't put it in Continue watching.
    PROGRESS_MIN_SECONDS: int = 15
    # How far back into something already finished counts as watching it
    # again rather than glancing at it. Past this, the title stops being
    # "watched" and starts tracking progress again - which is what puts a
    # rewatch back in Continue watching. Comfortably longer than the time it
    # takes to show somebody a favourite scene and close it again.
    PROGRESS_REWATCH_SECONDS: int = 120
    # How many titles the Continue watching row holds.
    CONTINUE_WATCHING_LIMIT: int = 20
    # How often the probe job looks for files it hasn't read yet.
    PROBE_INTERVAL_SECONDS: int = 900
    # How many files one probe pass reads. ffprobe is cheap but not free, and
    # a cold library shouldn't peg a core for minutes on startup.
    PROBE_BATCH_LIMIT: int = 40

    # Webhooks
    WEBHOOK_SECRET: str = ""

    # Limits
    REQUEST_DAILY_LIMIT: int = 10
    # How long a dispatched request is given before a title that isn't in
    # Sonarr/Radarr is read as "somebody removed this" rather than "the add
    # hasn't shown up in the library yet".
    #
    # Only the second is a race, and it is a race between two calls moments
    # apart, so a minute is generous. It doesn't have to cover a *stale*
    # reading as well: RequestService.reconcile is told how old its evidence
    # is and holds off on its own when that evidence predates the request, so
    # this number is only about how long the server gets to show its work.
    REQUEST_CANCELLED_AFTER_SECONDS: int = 60

    class Config:
        env_file = ENV_FILE
        case_sensitive = True


@lru_cache
def get_settings() -> Settings:
    return Settings()


BASE_DIR = Path(__file__).parent.parent

# Logging configuration
LOGGING_CONFIG = {
    "development": {
        "log_level": "DEBUG",
        "log_dir": BASE_DIR / "logs" / "dev",
    },
    "production": {
        "log_level": "INFO",
        "log_dir": BASE_DIR / "logs" / "prod",
    },
    "testing": {
        "log_level": "DEBUG",
        "log_dir": None,  # Console only
    },
}

# Ensure environment is one of the defined keys, default to development if not
CURRENT_LOGGING_CONFIG = LOGGING_CONFIG.get(ENVIRONMENT, LOGGING_CONFIG["development"])
