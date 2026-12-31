"""
stream.py

Grotto serves the files itself. No Jellyfin, no Plex: this module is the whole
media server.

Four jobs, in the order a play goes through them:

1. **Locate.** Sonarr and Radarr know where a file is. Translate the path they
   report into one this process can open (MEDIA_PATH_MAP) and refuse anything
   outside MEDIA_ROOT.
2. **Probe.** Read what's inside it on every play, through
   app/services/probe.py, and keep the answer in memory for the requests that
   follow. Nothing is stored: a restart just probes again.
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
    file = await service.play(("movie", 603), None, None)
    print(file.path, file.probe.video_codec)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from app.config import get_settings
from app.db.models import (
    NAMESPACE_MOVIE,
    NAMESPACE_TV,
    PLAY_DIRECT,
    PLAY_HLS,
)
from app.services.library import BACKEND_ERRORS, TitleKey, lock_for
from app.services.probe import ProbeError, ProbeResult, probe_file
from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# The quality presets the player's settings panel offers, in its order. The
# first keeps the file's own size - "Original" - and the rest go down. Each is (height, video kbps, audio kbps).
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
    "qsv": "h264_qsv",
}

SOFTWARE_ENCODER = "libx264"

# How long one segment transcode gets. A six-second segment that takes two
# minutes means something is badly wrong, and the client has given up anyway.
SEGMENT_TIMEOUT_SECONDS = 120

# How long the cache keeps anything that isn't a segment.
SUBTITLE_KEEP_SECONDS = 86400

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
    file_id: str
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


def sign_for(user_id: int, file_id: str, resource: str) -> tuple[str, int]:
    """
    Mint a signature for a resource, and say when it expires.

    Returns ``(signature, expires_at)``. The expiry goes in the URL too: it is
    part of the signed payload, so a client can't extend it.
    """
    expires_at = int(time.time()) + get_settings().STREAM_URL_TTL_SECONDS
    grant = StreamGrant(
        user_id=user_id, file_id=file_id, resource=resource, expires_at=expires_at
    )
    return sign(grant), expires_at


def verify(
    user_id: int, file_id: str, resource: str, expires_at: int, signature: str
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

    ``arr_file_id`` is Sonarr/Radarr's own id for the file. It changes when
    the file is replaced, which is what tells an upgrade from the original.
    """

    path: str
    arr_file_id: int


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

        return LocatedFile(path=path, arr_file_id=file_record.get("id") or 0)

    async def episode_file(
        self, tvdb_id: int, season: int, number: int
    ) -> LocatedFile:
        """
        Where Sonarr keeps one episode.

        Raises:
            StreamError: Sonarr doesn't have the series or the episode's file,
                or couldn't be reached.
        """
        return await asyncio.to_thread(self._episode_file, tvdb_id, season, number)

    def _episode_file(
        self, tvdb_id: int, season: int, number: int
    ) -> LocatedFile:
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
            return LocatedFile(path=path, arr_file_id=file_record.get("id") or 0)

        raise StreamError(f"Sonarr doesn't know about S{season}E{number}")


# ---------------------------------------------------------------------------
# An open file
# ---------------------------------------------------------------------------


# What a file id looks like in a URL. The length limits keep every number
# inside the database's integer range.
FILE_ID_PATTERN = (
    r"^(movie-[1-9][0-9]{0,8}|tv(-[1-9][0-9]{0,8}){3})-[0-9]{1,9}$"
)


@dataclass(frozen=True)
class FileId:
    """
    Names one file: the film or episode it is, and Sonarr/Radarr's id for it.

    As text, "movie-603-7" or "tv-81189-1-2-55". It says everything needed to
    find the file again, so a URL minted before a restart still works after it.
    """

    namespace: str
    external_id: int
    season: int
    episode: int
    arr_file_id: int

    def __str__(self) -> str:
        parts = [self.namespace, self.external_id]
        if self.namespace == NAMESPACE_TV:
            parts += [self.season, self.episode]
        return "-".join(map(str, [*parts, self.arr_file_id]))

    @classmethod
    def parse(cls, text: str) -> FileId:
        """
        Raises:
            StreamError: This isn't a file id.
        """
        if not re.fullmatch(FILE_ID_PATTERN, text):
            raise StreamError(f"No media file {text}")
        namespace, *numbers = text.split("-")
        external_id, *episode, arr_file_id = map(int, numbers)
        season, number = episode or (0, 0)
        return cls(namespace, external_id, season, number, arr_file_id)


@dataclass
class MediaFile:
    """
    One file being played.

    Attributes:
        id: What a signed stream URL names.
        path: Absolute path, as this process sees it.
        probe: What ffprobe found inside it.
    """

    id: FileId
    path: str
    probe: ProbeResult


# The files somebody has played since this process started, by id. Shared
# across requests, and cleared between tests.
open_files: dict[str, MediaFile] = {}

# How many ffmpeg runs there are at once, across every viewer. Each takes a
# thread, and a machine can't encode many at a useful speed anyway.
converting = asyncio.Semaphore(8)
# How many files are looked up and probed at once.
_opening = asyncio.Semaphore(8)


# ---------------------------------------------------------------------------
# Transport choice
# ---------------------------------------------------------------------------


def choose_mode(file: MediaFile, quality: str, audio_track: int | None = None) -> str:
    """
    Direct play or HLS, for a file and a requested quality.

    Asking for anything but "original" is asking for a re-encode, so it is
    always HLS however browser-ready the file is - that is what the quality
    menu means. So is asking for another audio track, because a browser only
    plays a file's default one. "original" is direct play when the browser can take the
    file, and HLS otherwise.
    """
    default = (file.probe.default_audio or {}).get("index")
    if quality != "original" or audio_track not in (None, default):
        return PLAY_HLS
    return PLAY_DIRECT if file.probe.can_direct_play else PLAY_HLS


def available_qualities(file: MediaFile) -> list[dict[str, Any]]:
    """
    The quality options the settings panel shows for this file, in its order.

    "Original" is labelled with what actually happens to it - direct play or a
    convert - because the panel's note is the only place the user finds out
    whether the server is working hard for them. Presets above the file's own
    resolution are dropped: there is nothing to gain.
    """
    result = file.probe
    note = "Direct play" if result.can_direct_play else "Converted"
    # A widescreen 1080p film is 1920x800 or so, and 1916x796 with its edges
    # trimmed, so the width counts too and 10% short is still that size.
    size = max(result.height or 0, (result.width or 0) * 9 / 16) * 1.1

    options: list[dict[str, Any]] = [
        {"id": "original", "label": "Original", "note": note}
    ]
    for key in QUALITY_ORDER[1:]:
        height, _, _ = QUALITY_PRESETS[key]
        if size and height > size:
            continue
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

    def segment_dir(self, file_id: str, quality: str) -> Path:
        return self.cache_dir / str(file_id) / quality

    def segment_path(self, file_id: str, quality: str, index: int) -> Path:
        return self.segment_dir(file_id, quality) / f"{index:06d}{SEGMENT_SUFFIX}"

    def lengths(self, file: MediaFile) -> list[float]:
        """This file's segment lengths."""
        return segment_plan(file.probe.duration_s, self.segment_seconds)

    async def segment(
        self, file: MediaFile, quality: str, index: int, audio_index: int | None
    ) -> Path:
        """
        The file for one segment, transcoding it if it isn't cached.

        Raises:
            StreamError: The index is out of range, or ffmpeg failed.
        """
        lengths = self.lengths(file)
        if index < 0 or index >= len(lengths):
            raise StreamError(f"Segment {index} is outside this file")

        # The audio track is part of the cache key: switching language
        # mid-film must not be answered out of the previous track's segments.
        suffix = "" if audio_index is None else f"-a{audio_index}"
        path = self.segment_path(str(file.id), f"{quality}{suffix}", index)
        try:
            if path.stat().st_size > 0:
                os.utime(path)  # The sweep takes the ones not asked for lately.
                return path
        except FileNotFoundError:
            pass  # Never made, or swept just now.

        async with lock_for(str(path)):
            # Another request may have produced it while this one waited.
            if path.exists() and path.stat().st_size > 0:
                return path
            start = sum(lengths[:index])
            await self._transcode(file, path, quality, start, lengths[index], audio_index)
        return path

    async def _transcode(
        self,
        file: MediaFile,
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
        needs_tonemap = file.probe.is_hdr
        tonemap = await tonemap_probe.mode() if needs_tonemap else TONEMAP_SOFTWARE
        output.parent.mkdir(parents=True, exist_ok=True)
        # Written aside and renamed, so a killed ffmpeg can't leave a
        # half-written segment in the cache for the next request to serve.
        partial = output.with_suffix(f"{SEGMENT_SUFFIX}.part")

        async def _convert(encoder: str, tonemap: str) -> None:
            command = self._command(
                file, output, quality, start, length, audio_index, encoder, tonemap
            )

            def _run() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=SEGMENT_TIMEOUT_SECONDS,
                    check=False,
                )

            try:
                async with converting:
                    completed = await asyncio.to_thread(_run)
            except FileNotFoundError as e:
                raise StreamError(
                    f"ffmpeg isn't installed or isn't on PATH: {e}"
                ) from e
            except subprocess.TimeoutExpired as e:
                partial.unlink(missing_ok=True)
                raise StreamError("ffmpeg timed out producing a segment") from e

            # An empty output counts as a failure even when ffmpeg claims
            # success. It can and does exit 0 having written nothing - a bad
            # seek, a duration limit it considers already met - and serving a
            # 200 with no bytes leaves the player stalled on a segment it will
            # never get.
            if (
                completed.returncode != 0
                or not partial.exists()
                or partial.stat().st_size == 0
            ):
                detail = (completed.stderr or "").strip()[:400]
                partial.unlink(missing_ok=True)
                raise StreamError(f"ffmpeg failed: {detail or 'it produced no output'}")

        try:
            await _convert(encoder, tonemap)
        except StreamError as e:
            software = (SOFTWARE_ENCODER, TONEMAP_SOFTWARE)
            # A missing ffmpeg would be missing the second time too.
            if (encoder, tonemap) == software or isinstance(
                e.__cause__, FileNotFoundError
            ):
                raise
            # The probes only asked once, and a card can be lost since.
            logger.warning(f"Hardware conversion failed, retrying in software: {e}")
            await _convert(*software)

        partial.replace(output)

    def _command(
        self,
        file: MediaFile,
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
        result = file.probe
        if audio_index is None:
            audio_index = (result.default_audio or {}).get("index")

        # The filter chain, and whatever has to be set up before the input is
        # opened for it to work (an OpenCL device, when tone mapping on GPU).
        hw_init, video_filter, pixel_format = _filter_chain(
            height, result.is_hdr, tonemap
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
            file.path,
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

        # Never copied, even when the browser could decode it: a copy can only
        # start on one of the file's own keyframes, often seconds before the
        # segment does, and the player then shows the wrong part of the film.
        command += self._video_encode_args(
            encoder, video_kbps, video_filter, pixel_format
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
        video_filter: str,
        pixel_format: str,
    ) -> list[str]:
        """Encoder-specific flags, plus the filter chain."""
        args = ["-c:v", encoder]

        if encoder == SOFTWARE_ENCODER:
            args += ["-preset", "veryfast", "-crf", "20"]
        elif encoder == "h264_nvenc":
            args += ["-preset", "p4", "-rc", "vbr", "-cq", "23"]
        elif encoder == "h264_qsv":
            args += ["-global_quality", "23"]

        if video_kbps:
            args += ["-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k"]

        args += ["-vf", video_filter]

        # Every segment opens on a keyframe, because each is its own encode.
        args += ["-g", "72"]
        # Whatever the filter chain actually ends on, which is always an
        # 8-bit 4:2:0 format - all a browser's H.264 decoder accepts. Stated
        # explicitly so the encoder doesn't pick something else, and matched
        # to the chain so it never triggers a second conversion.
        args += ["-pix_fmt", pixel_format]
        return args

    def sweep(self) -> int:
        """
        Delete what nothing has asked for recently.

        Called by the cleanup job. Each segment goes by its own age, or a film
        would keep all of its own until it ends, which can be as much as the
        film itself. The cache is pure derived data, so there is nothing to
        preserve: the worst a wrong sweep costs is one segment's worth of
        ffmpeg.
        """
        now = time.time()
        idle = get_settings().HLS_IDLE_TIMEOUT_SECONDS
        removed = 0
        for path in self.cache_dir.rglob("*"):
            # Subtitles are small, and slow to read out of a large file again.
            keep = idle if path.suffix == SEGMENT_SUFFIX else SUBTITLE_KEEP_SECONDS
            try:
                if path.is_file() and path.stat().st_mtime < now - keep:
                    path.unlink()
                    removed += 1
            except FileNotFoundError:
                continue  # Half-written ones are renamed when they are done.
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
    """Finds the file behind a title, opens it, and finds it again by id."""

    def __init__(self, locator: MediaLocator | None = None) -> None:
        self.locator = locator or MediaLocator()

    async def play(
        self, key: TitleKey, season: int | None, episode: int | None
    ) -> MediaFile:
        """
        The file to play for a title, and an episode when it is a series.

        Probed every time, so subtitles Bazarr has added since the last play
        are in the menu.

        Raises:
            StreamError: There is nothing playable, or the file can't be read.
        """
        if key[0] == NAMESPACE_MOVIE:
            season = episode = 0
        elif season is None or episode is None:
            raise StreamError("A series needs a season and an episode to play")
        elif season <= 0 or episode <= 0:
            raise StreamError("Season and episode numbers start at 1")

        return await self._open(*key, season, episode)

    async def file(self, file_id: str) -> MediaFile:
        """
        A file by the id a play gave it, for the stream and subtitle routes.

        Raises:
            StreamError: There is no such file, or it has been replaced.
        """
        wanted = FileId.parse(file_id)
        if (found := _still_open(file_id)) is not None:
            return found

        # After a restart the player asks for several things at once, and one
        # probe should answer them all.
        async with lock_for(file_id):
            if (found := _still_open(file_id)) is not None:
                return found
            found = await self._open(
                wanted.namespace, wanted.external_id, wanted.season, wanted.episode
            )
        if found.id != wanted:
            raise StreamError("This file has been replaced. Press Play again.")
        return found

    async def _open(
        self, namespace: str, external_id: int, season: int, episode: int
    ) -> MediaFile:
        """Locate a file, probe it, and remember it."""
        async with _opening:
            if namespace == NAMESPACE_TV:
                located = await self.locator.episode_file(external_id, season, episode)
            else:
                located = await self.locator.movie_file(external_id)

            path = resolve_media_path(located.path)
            try:
                probe = await probe_file(path)
            except ProbeError as e:
                logger.warning(f"Probe failed for {path}: {e}")
                raise StreamError(str(e)) from e

        file_id = FileId(namespace, external_id, season, episode, located.arr_file_id)
        opened = MediaFile(id=file_id, path=path, probe=probe)
        open_files[str(file_id)] = opened
        return opened


def _still_open(file_id: str) -> MediaFile | None:
    """A file already played, unless it has since moved."""
    found = open_files.get(file_id)
    return found if found is not None and os.path.isfile(found.path) else None
