"""
stream.py

Grotto serves the files itself. No Jellyfin, no Plex: this module is the whole
media server.

Four jobs, in the order a play goes through them:

1. **Locate.** Sonarr and Radarr know where a file is. Translate the path they
   report into one this process can open (MEDIA_PATH_MAP) and refuse anything
   outside MEDIA_ROOT.
2. **Probe.** Read what's inside it once, through app/services/probe.py, and
   store it in `media_files` so the next play costs nothing.
3. **Sign.** A ``<video>`` element can't send an Authorization header, so the
   stream URL carries its own proof: an HMAC over the user, the file, and an
   expiry. The JWT never goes in a URL.
4. **Serve.** Direct play with HTTP range requests when the browser can take
   the file as it is, and HLS through ffmpeg when it can't.

The HLS half is deliberately session-less. Each segment is produced on demand
by its own short ffmpeg run and cached on disk, so seeking anywhere in a
two-hour film costs one segment rather than a re-start of a long-running
encode, and a server restart loses nothing. The cost is ffmpeg's startup per
segment, which is milliseconds against a six-second segment.

Example:
    from app.services.stream import StreamService

    service = StreamService()
    payload = await service.start(db, user_id=1, tmdb_id=603, kind=TitleKind.MOVIE)
    print(payload.mode, payload.url)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    NAMESPACE_TV,
    PLAY_DIRECT,
    PLAY_HLS,
    Episode,
    MediaFile,
    Title,
    utcnow,
)
from app.schemas.titles import TitleKind
from app.services.availability import EpisodeStatus
from app.services.library import BACKEND_ERRORS
from app.services.probe import ProbeError, ProbeResult, probe_file
from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient
from app.services.titles import TitleService, get_or_create
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# The quality presets the player's settings panel offers, in its order. The
# first is always direct play or a straight remux - "Original" - and the rest
# re-encode down. Each is (height, video kbps, audio kbps).
#
# Nothing here goes *up*: transcoding 1080p to 4K would cost the GPU a great
# deal to invent detail that isn't in the file.
QUALITY_PRESETS: dict[str, tuple[int, int, int]] = {
    "original": (0, 0, 0),
    "1080p": (1080, 8000, 192),
    "720p": (720, 4000, 160),
    "480p": (480, 1800, 128),
}

# The order the panel lists them in.
QUALITY_ORDER = ("original", "1080p", "720p", "480p")

# ffmpeg encoder names per hardware family, with the decoder hint that pairs
# with it. Full hardware decode is left off deliberately: NVDEC refuses some
# of the odd profiles that turn up in scene releases, and falling back to a
# software decode into a hardware encode still gets most of the benefit
# without a class of files that simply won't play.
HARDWARE_ENCODERS = {
    "nvenc": "h264_nvenc",
    "vaapi": "h264_vaapi",
    "qsv": "h264_qsv",
}

SOFTWARE_ENCODER = "libx264"

# How long one segment transcode gets. A six-second segment that takes two
# minutes means something is badly wrong, and the client has given up anyway.
SEGMENT_TIMEOUT_SECONDS = 120

# Segments are named by their index so the playlist and the cache agree
# without storing a manifest.
SEGMENT_SUFFIX = ".ts"


class StreamError(Exception):
    """Raised when a file can't be served: missing, unreadable, or unplayable."""


class SignatureError(Exception):
    """Raised when a stream URL's signature is missing, wrong, or expired."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _path_map() -> list[tuple[str, str]]:
    """
    The configured path rewrites, longest source first.

    Longest first so a more specific mapping wins: with both `/media` and
    `/media/anime` mapped, a path under `/media/anime` should take the second.
    """
    raw = get_settings().MEDIA_PATH_MAP.strip()
    if not raw:
        return []

    pairs: list[tuple[str, str]] = []
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        source, _, target = part.partition("=")
        source, target = source.strip(), target.strip()
        if source and target:
            pairs.append((source.rstrip("/"), target.rstrip("/")))

    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def translate_path(reported: str) -> str:
    """
    Turn the path Sonarr or Radarr reported into one this process can open.

    In production the media root is mounted at the same path the *arrs use, so
    this is the identity and MEDIA_PATH_MAP is empty. It exists for the case
    where it isn't - the API on the host, Sonarr in a container - where they
    say `/media/movies/x.mkv` and the file is at `$MEDIA_ROOT/movies/x.mkv`.

    The *arrs always report POSIX paths, whatever this process runs on, so the
    prefix comparison is done on POSIX parts rather than with the local
    flavour of Path.
    """
    candidate = PurePosixPath(reported)
    for source, target in _path_map():
        prefix = PurePosixPath(source)
        if candidate == prefix or prefix in candidate.parents:
            return str(Path(target) / candidate.relative_to(prefix))
    return reported


def within_media_root(path: str) -> bool:
    """
    Whether a path really sits inside MEDIA_ROOT.

    The jail. Every path Grotto opens comes from Sonarr or Radarr rather than
    from a user, so this is a second line rather than the first - but a
    compromised or misconfigured *arr reporting `/etc/shadow` as a movie file
    should not turn the player into a file-read endpoint.

    Symlinks are resolved before the comparison: a link inside the media root
    pointing out of it is exactly the case a prefix check on the unresolved
    path would wave through.
    """
    root = get_settings().MEDIA_ROOT
    if not root:
        return False
    try:
        resolved = Path(path).resolve(strict=False)
        resolved_root = Path(root).resolve(strict=False)
    except OSError:
        return False
    return resolved == resolved_root or resolved_root in resolved.parents


def resolve_media_path(reported: str) -> str:
    """
    Translate a reported path and check it is readable and in bounds.

    Raises:
        StreamError: The path is outside MEDIA_ROOT, or there is no file there.
    """
    path = translate_path(reported)
    if not within_media_root(path):
        raise StreamError(f"Media path is outside MEDIA_ROOT: {reported}")
    if not os.path.isfile(path):
        raise StreamError(f"Media file isn't readable: {path}")
    return path


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StreamGrant:
    """
    What a signed URL permits: one user, one file, one kind of resource.

    ``resource`` is in the signature as well as the ids, so a signature for a
    subtitle track can't be replayed against the file itself. They expire
    together, which is what keeps one play from needing four round trips of
    re-signing.
    """

    user_id: int
    file_id: int
    resource: str
    expires_at: int

    def payload(self) -> str:
        """The exact bytes that get signed. Order matters; it's the contract."""
        return f"{self.user_id}:{self.file_id}:{self.resource}:{self.expires_at}"


def _signing_key() -> bytes:
    key = get_settings().STREAM_SIGNING_KEY
    if not key:
        # Refusing to serve is the only safe answer: a default key would mean
        # every Grotto install shares one, and anybody could mint a URL.
        raise StreamError("STREAM_SIGNING_KEY isn't configured; streaming is disabled")
    return key.encode("utf-8")


def sign(grant: StreamGrant) -> str:
    """The signature for a grant, as a hex digest."""
    return hmac.new(
        _signing_key(), grant.payload().encode("utf-8"), hashlib.sha256
    ).hexdigest()


def sign_for(user_id: int, file_id: int, resource: str) -> tuple[str, int]:
    """
    Mint a signature for a resource, and say when it expires.

    Returns ``(signature, expires_at)``. The expiry goes in the URL too: it is
    part of the signed payload, so a client can't extend it, and having it
    in the clear is what lets the player re-sign before it lapses rather than
    discovering it mid-film.
    """
    expires_at = int(time.time()) + get_settings().STREAM_URL_TTL_SECONDS
    grant = StreamGrant(
        user_id=user_id, file_id=file_id, resource=resource, expires_at=expires_at
    )
    return sign(grant), expires_at


def verify(
    user_id: int, file_id: int, resource: str, expires_at: int, signature: str
) -> None:
    """
    Check a presented signature, or raise.

    Compared in constant time, and the expiry is checked after the signature
    so a wrong signature and a lapsed one take the same path.

    Raises:
        SignatureError: The signature doesn't match, or it has expired.
    """
    grant = StreamGrant(
        user_id=user_id, file_id=file_id, resource=resource, expires_at=expires_at
    )
    if not signature or not hmac.compare_digest(sign(grant), signature):
        raise SignatureError("Stream signature doesn't match")
    if expires_at <= int(time.time()):
        raise SignatureError("Stream signature has expired")


# ---------------------------------------------------------------------------
# Finding the file behind a title
# ---------------------------------------------------------------------------


@dataclass
class LocatedFile:
    """
    A file Sonarr or Radarr says exists, before Grotto has looked at it.

    ``episode`` is None for a film. ``season``/``number`` are carried
    separately from the Episode row because the row may not exist yet - a
    season nobody has opened in the UI has no `episodes` rows - and the file
    is still playable.
    """

    path: str
    quality: str | None = None
    season: int | None = None
    number: int | None = None


class MediaLocator:
    """
    Asks Sonarr and Radarr where a title's files are.

    Separate from the rest of the service so the lookups - which are
    synchronous HTTP to the *arrs - can be faked wholesale in tests, and run
    off the event loop in production.
    """

    def __init__(
        self, sonarr: SonarrClient | None = None, radarr: RadarrClient | None = None
    ) -> None:
        self._sonarr = sonarr
        self._radarr = radarr

    @property
    def sonarr(self) -> SonarrClient:
        if self._sonarr is None:
            self._sonarr = SonarrClient()
        return self._sonarr

    @property
    def radarr(self) -> RadarrClient:
        if self._radarr is None:
            self._radarr = RadarrClient()
        return self._radarr

    async def movie_file(self, tmdb_id: int) -> LocatedFile:
        """
        Where Radarr keeps a film.

        Raises:
            StreamError: Radarr doesn't have it, has no file for it, or
                couldn't be reached.
        """
        return await asyncio.to_thread(self._movie_file, tmdb_id)

    def _movie_file(self, tmdb_id: int) -> LocatedFile:
        try:
            movie = self.radarr.find_in_library_by_tmdb_id(tmdb_id)
        except BACKEND_ERRORS as e:
            raise StreamError(f"Radarr couldn't be reached: {e}") from e

        if movie is None:
            raise StreamError("Radarr doesn't have this film")

        file_record = movie.raw.get("movieFile") or {}
        path = file_record.get("path")
        if not path:
            # Radarr reports the file's path relative to the movie folder on
            # some versions, and only the folder on the movie itself.
            relative = file_record.get("relativePath")
            folder = movie.raw.get("path")
            if relative and folder:
                path = str(PurePosixPath(folder) / relative)

        if not path:
            raise StreamError("Radarr has no file for this film yet")

        return LocatedFile(
            path=path,
            quality=((file_record.get("quality") or {}).get("quality") or {}).get("name"),
        )

    async def episode_file(
        self, tvdb_id: int | None, season: int, number: int
    ) -> LocatedFile:
        """
        Where Sonarr keeps one episode.

        Raises:
            StreamError: Sonarr doesn't have the series or the episode's file,
                or couldn't be reached.
        """
        return await asyncio.to_thread(self._episode_file, tvdb_id, season, number)

    def _episode_file(
        self, tvdb_id: int | None, season: int, number: int
    ) -> LocatedFile:
        if not tvdb_id:
            raise StreamError("This show has no TVDB id, so Sonarr can't be asked")

        try:
            series = self.sonarr.find_in_library_by_tvdb_id(tvdb_id)
            if series is None:
                raise StreamError("Sonarr doesn't have this show")
            records = self.sonarr.get_episodes(series.id)
        except StreamError:
            raise
        except BACKEND_ERRORS as e:
            raise StreamError(f"Sonarr couldn't be reached: {e}") from e

        for record in records:
            if (
                record.get("seasonNumber") != season
                or record.get("episodeNumber") != number
            ):
                continue
            file_record = record.get("episodeFile") or {}
            path = file_record.get("path")
            if not path:
                raise StreamError(f"Sonarr has no file for S{season}E{number} yet")
            return LocatedFile(
                path=path,
                quality=((file_record.get("quality") or {}).get("quality") or {}).get(
                    "name"
                ),
                season=season,
                number=number,
            )

        raise StreamError(f"Sonarr doesn't know about S{season}E{number}")

    async def episode_numbers_with_files(self, tvdb_id: int | None) -> set[tuple[int, int]]:
        """
        Every (season, episode) Sonarr has a file for.

        What the next-episode card needs: whether the episode after this one
        is playable is a question about files, and asking for each one in turn
        would be a call per episode.
        """
        if not tvdb_id:
            return set()
        return await asyncio.to_thread(self._episode_numbers_with_files, tvdb_id)

    def _episode_numbers_with_files(self, tvdb_id: int) -> set[tuple[int, int]]:
        try:
            series = self.sonarr.find_in_library_by_tvdb_id(tvdb_id)
            if series is None:
                return set()
            records = self.sonarr.get_episodes(series.id)
        except BACKEND_ERRORS:
            return set()

        return {
            (record["seasonNumber"], record["episodeNumber"])
            for record in records
            if record.get("hasFile")
            and record.get("seasonNumber") is not None
            and record.get("episodeNumber") is not None
        }


# ---------------------------------------------------------------------------
# The media file cache
# ---------------------------------------------------------------------------


class MediaFileService:
    """
    Keeps `media_files` in step with what's on disk.

    A file is probed the first time anyone plays it and then never again: the
    contents of a file don't change, and a replaced file is a different path,
    which is a different row.
    """

    def __init__(self, locator: MediaLocator | None = None) -> None:
        self._locator = locator

    @property
    def locator(self) -> MediaLocator:
        if self._locator is None:
            self._locator = MediaLocator()
        return self._locator

    async def for_movie(self, db: AsyncSession, title: Title) -> MediaFile:
        """The `media_files` row for a film, locating and probing if need be."""
        located = await self.locator.movie_file(title.tmdb_id)
        return await self.ensure(db, title, located, episode=None)

    async def for_episode(
        self, db: AsyncSession, title: Title, season: int, number: int
    ) -> MediaFile:
        """
        The `media_files` row for one episode.

        The `episodes` row is created if it isn't there yet. It often isn't:
        the rows are normally written when a season is opened in the UI or
        when the title's availability is read, and neither has necessarily
        happened - playing straight from a Continue watching card reaches
        here having touched neither.

        Creating it matters because everything that makes an episode *an
        episode* hangs off that row: the progress is keyed to it, which is
        what gives the still card its "S1 · E2", lets the next-episode card
        find what follows, and puts "Watched" on the episode list. Without
        it the progress would be stored against a file and attributable to
        nothing.
        """
        located = await self.locator.episode_file(title.tvdb_id, season, number)
        episode = await self.ensure_episode_row(db, title.id, season, number)
        return await self.ensure(db, title, located, episode=episode)

    @staticmethod
    async def ensure_episode_row(
        db: AsyncSession, title_id: int, season: int, number: int
    ) -> Episode:
        """
        The `episodes` row for one episode, created if it is missing.

        A row created here carries only what is known for certain: Sonarr
        reported a file, so the status is ready and `has_file` is true. The
        name, synopsis, still, and air date are TMDB's and arrive when the
        season is actually opened - they are all optional on screen, so an
        episode with none of them still plays and still shows its number.
        """
        row, _ = await get_or_create(
            db,
            Episode,
            defaults={"status": EpisodeStatus.READY.value, "has_file": True},
            title_id=title_id,
            season=season,
            number=number,
        )
        return row

    async def ensure(
        self,
        db: AsyncSession,
        title: Title,
        located: LocatedFile,
        episode: Episode | None,
    ) -> MediaFile:
        """
        The row for a located file, probing it if it hasn't been read yet.

        Raises:
            StreamError: The file is out of bounds, missing, or unprobeable.
        """
        path = resolve_media_path(located.path)

        row, _ = await get_or_create(
            db, MediaFile, defaults={"title_id": title.id}, path=path
        )
        # A file can move between a title's folders - Sonarr renaming a season
        # pack - and the row should follow the title it is actually under.
        row.title_id = title.id
        if episode is not None:
            row.episode_id = episode.id

        if not row.is_probed:
            await self.probe_into(row, path)

        await db.flush()

        if row.probe_error:
            raise StreamError(row.probe_error)
        return row

    async def probe_into(self, row: MediaFile, path: str) -> None:
        """
        Run ffprobe and write the answer onto a row.

        A failed probe is stored rather than raised past here, so the next
        pass doesn't retry a file that will never work and the player has
        something to say about it.
        """
        row.probed_at = utcnow()
        try:
            result = await probe_file(path)
        except ProbeError as e:
            logger.warning(f"Probe failed for {path}: {e}")
            row.probe_error = str(e)
            return

        row.probe_error = None
        row.container = result.container
        row.video_codec = result.video_codec
        row.color_transfer = result.color_transfer
        row.audio_tracks = result.audio_tracks
        row.subtitle_tracks = result.subtitle_tracks
        row.duration_s = result.duration_s
        row.size = result.size
        row.intro_start_s = result.intro_start_s
        row.intro_end_s = result.intro_end_s
        row.credits_start_s = result.credits_start_s

    async def reprobe_unread(self, db: AsyncSession, limit: int) -> int:
        """
        Probe rows nothing has read yet. The probe job's one pass.

        Rows arrive unprobed when something records progress or lists a file
        without playing it. Everything the player itself touches is probed
        inline, so this is a sweeper rather than the main path.
        """
        rows = list(
            await db.scalars(
                select(MediaFile).where(MediaFile.probed_at.is_(None)).limit(limit)
            )
        )
        for row in rows:
            if not within_media_root(row.path) or not os.path.isfile(row.path):
                row.probe_error = f"Media file isn't readable: {row.path}"
                row.probed_at = utcnow()
                continue
            await self.probe_into(row, row.path)
        if rows:
            await db.commit()
        return len(rows)

    @staticmethod
    async def episode_row(
        db: AsyncSession, title_id: int, season: int, number: int
    ) -> Episode | None:
        """
        The stored `episodes` row for one episode, or None.

        May legitimately be None: a season nobody has opened in the UI has no
        rows yet, and the file is still playable. Callers use it for the
        episode's name and still, both of which are optional on screen.
        """
        return await db.scalar(
            select(Episode).where(
                Episode.title_id == title_id,
                Episode.season == season,
                Episode.number == number,
            )
        )

    @staticmethod
    def as_probe_result(row: MediaFile) -> ProbeResult:
        """
        A stored row back as a ProbeResult.

        So the direct-play and transcode decisions live in one place - on
        ProbeResult - rather than being re-derived from columns here.
        """
        return ProbeResult(
            container=row.container,
            video_codec=row.video_codec,
            color_transfer=row.color_transfer,
            duration_s=row.duration_s,
            size=row.size,
            audio_tracks=list(row.audio_tracks or []),
            subtitle_tracks=list(row.subtitle_tracks or []),
            intro_start_s=row.intro_start_s,
            intro_end_s=row.intro_end_s,
            credits_start_s=row.credits_start_s,
        )


# ---------------------------------------------------------------------------
# Transport choice
# ---------------------------------------------------------------------------


def choose_mode(row: MediaFile, quality: str) -> str:
    """
    Direct play or HLS, for a file and a requested quality.

    Asking for anything but "original" is asking for a re-encode, so it is
    always HLS however browser-ready the file is - that is what the quality
    menu means. "original" is direct play when the browser can take the file,
    and HLS otherwise.
    """
    if quality != "original":
        return PLAY_HLS
    return PLAY_DIRECT if MediaFileService.as_probe_result(row).can_direct_play else PLAY_HLS


def available_qualities(row: MediaFile) -> list[dict[str, Any]]:
    """
    The quality options the settings panel shows for this file, in its order.

    "Original" is labelled with what actually happens to it - direct play, a
    remux, or a convert - because the panel's note is the only place the user
    finds out whether the server is working hard for them. Presets above the
    file's own resolution are dropped: there is nothing to gain.
    """
    result = MediaFileService.as_probe_result(row)
    if result.can_direct_play:
        note = "Direct play"
    elif result.needs_transcode:
        note = "Converted"
    else:
        note = "Repackaged"

    options: list[dict[str, Any]] = [
        {"id": "original", "label": "Original", "note": note}
    ]
    for key in QUALITY_ORDER[1:]:
        height, _, _ = QUALITY_PRESETS[key]
        options.append({"id": key, "label": key, "note": "Converted", "height": height})
    return options


# ---------------------------------------------------------------------------
# HLS
# ---------------------------------------------------------------------------


def _scale_filter(height: int) -> str:
    """
    Scale to a preset height, keeping the aspect ratio.

    `-2` rounds the width to an even number, which every H.264 profile
    requires. `min(h,ih)` is what stops a 720p file being "upgraded" to 1080p
    by a preset - there is nothing to gain from inventing pixels.
    """
    return f"scale=-2:'min({height},ih)'"


def _filter_chain(
    height: int, hdr: bool, tonemap: str
) -> tuple[list[str], str, str]:
    """
    The filter chain for a transcoded segment, and any flags it needs.

    Returns ``(input_args, vf, pix_fmt)``. The args go *before* ``-i``,
    because initialising a hardware filter device has to happen before the
    input is opened. The pixel format is whatever the chain actually ends on,
    so the encoder is never asked to convert again - see below.

    Two jobs: scale when a preset asked for one, and get the picture to 8-bit
    SDR, which is all a browser's H.264 decoder accepts.

    The second is where the work is. An HDR source needs a real **tone map**,
    not just a pixel-format conversion: converting the format alone leaves the
    PQ curve being interpreted as if it were Rec.709, and the picture comes
    out dull, washed out and grey. Two ways to do it:

    - ``opencl`` runs it on the GPU, which on a 4K remux is the difference
      between about twice real time and barely keeping up at all.
    - ``software`` is the zscale/tonemap chain, used when OpenCL isn't
      usable. It scales *first* when a preset allows, because tone mapping
      1080p costs a good deal less than tone mapping 4K.

    Either way `npl=100` is the nominal peak luminance being mapped *to* -
    the SDR reference, which is what a browser on an ordinary monitor is -
    rather than whatever the source was graded at.
    """
    if not hdr:
        chain = [_scale_filter(height)] if height else []
        chain.append("format=yuv420p")
        return [], ",".join(chain), "yuv420p"

    if tonemap == TONEMAP_OPENCL:
        chain = [
            # p010 is the 10-bit format the OpenCL filter takes; the upload
            # and download move the frame to the GPU and back.
            "format=p010",
            "hwupload",
            "tonemap_opencl=tonemap=hable:desat=0:format=nv12"
            ":primaries=bt709:transfer=bt709:matrix=bt709",
            "hwdownload",
            "format=nv12",
        ]
        # Scaled *after* the tone map here, which is the cheap order: the
        # frame is 8-bit by then, and the GPU did the expensive part at full
        # resolution anyway.
        if height:
            chain.append(_scale_filter(height))
        # Ends on nv12 rather than converting again. nv12 is already 8-bit
        # 4:2:0 - the same data as yuv420p with its chroma interleaved - and
        # it is NVENC's native input, so appending `format=yuv420p` bought
        # nothing and cost a full-resolution software conversion of every
        # frame: it took a 4K segment from 2.6 seconds to 6.3.
        return (
            ["-init_hw_device", "opencl=ocl", "-filter_hw_device", "ocl"],
            ",".join(chain),
            "nv12",
        )

    chain = []
    # Scaled first in the software path, because every pixel dropped here is
    # a pixel the tone map doesn't have to touch.
    if height:
        chain.append(_scale_filter(height))
    chain += [
        # Linear light at SDR reference brightness, in float so the tone map
        # has the headroom to work in.
        "zscale=t=linear:npl=100",
        "format=gbrpf32le",
        # Primaries before the curve, or the hue shifts.
        "zscale=p=bt709",
        "tonemap=tonemap=hable:desat=0",
        "zscale=t=bt709:m=bt709:r=tv",
        "format=yuv420p",
    ]
    return [], ",".join(chain), "yuv420p"


def segment_plan(duration_s: float | None, segment_seconds: int) -> list[float]:
    """
    The length of each segment, in order.

    Uniform except for the last, which is whatever is left. Uniform segments
    are what make the segment endpoint stateless: segment *n* starts at
    ``n * segment_seconds``, so a seek is a request rather than a restarted
    encode.
    """
    if not duration_s or duration_s <= 0:
        return []
    count = int(duration_s // segment_seconds)
    lengths = [float(segment_seconds)] * count
    remainder = duration_s - count * segment_seconds
    # A sliver of a segment at the end is folded into the one before it: a
    # 0.2-second segment is a file some players refuse outright.
    if remainder > 0.5:
        lengths.append(remainder)
    elif lengths:
        lengths[-1] += remainder
    else:
        lengths = [duration_s]
    return lengths


def build_playlist(lengths: list[float], segment_url: str) -> str:
    """
    A VOD HLS playlist for a set of segments.

    Written out rather than left to ffmpeg's HLS muxer, because the segments
    don't exist yet: they are produced when they're asked for. The playlist is
    a promise, and ENDLIST is what tells the player it may seek anywhere in it
    rather than treating it as a live stream.

    Args:
        segment_url: A format string with one `{index}` placeholder.
    """
    target = max(1, int(max(lengths, default=1) + 0.999))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-TARGETDURATION:{target}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for index, length in enumerate(lengths):
        lines.append(f"#EXTINF:{length:.3f},")
        lines.append(segment_url.format(index=index))
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


class _EncoderProbe:
    """
    Remembers whether the configured hardware encoder actually works.

    Checked once per process by encoding a couple of frames of test pattern.
    `ffmpeg -encoders` listing h264_nvenc is not the same thing as NVENC being
    usable: the driver can be absent, the GPU busy with its session limit, or
    the container missing the device. The only reliable test is to encode
    something, so that is the test.
    """

    def __init__(self) -> None:
        self._encoder: str | None = None
        self._checked = False
        self._lock = asyncio.Lock()

    async def encoder(self) -> str:
        async with self._lock:
            if not self._checked:
                self._encoder = await asyncio.to_thread(self._pick)
                self._checked = True
            return self._encoder or SOFTWARE_ENCODER

    def _pick(self) -> str:
        settings = get_settings()
        family = (settings.TRANSCODE_HARDWARE or "none").strip().casefold()
        candidate = HARDWARE_ENCODERS.get(family)
        if candidate is None:
            return SOFTWARE_ENCODER

        command = [
            settings.FFMPEG_PATH,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x240:d=0.1",
            "-c:v",
            candidate,
            "-f",
            "null",
            "-",
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=30, check=False
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            logger.warning(f"Hardware encoder probe couldn't run ({e}); using software")
            return SOFTWARE_ENCODER

        if completed.returncode == 0:
            logger.info(f"Transcoding with {candidate}")
            return candidate

        logger.warning(
            f"{candidate} isn't usable, falling back to {SOFTWARE_ENCODER}: "
            f"{(completed.stderr or '').strip()[:200]}"
        )
        return SOFTWARE_ENCODER

    def reset(self) -> None:
        """Forget the probe result. For tests."""
        self._encoder = None
        self._checked = False


encoder_probe = _EncoderProbe()


# How HDR gets tone-mapped: on the GPU, or on the CPU.
TONEMAP_OPENCL = "opencl"
TONEMAP_SOFTWARE = "software"


class _ToneMapProbe:
    """
    Remembers whether OpenCL tone mapping actually works.

    Worth probing for the same reason the encoder is: `-filters` listing
    `tonemap_opencl` says nothing about whether an OpenCL device can be
    opened. And it matters more here than almost anywhere else - on a 4K HDR
    remux the software chain only just keeps pace with real time, while the
    GPU does it at about twice that.

    Tested by actually tone-mapping a couple of frames, because that is the
    only test that answers the question.
    """

    def __init__(self) -> None:
        self._mode: str | None = None
        self._lock = asyncio.Lock()

    async def mode(self) -> str:
        async with self._lock:
            if self._mode is None:
                self._mode = await asyncio.to_thread(self._pick)
            return self._mode

    def _pick(self) -> str:
        settings = get_settings()
        if (settings.TRANSCODE_HARDWARE or "none").strip().casefold() == "none":
            # Hardware explicitly off: honour that for the filter too, not
            # just the encoder.
            return TONEMAP_SOFTWARE

        command = [
            settings.FFMPEG_PATH,
            "-hide_banner",
            "-loglevel",
            "error",
            "-init_hw_device",
            "opencl=ocl",
            "-filter_hw_device",
            "ocl",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x240:d=0.1",
            # `setparams` tags the synthetic frames as PQ / BT.2020 before
            # they reach the filter. Without it `tonemap_opencl` refuses the
            # input outright - "unsupported transfer function
            # characteristic" - because a plain test pattern is SDR, and the
            # probe would conclude OpenCL was unusable on every machine.
            "-vf",
            "format=p010,"
            "setparams=color_trc=smpte2084:color_primaries=bt2020:colorspace=bt2020nc,"
            "hwupload,"
            "tonemap_opencl=tonemap=hable:format=nv12"
            ":primaries=bt709:transfer=bt709:matrix=bt709,"
            "hwdownload,format=nv12",
            "-f",
            "null",
            "-",
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=30, check=False
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            logger.warning(f"OpenCL tone-map probe couldn't run ({e}); using software")
            return TONEMAP_SOFTWARE

        if completed.returncode == 0:
            logger.info("Tone mapping HDR on the GPU (tonemap_opencl)")
            return TONEMAP_OPENCL

        logger.warning(
            "OpenCL tone mapping isn't usable, falling back to the software "
            f"chain: {(completed.stderr or '').strip()[:200]}"
        )
        return TONEMAP_SOFTWARE

    def reset(self) -> None:
        """Forget the probe result. For tests."""
        self._mode = None


tonemap_probe = _ToneMapProbe()


class HlsService:
    """
    Produces HLS segments on demand and caches them.

    One short ffmpeg run per segment, keyed by (file, quality, index). Two
    requests for the same segment - which happens, because players prefetch -
    wait on one run rather than starting two.
    """

    def __init__(self) -> None:
        settings = get_settings()
        self.cache_dir = Path(settings.HLS_CACHE_DIR)
        self.segment_seconds = settings.HLS_SEGMENT_SECONDS
        self._locks: dict[str, asyncio.Lock] = {}

    def segment_dir(self, file_id: int, quality: str) -> Path:
        return self.cache_dir / str(file_id) / quality

    def segment_path(self, file_id: int, quality: str, index: int) -> Path:
        return self.segment_dir(file_id, quality) / f"{index:06d}{SEGMENT_SUFFIX}"

    def lengths(self, row: MediaFile) -> list[float]:
        """This file's segment lengths."""
        return segment_plan(row.duration_s, self.segment_seconds)

    async def segment(
        self, row: MediaFile, quality: str, index: int, audio_index: int | None
    ) -> Path:
        """
        The file for one segment, transcoding it if it isn't cached.

        Raises:
            StreamError: The index is out of range, or ffmpeg failed.
        """
        lengths = self.lengths(row)
        if index < 0 or index >= len(lengths):
            raise StreamError(f"Segment {index} is outside this file")

        # The audio track is part of the cache key: switching language
        # mid-film must not be answered out of the previous track's segments.
        suffix = "" if audio_index is None else f"-a{audio_index}"
        path = self.segment_path(row.id, f"{quality}{suffix}", index)
        if path.exists() and path.stat().st_size > 0:
            return path

        key = str(path)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Another request may have produced it while this one waited.
            if path.exists() and path.stat().st_size > 0:
                return path
            start = sum(lengths[:index])
            await self._transcode(row, path, quality, start, lengths[index], audio_index)
        self._locks.pop(key, None)
        return path

    async def _transcode(
        self,
        row: MediaFile,
        output: Path,
        quality: str,
        start: float,
        length: float,
        audio_index: int | None,
    ) -> None:
        """Run ffmpeg for one segment, into a temporary file then into place."""
        encoder = await encoder_probe.encoder()
        # Only an HDR source needs the tone-map probe, and probing opens an
        # OpenCL device - so an all-SDR library never pays for it.
        needs_tonemap = MediaFileService.as_probe_result(row).is_hdr
        tonemap = await tonemap_probe.mode() if needs_tonemap else TONEMAP_SOFTWARE
        command = self._command(
            row, output, quality, start, length, audio_index, encoder, tonemap
        )

        output.parent.mkdir(parents=True, exist_ok=True)
        # Written aside and renamed, so a killed ffmpeg can't leave a
        # half-written segment in the cache for the next request to serve.
        partial = output.with_suffix(f"{SEGMENT_SUFFIX}.part")

        def _run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=SEGMENT_TIMEOUT_SECONDS,
                check=False,
            )

        try:
            completed = await asyncio.to_thread(_run)
        except FileNotFoundError as e:
            raise StreamError(f"ffmpeg isn't installed or isn't on PATH: {e}") from e
        except subprocess.TimeoutExpired as e:
            partial.unlink(missing_ok=True)
            raise StreamError("ffmpeg timed out producing a segment") from e

        # An empty output counts as a failure even when ffmpeg claims success.
        # It can and does exit 0 having written nothing - a bad seek, a
        # duration limit it considers already met - and serving a 200 with no
        # bytes leaves the player stalled on a segment it will never get.
        if (
            completed.returncode != 0
            or not partial.exists()
            or partial.stat().st_size == 0
        ):
            detail = (completed.stderr or "").strip()[:400] or "it produced no output"
            partial.unlink(missing_ok=True)
            raise StreamError(f"ffmpeg failed: {detail}")

        partial.replace(output)

    def _command(
        self,
        row: MediaFile,
        output: Path,
        quality: str,
        start: float,
        length: float,
        audio_index: int | None,
        encoder: str,
        tonemap: str = TONEMAP_SOFTWARE,
    ) -> list[str]:
        """
        The ffmpeg invocation for one segment.

        `-ss` before `-i` is the fast seek: ffmpeg jumps to the keyframe
        before the mark rather than decoding up to it, which is the difference
        between a segment taking a moment and taking as long as the film is.
        `-output_ts_offset` then puts the segment's timestamps where the
        playlist says they are, which is what lets the player stitch
        independently-produced segments into one timeline.
        """
        settings = get_settings()
        height, video_kbps, audio_kbps = QUALITY_PRESETS.get(
            quality, QUALITY_PRESETS["original"]
        )
        result = MediaFileService.as_probe_result(row)

        # The filter chain, and whatever has to be set up before the input is
        # opened for it to work (an OpenCL device, when tone mapping on GPU).
        transcoding = quality != "original" or result.needs_transcode
        hw_init, video_filter, pixel_format = (
            _filter_chain(height, result.is_hdr, tonemap)
            if transcoding
            else ([], "", "yuv420p")
        )

        command = [
            settings.FFMPEG_PATH,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            *hw_init,
            "-ss",
            f"{start:.6f}",
            "-i",
            row.path,
            "-t",
            f"{length:.6f}",
            "-map",
            "0:v:0",
            "-map",
            f"0:{audio_index}" if audio_index is not None else "0:a:0?",
            # No subtitles in the segment: they are served separately as
            # WebVTT so they can be switched without re-encoding anything.
            "-sn",
            # `-output_ts_offset` alone, deliberately *not* paired with
            # `-copyts`. With `-copyts` the input's own timestamps are kept,
            # which makes `-t` measure against them rather than against the
            # segment - so for every segment but the first, the limit is
            # already exceeded the moment decoding starts and ffmpeg writes an
            # empty file. The offset is what puts the segment where the
            # playlist says it is; the timestamps underneath it start at zero,
            # which is what keeps `-t` meaning "six seconds of video".
            "-output_ts_offset",
            f"{start:.6f}",
            "-avoid_negative_ts",
            "disabled",
        ]

        if quality == "original" and not result.needs_transcode:
            # Only the container was wrong, so the picture is copied through
            # untouched - a remux rather than a transcode, as the plan has it.
            command += ["-c:v", "copy"]
        else:
            command += self._video_encode_args(
                encoder, video_kbps, start, video_filter, pixel_format
            )

        # Audio is always re-encoded to AAC stereo. The codecs that turn up in
        # the files that need HLS at all - E-AC3, TrueHD, DTS - are ones no
        # browser decodes, and a 5.1 stream downmixed by the browser is not
        # something browsers reliably do either.
        command += [
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-b:a",
            f"{audio_kbps or 192}k",
            "-f",
            "mpegts",
            "-y",
            str(output.with_suffix(f"{SEGMENT_SUFFIX}.part")),
        ]
        return command

    @staticmethod
    def _video_encode_args(
        encoder: str,
        video_kbps: int,
        start: float,
        video_filter: str,
        pixel_format: str,
    ) -> list[str]:
        """Encoder-specific flags, plus the filter chain and the keyframe."""
        args = ["-c:v", encoder]

        if encoder == SOFTWARE_ENCODER:
            args += ["-preset", "veryfast", "-crf", "20"]
        elif encoder == "h264_nvenc":
            args += ["-preset", "p4", "-rc", "vbr", "-cq", "23"]
        elif encoder == "h264_vaapi":
            args += ["-qp", "23"]
        elif encoder == "h264_qsv":
            args += ["-global_quality", "23"]

        if video_kbps:
            args += ["-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k"]

        args += ["-vf", video_filter]

        # Every segment has to open on a keyframe, or a player seeking to it
        # shows nothing until the next one happens to contain one.
        args += [
            "-force_key_frames",
            f"expr:gte(t,{start:.6f})",
            "-g",
            "72",
        ]
        # Whatever the filter chain actually ends on, which is always an
        # 8-bit 4:2:0 format - all a browser's H.264 decoder accepts. Stated
        # explicitly so the encoder doesn't pick something else, and matched
        # to the chain so it never triggers a second conversion.
        args += ["-pix_fmt", pixel_format]
        return args

    def sweep(self) -> int:
        """
        Delete cached segments nothing has asked for recently.

        Called by the cleanup job. The cache is pure derived data, so there is
        nothing to preserve: the worst a wrong sweep costs is one segment's
        worth of ffmpeg.
        """
        if not self.cache_dir.exists():
            return 0

        cutoff = time.time() - get_settings().HLS_IDLE_TIMEOUT_SECONDS
        removed = 0
        for file_dir in self.cache_dir.iterdir():
            if not file_dir.is_dir():
                continue
            newest = 0.0
            for segment in file_dir.rglob(f"*{SEGMENT_SUFFIX}"):
                newest = max(newest, segment.stat().st_mtime)
            if newest and newest < cutoff:
                shutil.rmtree(file_dir, ignore_errors=True)
                removed += 1
        return removed


# ---------------------------------------------------------------------------
# Byte ranges
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ByteRange:
    """One resolved byte range: inclusive start and end, as HTTP means them."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def parse_range(header: str | None, size: int) -> ByteRange | None:
    """
    Resolve a Range header against a known file size.

    Returns None when there is no range to honour, which is the ordinary
    200-with-the-whole-file case.

    Only single `bytes=` ranges are handled. Multipart ranges are legal HTTP
    and no video element has ever sent one, so answering the whole file is a
    correct response rather than a shortcut - the browser gets what it needs
    either way.

    Raises:
        ValueError: The range is syntactically fine but unsatisfiable, which
            is a 416 rather than a 200.
    """
    if not header or size <= 0:
        return None

    header = header.strip()
    if not header.casefold().startswith("bytes=") or "," in header:
        return None

    spec = header[len("bytes=") :].strip()
    start_text, _, end_text = spec.partition("-")

    try:
        if not start_text:
            # A suffix range: "bytes=-500" is the last 500 bytes.
            if not end_text:
                return None
            suffix = int(end_text)
            if suffix <= 0:
                raise ValueError("Empty suffix range")
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
    except ValueError as e:
        raise ValueError(f"Unreadable Range header: {header}") from e

    if start >= size or start < 0 or end < start:
        raise ValueError(f"Range {header} can't be satisfied for {size} bytes")

    return ByteRange(start=start, end=min(end, size - 1))


async def iter_file_range(path: str, byte_range: ByteRange, chunk_size: int = 1 << 18):
    """
    Yield one byte range of a file, a chunk at a time.

    Reads go through a thread: a blocking read off a spinning disk under a
    streaming load is exactly the thing that makes every other request on the
    server wait.
    """
    remaining = byte_range.length

    def _open():
        handle = open(path, "rb")
        handle.seek(byte_range.start)
        return handle

    handle = await asyncio.to_thread(_open)
    try:
        while remaining > 0:
            chunk = await asyncio.to_thread(handle.read, min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        await asyncio.to_thread(handle.close)


# ---------------------------------------------------------------------------
# The service the routes use
# ---------------------------------------------------------------------------


class StreamService:
    """Everything a play needs, from a title id to a signed URL."""

    def __init__(
        self,
        titles: TitleService | None = None,
        files: MediaFileService | None = None,
        hls: HlsService | None = None,
    ) -> None:
        self._titles = titles
        self._files = files
        self._hls = hls

    @property
    def titles(self) -> TitleService:
        if self._titles is None:
            self._titles = TitleService()
        return self._titles

    @property
    def files(self) -> MediaFileService:
        if self._files is None:
            self._files = MediaFileService()
        return self._files

    @property
    def hls(self) -> HlsService:
        if self._hls is None:
            self._hls = HlsService()
        return self._hls

    async def resolve_title(
        self, db: AsyncSession, tmdb_id: int, kind: TitleKind
    ) -> Title:
        """
        The `titles` row a play is against.

        Raises:
            TitleNotFoundError: Grotto has no such title.
        """
        return await self.titles.resolve_title(db, tmdb_id, kind)

    async def media_file(
        self,
        db: AsyncSession,
        title: Title,
        season: int | None,
        episode: int | None,
    ) -> MediaFile:
        """
        The file to play for a title, and an episode when it is a series.

        Raises:
            StreamError: There is nothing playable, or the file can't be read.
        """
        if title.tmdb_namespace == NAMESPACE_TV:
            if season is None or episode is None:
                raise StreamError("A series needs a season and an episode to play")
            if season <= 0 or episode <= 0:
                raise StreamError("Season and episode numbers start at 1")
            return await self.files.for_episode(db, title, season, episode)

        return await self.files.for_movie(db, title)

    async def file_by_id(self, db: AsyncSession, file_id: int) -> MediaFile:
        """
        One `media_files` row, for the stream and subtitle routes.

        Raises:
            StreamError: No such row, or the file has gone from disk.
        """
        row = await db.get(MediaFile, file_id)
        if row is None:
            raise StreamError(f"No media file {file_id}")
        if not within_media_root(row.path) or not os.path.isfile(row.path):
            raise StreamError(f"Media file isn't readable: {row.path}")
        return row
