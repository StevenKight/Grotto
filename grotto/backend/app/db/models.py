"""
models.py

SQLAlchemy database models for user authentication and account management.

Defines the User model with password hashing, email verification, and password
reset functionality using bcrypt for secure password storage, the RefreshToken
model backing rotating refresh tokens, the title cache: Title (TMDB metadata),
TitleAvailability (where a title stands on the server), and Episode; the files
behind playback: MediaFile; the per-user state hanging off a title: Request,
ListItem, Rating, and WatchProgress; and RecentSearch and UserPreferences,
which are per-user but hang off nothing.

Example:
    from app.db.models import User
    from app.db.database import get_db

    # Create a new user
    user = User(email="user@example.com", username="johndoe")
    user.set_password("secure_password")
    db.add(user)
    await db.commit()

    # Verify password
    if user.verify_password("attempted_password"):
        print("Password is correct")

    # Generate password reset token (returns the token to email out)
    token = user.generate_reset_token()
    await db.commit()
"""

from datetime import UTC, date, datetime, timedelta

from passlib.context import CryptContext
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.sql import func
from sqlalchemy.types import JSON

from app.utils.security import generate_token, hash_token, tokens_match

from .database import Base

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Roles the API enforces. "admin" may remove titles and delete files.
ROLE_ADMIN = "admin"
ROLE_USER = "user"

# The kinds of title Grotto knows about. Anime is a show (or movie) that met
# the anime rule in services/tmdb.py; it is a separate kind because it gets
# its own browse surface and its own Sonarr root folder.
KIND_MOVIE = "movie"
KIND_SHOW = "show"
KIND_ANIME = "anime"

# Which backend owns a title's availability.
SOURCE_SONARR = "sonarr"
SOURCE_RADARR = "radarr"

# Which TMDB namespace an id belongs to. TMDB numbers movies and TV
# separately, so an id only identifies a title together with one of these.
# This is not the same thing as `kind`: anime can be either namespace.
NAMESPACE_MOVIE = "movie"
NAMESPACE_TV = "tv"

# How much of a title a request asks for.
SCOPE_TITLE = "title"
SCOPE_SEASON = "season"
SCOPE_EPISODES = "episodes"

# Where a request stands. PENDING has not reached Sonarr/Radarr yet, which is
# the one state that shows as "Requested" on a title the server doesn't have.
# FAILED and CANCELLED are both dead ends but mean different things, and the
# difference is whose fault it is: FAILED is Grotto never getting the ask
# through, CANCELLED is the ask having arrived and then been undone on the
# server - the title removed from Sonarr/Radarr, or unmonitored so nothing is
# looking for it any more.
REQUEST_PENDING = "pending"
REQUEST_SENT = "sent"
REQUEST_AVAILABLE = "available"
REQUEST_FAILED = "failed"
REQUEST_CANCELLED = "cancelled"

# Statuses a request can still move out of on its own. Used by the dispatch
# loop to find its work, and by availability to decide what counts as
# "somebody has asked for this".
REQUEST_OPEN_STATUSES = (REQUEST_PENDING, REQUEST_SENT)

# How many dispatch attempts a request gets before it is given up on.
REQUEST_MAX_ATTEMPTS = 3

# How many recent searches one user keeps. The search start screen shows six,
# and anything older is trimmed as the seventh is saved.
RECENT_SEARCH_LIMIT = 6

# Which transport the player was handed. Stored nowhere - it is recomputed on
# every /play - but named here because both the stream route and the client
# switch on it.
PLAY_DIRECT = "direct"
PLAY_HLS = "hls"

# Where a subtitle track's text comes from. EMBEDDED is a stream inside the
# media file, which ffmpeg has to extract; EXTERNAL is a .srt Bazarr wrote next
# to it, which is read straight off disk.
SUBTITLE_EMBEDDED = "embedded"
SUBTITLE_EXTERNAL = "external"

# The four thumbs levels, as the rating control reads them.
RATING_HATE = -2
RATING_DISLIKE = -1
RATING_LIKE = 1
RATING_LOVE = 2
RATING_VALUES = (RATING_HATE, RATING_DISLIKE, RATING_LIKE, RATING_LOVE)


def utcnow() -> datetime:
    """
    Current UTC time as a naive datetime.

    The DateTime columns in this module are timezone-naive (they match
    ``func.now()`` on Postgres and SQLite), so every value written to them
    goes through here to keep comparisons consistent.
    """
    return datetime.now(UTC).replace(tzinfo=None)


class User(Base):
    """
    User model for authentication and account management.

    Stores user credentials, profile information, and account status.
    Passwords are hashed using bcrypt. Includes methods for password
    verification, password reset token generation, and account management.

    Attributes:
        id: Primary key, auto-incrementing user ID.
        email: Unique email address for user login and communication.
        username: Unique username for user identification.
        hashed_password: Bcrypt-hashed password (never store plain text).
        role: User role for permissions ("user", "admin", "moderator").
        is_superuser: Flag for superuser/root access.
        is_active: Whether account is active and can log in.
        email_verified: Whether email address has been verified.
        created_at: Timestamp of account creation.
        updated_at: Timestamp of last account update (auto-updated).
        reset_token_hash: SHA-256 digest of the current password reset token
            (nullable). The token itself is never stored.
        reset_token_expires_at: When the current reset token stops working.
    """

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False)
    username = Column(String, unique=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    role = Column(String, default=ROLE_USER)  # Roles: "user", "admin"
    is_superuser = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    email_verified = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())
    reset_token_hash = Column(String, unique=True, nullable=True)
    reset_token_expires_at = Column(DateTime, nullable=True)

    @property
    def is_admin(self) -> bool:
        """True when this account may use admin-only routes."""
        return self.role == ROLE_ADMIN

    def verify_password(self, password: str) -> bool:
        """
        Check if a plain password matches the hashed password.

        Args:
            password: Plain text password to verify.

        Returns:
            True if password matches, False otherwise.

        Example:
            >>> if user.verify_password("user_input"):
            >>>     # Password is correct
        """
        return pwd_context.verify(password, self.hashed_password)

    def set_password(self, password: str):
        """
        Hash and store a password securely.

        Uses bcrypt to hash the password before storing. Never stores
        plain text passwords.

        Args:
            password: Plain text password to hash and store.

        Example:
            >>> user.set_password("new_secure_password")
            >>> db.commit()
        """
        self.hashed_password = pwd_context.hash(password)

    def generate_reset_token(self, expires_in_minutes: int) -> str:
        """
        Generate a secure password reset token.

        Creates a URL-safe random token for password reset links. Only the
        token's hash and expiry are stored, so the plain token returned here
        is the only copy: email it to the user and discard it.

        Args:
            expires_in_minutes: How long the token stays valid.

        Returns:
            The plain text reset token to send to the user.

        Example:
            >>> token = user.generate_reset_token(60)
            >>> db.commit()
            >>> send_email(user.email, f"Reset link: /reset?token={token}")
        """
        token = generate_token()
        self.reset_token_hash = hash_token(token)
        self.reset_token_expires_at = utcnow() + timedelta(minutes=expires_in_minutes)
        return token

    def reset_token_is_valid(self, token: str) -> bool:
        """
        Check a presented password reset token against the stored hash.

        Args:
            token: The plain text token presented by the client.

        Returns:
            True if the token matches and has not expired, False otherwise.
        """
        if not self.reset_token_hash or not self.reset_token_expires_at:
            return False
        if self.reset_token_expires_at <= utcnow():
            return False
        return tokens_match(token, self.reset_token_hash)

    def clear_reset_token(self):
        """
        Clear password reset token after use.

        Should be called after successful password reset to invalidate
        the token and prevent reuse.

        Example:
            >>> user.set_password("new_password")
            >>> user.clear_reset_token()
            >>> db.commit()
        """
        self.reset_token_hash = None
        self.reset_token_expires_at = None


class RefreshToken(Base):
    """
    A single issued refresh token.

    Refresh tokens are opaque random strings stored only as a hash. They live
    in an httpOnly cookie and are rotated on every use: redeeming one revokes
    it and issues a replacement. A token that is presented after it was
    already revoked means the cookie leaked, so the whole family of tokens for
    that user is revoked.

    Attributes:
        id: Primary key.
        user_id: Owner of the token.
        token_hash: SHA-256 digest of the token. The token is never stored.
        expires_at: When the token stops being redeemable.
        created_at: When the token was issued.
        revoked_at: When the token was revoked, or None while it is live.
    """

    __tablename__ = "refresh_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash = Column(String, unique=True, nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    revoked_at = Column(DateTime, nullable=True)

    @property
    def is_active(self) -> bool:
        """True when the token has neither been revoked nor expired."""
        return self.revoked_at is None and self.expires_at > utcnow()

    def revoke(self):
        """Mark the token as revoked so it can never be redeemed again."""
        if self.revoked_at is None:
            self.revoked_at = utcnow()


class Title(Base):
    """
    Grotto's cached copy of a TMDB title.

    Every screen keys off ``tmdb_id``. TMDB is the only metadata source, so
    this table holds whatever the UI needs on a card without a round trip:
    art, genres, rating, certification. The full detail payload (cast, videos,
    recommendations) is not stored; it comes from the TMDB service's own cache.

    ``tmdb_id`` is only unique within a namespace - TMDB numbers movies and TV
    separately - so the natural key is (tmdb_id, tmdb_namespace). ``kind`` is
    derived metadata rather than part of the key, because anime lives in
    whichever namespace it was made in.

    Attributes:
        id: Primary key.
        tmdb_id: The TMDB id, unique per namespace rather than globally.
        tmdb_namespace: "movie" or "tv" - which TMDB endpoint the id is for.
        kind: One of "movie", "show", "anime". What the UI files it under.
        tvdb_id: TheTVDB id from TMDB's external_ids. Shows need it to reach
            Sonarr; a show without one can't be requested.
        imdb_id: IMDb id from external_ids, for outbound links.
        title: Display title.
        year: Release or first-air year.
        poster_path: TMDB poster path, e.g. "/abc.jpg". Not a full URL: the
            client builds those against the TMDB CDN at the size it needs.
        backdrop_path: TMDB backdrop path, same form.
        genres: Genre names, in TMDB's order.
        tmdb_rating: TMDB's 0-10 vote average.
        certification: Age rating for the configured region, e.g. "R", "TV-14".
        runtime: Minutes. Episode runtime for shows.
        overview: TMDB synopsis.
        tmdb_fetched_at: When the metadata above was last refreshed.
    """

    __tablename__ = "titles"
    __table_args__ = (
        UniqueConstraint("tmdb_id", "tmdb_namespace", name="uq_titles_tmdb_id_namespace"),
    )

    id = Column(Integer, primary_key=True, index=True)
    tmdb_id = Column(Integer, nullable=False, index=True)
    tmdb_namespace = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    tvdb_id = Column(Integer, nullable=True, index=True)
    imdb_id = Column(String, nullable=True)
    title = Column(String, nullable=False)
    year = Column(Integer, nullable=True)
    poster_path = Column(String, nullable=True)
    backdrop_path = Column(String, nullable=True)
    genres = Column(JSON, nullable=False, default=list)
    tmdb_rating = Column(Float, nullable=True)
    certification = Column(String, nullable=True)
    runtime = Column(Integer, nullable=True)
    overview = Column(Text, nullable=True)
    tmdb_fetched_at = Column(DateTime, nullable=True)

    @property
    def is_series(self) -> bool:
        """True when this title lives in Sonarr rather than Radarr."""
        return self.kind in (KIND_SHOW, KIND_ANIME)


class TitleAvailability(Base):
    """
    The latest snapshot of where a title stands on the server.

    One row per title. Written through whenever something reads a title and
    finds the snapshot stale, so ``synced_at`` is both the cache timestamp and
    the freshness check.

    ``available_at`` is the one field that can't be recomputed after the fact:
    it records the moment a title went from not-ready to ready, which is what
    "Arrived yesterday" and the arrival notifications read. It is only ever
    stamped on that transition, never backfilled.

    Attributes:
        id: Primary key.
        title_id: The title this describes.
        source: "sonarr" or "radarr", or None when the title is in neither.
        source_id: The Sonarr series id or Radarr movie id.
        status: One of the AvailabilityStatus values.
        episodes_have: Episodes with a file. None for movies.
        episodes_total: Episodes Sonarr knows about. None for movies.
        progress_pct: Download progress 0-100 while status is "downloading".
        quality: Quality of the file on disk, e.g. "Bluray-1080p".
        audio_languages: Audio languages in the file, as Sonarr/Radarr's
            mediaInfo reports them.
        subtitle_languages: Subtitle languages embedded in the file.
        monitored: Whether Sonarr/Radarr is watching for this title.
        available_at: When the title first became ready.
        synced_at: When this snapshot was taken.

    The two language columns are what the detail page's "On your server" and
    "Subtitles" lines read. They come from Sonarr/Radarr's mediaInfo, which is
    free with the availability call. The streaming slice replaces them with
    ffprobe's answer in ``media_files``, which also knows about external
    Bazarr subtitles that Sonarr/Radarr can't see.
    """

    __tablename__ = "title_availability"

    id = Column(Integer, primary_key=True, index=True)
    title_id = Column(
        Integer,
        ForeignKey("titles.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    source = Column(String, nullable=True)
    source_id = Column(Integer, nullable=True)
    status = Column(String, nullable=False)
    episodes_have = Column(Integer, nullable=True)
    episodes_total = Column(Integer, nullable=True)
    progress_pct = Column(Integer, nullable=True)
    quality = Column(String, nullable=True)
    audio_languages = Column(JSON, nullable=False, default=list)
    subtitle_languages = Column(JSON, nullable=False, default=list)
    monitored = Column(Boolean, nullable=False, default=False)
    available_at = Column(DateTime, nullable=True)
    synced_at = Column(DateTime, nullable=False, default=func.now())

    def is_fresh(self, ttl_seconds: int) -> bool:
        """True when this snapshot is recent enough to serve without re-reading."""
        if self.synced_at is None:
            return False
        return (utcnow() - self.synced_at).total_seconds() < ttl_seconds


class Episode(Base):
    """
    One episode of a show, as Sonarr and TMDB together describe it.

    Sonarr owns whether the file exists and what's downloading; TMDB owns the
    name, synopsis, still, and air date. Rows are upserted by
    (title_id, season, number) whenever a season is read.

    Attributes:
        id: Primary key.
        title_id: The show this belongs to.
        season: Season number. Season 0 is specials.
        number: Episode number within the season.
        name: Episode title from TMDB.
        overview: Episode synopsis from TMDB.
        air_date: First air date from TMDB.
        runtime: Minutes.
        still_path: TMDB still path, e.g. "/abc.jpg".
        sonarr_episode_id: Sonarr's episode id, used to key the download queue.
        has_file: Whether Sonarr reports a file on disk.
        status: One of the AvailabilityStatus values, for this episode alone.
        progress_pct: Download progress 0-100 while this episode is downloading.
        synced_at: When this row was last written.
    """

    __tablename__ = "episodes"
    __table_args__ = (
        UniqueConstraint("title_id", "season", "number", name="uq_episodes_title_season_number"),
    )

    id = Column(Integer, primary_key=True, index=True)
    title_id = Column(
        Integer, ForeignKey("titles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    season = Column(Integer, nullable=False)
    number = Column(Integer, nullable=False)
    name = Column(String, nullable=True)
    overview = Column(Text, nullable=True)
    air_date = Column(Date, nullable=True)
    runtime = Column(Integer, nullable=True)
    still_path = Column(String, nullable=True)
    sonarr_episode_id = Column(Integer, nullable=True, index=True)
    has_file = Column(Boolean, nullable=False, default=False)
    status = Column(String, nullable=False)
    progress_pct = Column(Integer, nullable=True)
    synced_at = Column(DateTime, nullable=False, default=func.now())

    @property
    def has_aired(self) -> bool:
        """True when the air date is in the past, or unknown."""
        if self.air_date is None:
            return True
        return self.air_date <= date.today()


class MediaFile(Base):
    """
    One file on disk, as ffprobe describes it.

    The bridge between Sonarr/Radarr - which know *where* the file is - and the
    player, which needs to know what is inside it before it can decide between
    direct play and a transcode. Probed once and then reused: the contents of a
    file don't change, so ``probed_at`` is a "have we looked at this" marker
    rather than a cache expiry.

    ``path`` is the path as *this process* can read it, already translated
    through MEDIA_PATH_MAP, because that is the only form anything here can
    open. The natural key is the path: Sonarr re-numbers its episode files on
    an upgrade, and keying on their id would orphan a row - along with the
    watch progress hanging off it - every time a file was replaced.

    Attributes:
        id: Primary key. What a signed stream URL names.
        title_id: The title this file belongs to.
        episode_id: The episode, for a series. None for a film.
        path: Absolute path, as this process sees it.
        size: Bytes, as of the probe. Range requests read the live size.
        container: Format short name, e.g. "matroska,webm" or "mov,mp4".
        video_codec: e.g. "h264", "hevc".
        color_transfer: The transfer curve, e.g. "smpte2084" for HDR10. What
            decides whether a transcode has to tone-map; stored so finding
            out doesn't mean re-probing a 27 GB remux.
        audio_tracks: ``[{index, codec, language, channels, title, default}]``
            in the player's audio menu order.
        subtitle_tracks: The same for text tracks, plus ``{source, forced,
            sdh}``. External Bazarr files are in here too, with their path.
        duration_s: Length in seconds. What the scrub bar is drawn against.
        intro_start_s / intro_end_s: The intro's chapter bounds, when the file
            has a chapter that reads like one. Drives Skip intro.
        credits_start_s: Where the credits chapter begins, which is when the
            up-next card is offered.
        probe_error: Why the last probe failed, or None. A file that can't be
            probed is still a row, so the next pass doesn't retry it forever
            and the player can say something useful.
        probed_at: When ffprobe last read it.
    """

    __tablename__ = "media_files"
    __table_args__ = (UniqueConstraint("path", name="uq_media_files_path"),)

    id = Column(Integer, primary_key=True, index=True)
    title_id = Column(
        Integer, ForeignKey("titles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    episode_id = Column(
        Integer, ForeignKey("episodes.id", ondelete="CASCADE"), nullable=True, index=True
    )
    path = Column(String, nullable=False)
    size = Column(BigInteger, nullable=True)
    container = Column(String, nullable=True)
    video_codec = Column(String, nullable=True)
    color_transfer = Column(String, nullable=True)
    audio_tracks = Column(JSON, nullable=False, default=list)
    subtitle_tracks = Column(JSON, nullable=False, default=list)
    duration_s = Column(Float, nullable=True)
    intro_start_s = Column(Float, nullable=True)
    intro_end_s = Column(Float, nullable=True)
    credits_start_s = Column(Float, nullable=True)
    probe_error = Column(Text, nullable=True)
    probed_at = Column(DateTime, nullable=True)

    @property
    def is_probed(self) -> bool:
        """True when ffprobe has read this file and got an answer."""
        return self.probed_at is not None and self.probe_error is None


class WatchProgress(Base):
    """
    How far one user got through one file.

    Keyed by (user, media file) rather than (user, title): a show's progress is
    per episode, and the episode is the file. ``title_id`` is carried alongside
    so Continue watching can group by title in one query instead of joining
    back through the file.

    ``completed`` is sticky. It is set when the viewer passes
    PROGRESS_COMPLETE_PCT and is never unset by a later save, because
    re-opening something you finished - and quitting after a minute - should
    not put it back in Continue watching. Starting it over explicitly is what
    clears it.

    Attributes:
        id: Primary key.
        user_id: Whose progress.
        media_file_id: The file they were watching.
        title_id: Its title, denormalised for the Continue watching query.
        episode_id: Its episode, for a series. None for a film.
        position_s: Where they stopped, in seconds.
        duration_s: The file's length as the player knew it, so "12 minutes
            left" can be computed without re-reading the file.
        completed: Whether they got far enough to count as having watched it.
        updated_at: When this was last written. Continue watching's order.
    """

    __tablename__ = "watch_progress"
    __table_args__ = (
        UniqueConstraint("user_id", "media_file_id", name="uq_watch_progress_user_file"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    media_file_id = Column(
        Integer,
        ForeignKey("media_files.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title_id = Column(
        Integer, ForeignKey("titles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    episode_id = Column(
        Integer, ForeignKey("episodes.id", ondelete="CASCADE"), nullable=True, index=True
    )
    position_s = Column(Float, nullable=False, default=0.0)
    duration_s = Column(Float, nullable=True)
    completed = Column(Boolean, nullable=False, default=False)
    updated_at = Column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False, index=True
    )

    def percent(self) -> int:
        """How far through, 0-100. Zero when the duration isn't known."""
        if not self.duration_s:
            return 0
        return max(0, min(100, round(self.position_s / self.duration_s * 100)))


class UserPreferences(Base):
    """
    The player settings one user wants remembered.

    One row per user, created on first write. Everything is nullable and means
    "no preference": the player then follows the file's own default track and
    its own defaults for the rest, which is the right answer for an account
    that has never opened the captions panel.

    Attributes:
        id: Primary key.
        user_id: Whose preferences.
        audio_lang: Preferred audio language, as a track's language tag.
        subtitle_lang: Preferred subtitle language, or "off" for none. Stored
            rather than derived because "off" is a choice, not an absence.
        subtitle_size: "S", "M", or "L".
        subtitle_bg: Whether captions are drawn on a box rather than a shadow.
        autoplay_next: Whether the end card counts down into the next episode.
        updated_at: When they last changed anything.
    """

    __tablename__ = "user_preferences"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_preferences_user"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    audio_lang = Column(String, nullable=True)
    subtitle_lang = Column(String, nullable=True)
    subtitle_size = Column(String, nullable=True)
    subtitle_bg = Column(Boolean, nullable=True)
    autoplay_next = Column(Boolean, nullable=True)
    updated_at = Column(
        DateTime, default=func.now(), onupdate=func.now(), nullable=False
    )


class Request(Base):
    """
    One ask for something the server doesn't have yet.

    A request is written before anything is sent to Sonarr or Radarr, so the
    row is the record of the ask rather than of the add: if the dispatch fails,
    the request still exists and can be retried. That is also what lets a title
    read as "Requested" in the short window before it reaches Sonarr/Radarr -
    rule 3 of the availability order.

    Scope is what the user pressed. ``title`` is the whole thing (every season
    of a show); ``season`` is one season; ``episodes`` is the "Request missing
    episodes" button, which monitors specific episodes and searches for them
    rather than adding anything.

    Attributes:
        id: Primary key.
        user_id: Who asked. Requests are per-user even though the result is
            shared, because the quota and the arrival notification are per-user.
        title_id: What was asked for.
        scope: One of SCOPE_TITLE, SCOPE_SEASON, SCOPE_EPISODES.
        seasons: Season numbers, for the season and episodes scopes.
        episodes: ``[[season, number], ...]`` for the episodes scope.
        status: One of the REQUEST_* values.
        attempts: How many times dispatch has been tried. At
            REQUEST_MAX_ATTEMPTS the request is marked failed and left alone.
        last_error: Why the last attempt failed, for the admin and the user's
            "request failed" notification in a later slice.
        created_at: When the user asked.
        next_attempt_at: The earliest the dispatch loop should try again.
            Backoff is expressed as a time rather than a sleep so it survives
            a restart.
        dispatched_at: When Sonarr/Radarr accepted it. Also what decides
            whether a request is old enough to be judged gone rather than
            merely not showing up in the library yet.
        fulfilled_at: When the title became watchable.
    """

    __tablename__ = "requests"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title_id = Column(
        Integer, ForeignKey("titles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope = Column(String, nullable=False, default=SCOPE_TITLE)
    seasons = Column(JSON, nullable=False, default=list)
    episodes = Column(JSON, nullable=False, default=list)
    status = Column(String, nullable=False, default=REQUEST_PENDING, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    next_attempt_at = Column(DateTime, nullable=True)
    dispatched_at = Column(DateTime, nullable=True)
    fulfilled_at = Column(DateTime, nullable=True)

    @property
    def is_open(self) -> bool:
        """True while the request hasn't arrived and hasn't been given up on."""
        return self.status in REQUEST_OPEN_STATUSES


class ListItem(Base):
    """
    One title on one user's list.

    ``added_at`` is load-bearing rather than bookkeeping: My list's default
    sort reads it, the "Arrived" subtitle is only shown when the title became
    available *after* it was saved, and Undo restores the original value so an
    accidental removal doesn't reorder the list.

    Attributes:
        id: Primary key.
        user_id: Whose list.
        title_id: What's on it.
        added_at: When it was saved.
    """

    __tablename__ = "list_items"
    __table_args__ = (
        UniqueConstraint("user_id", "title_id", name="uq_list_items_user_title"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title_id = Column(
        Integer, ForeignKey("titles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    added_at = Column(DateTime, default=func.now(), nullable=False)


class RecentSearch(Base):
    """
    One search a user finished, for the search start screen.

    Only *committed* searches are written: pressing Enter, or opening a result.
    Every keystroke would otherwise end up here, and a list of prefixes of what
    you typed is not a list of things you searched for.

    The last RECENT_SEARCH_LIMIT per user are kept, newest first. Saving a
    query that is already there moves it to the top rather than repeating it,
    which is why the text is matched case-insensitively instead of being a
    unique column: "the matrix" and "The Matrix" are the same search.

    Attributes:
        id: Primary key. The DELETE endpoint takes it, so the client can
            remove one chip without sending the text back.
        user_id: Whose history.
        query: What they searched for, as they typed it.
        searched_at: When they last searched it.
    """

    __tablename__ = "recent_searches"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    query = Column(String, nullable=False)
    searched_at = Column(DateTime, default=func.now(), nullable=False, index=True)


class Rating(Base):
    """
    One user's thumbs rating of one title.

    Four levels rather than a star scale, because the control has four
    buttons: Hate, Dislike, Like, Love. Clearing a rating deletes the row, so
    "no opinion" is the absence of a row rather than a fifth value - which is
    what makes "Because you loved" a plain query.

    Attributes:
        id: Primary key.
        user_id: Who rated it.
        title_id: What they rated.
        value: One of RATING_VALUES.
        created_at: When they first rated it.
        updated_at: When they last changed it. "Because you loved" breaks ties
            on this, so the row reflects what you thought most recently.
    """

    __tablename__ = "ratings"
    __table_args__ = (
        UniqueConstraint("user_id", "title_id", name="uq_ratings_user_title"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title_id = Column(
        Integer, ForeignKey("titles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    value = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
