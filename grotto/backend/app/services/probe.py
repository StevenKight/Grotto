"""
probe.py

Reads what is actually inside a media file, with ffprobe.

Sonarr and Radarr know where a file is and roughly what quality it is. They
don't know whether a browser can play it, what the third audio track is, or
where the intro ends - and those are the three things the player has to know
before it can draw anything. So a file is probed when it is
played, and app/services/stream.py keeps the answer in memory.

Nothing here touches the database or the network. It takes a path and returns
a ProbeResult.

ffprobe is a subprocess, so every call goes through a thread: a 4K remux takes
a few hundred milliseconds to open and that is not time to spend holding the
event loop.

Example:
    from app.services.probe import probe_file

    result = await probe_file("/media/movies/Heat (1995)/heat.mkv")
    print(result.video_codec, result.duration_s, len(result.audio_tracks))
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.db.models import SUBTITLE_EMBEDDED, SUBTITLE_EXTERNAL
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long ffprobe gets before it is given up on. A healthy probe is well
# under a second; a minute means the file is on a stalled mount, and waiting
# longer only holds a worker thread.
PROBE_TIMEOUT_SECONDS = 60

# Codecs a browser can be relied on to decode in an MP4 container. Everything
# else is transcoded. This is deliberately conservative: guessing wrong costs a
# black screen, while an unnecessary transcode costs some CPU.
DIRECT_VIDEO_CODECS = frozenset({"h264", "avc1"})
# The 8-bit formats every browser decodes. H.264 also comes in 10-bit, which
# many anime releases use and most browsers show as a black screen.
DIRECT_PIXEL_FORMATS = frozenset({"yuv420p", "yuvj420p"})
DIRECT_AUDIO_CODECS = frozenset({"aac", "mp3", "opus", "flac"})

# Containers a browser will accept as-is. Matroska is not one of them, however
# browser-friendly its contents.
DIRECT_CONTAINERS = frozenset({"mp4", "m4v", "mov"})

# ffprobe reports Matroska as "matroska,webm" - the two share a demuxer, so
# the format name alone can't tell an MKV from a WebM. An MKV is the common
# case by a very long way, so the whole family is treated as needing ffmpeg.
# Calling an MKV direct-playable because "webm" appeared in its format name
# is a black screen in every browser, which is the worse way to be wrong.
AMBIGUOUS_CONTAINERS = frozenset({"matroska"})

# Subtitle codecs that are text, and so can become WebVTT. The image-based
# ones (PGS on Blu-ray, VobSub on DVD) would need OCR, so they are listed but
# not offered.
TEXT_SUBTITLE_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"})

# What Bazarr and the scene name a sidecar subtitle file. Checked against the
# dotted tail of the filename, so `movie.en.sdh.srt` is English SDH.
EXTERNAL_SUBTITLE_SUFFIXES = (".srt", ".vtt", ".ass", ".ssa")

# Markers in a sidecar filename. `forced` subtitles only cover foreign
# dialogue; SDH and HI include sound effects, which is worth saying on the
# menu because choosing one by accident is a surprise.
SDH_MARKERS = frozenset({"sdh", "hi", "cc"})
FORCED_MARKERS = frozenset({"forced"})

# Chapter titles that name an intro or the credits. Most files have generic
# "Chapter 01" names and get no markers at all, which is the honest answer -
# Skip intro simply doesn't appear. Audio-fingerprint detection is a later
# phase; see docs/backend-plan.md.
INTRO_CHAPTER_WORDS = ("intro", "opening", "op credits", "openingcredits", "titles", "theme")
CREDITS_CHAPTER_WORDS = ("credit", "ending", "outro", "ed credits", "closing")

# An intro chapter longer than this is something else that happens to be
# called "Opening". Skipping four minutes of a film by accident is worse than
# not offering to skip anything.
MAX_INTRO_SECONDS = 210.0

# Three-letter ffprobe language tags that differ from the two-letter codes a
# browser wants on a <track srclang>, plus the English name for the menu.
# ffprobe reports ISO 639-2/B ("ger", "fre"), which is not what anyone expects
# to read, and not what `srclang` takes.
LANGUAGES: dict[str, tuple[str, str]] = {
    "eng": ("en", "English"),
    "spa": ("es", "Spanish"),
    "fre": ("fr", "French"),
    "fra": ("fr", "French"),
    "ger": ("de", "German"),
    "deu": ("de", "German"),
    "ita": ("it", "Italian"),
    "jpn": ("ja", "Japanese"),
    "kor": ("ko", "Korean"),
    "chi": ("zh", "Chinese"),
    "zho": ("zh", "Chinese"),
    "por": ("pt", "Portuguese"),
    "rus": ("ru", "Russian"),
    "dut": ("nl", "Dutch"),
    "nld": ("nl", "Dutch"),
    "swe": ("sv", "Swedish"),
    "nor": ("no", "Norwegian"),
    "dan": ("da", "Danish"),
    "fin": ("fi", "Finnish"),
    "pol": ("pl", "Polish"),
    "cze": ("cs", "Czech"),
    "ces": ("cs", "Czech"),
    "slo": ("sk", "Slovak"),
    "hun": ("hu", "Hungarian"),
    "rum": ("ro", "Romanian"),
    "ron": ("ro", "Romanian"),
    "gre": ("el", "Greek"),
    "ell": ("el", "Greek"),
    "tur": ("tr", "Turkish"),
    "ara": ("ar", "Arabic"),
    "heb": ("he", "Hebrew"),
    "hin": ("hi", "Hindi"),
    "tha": ("th", "Thai"),
    "vie": ("vi", "Vietnamese"),
    "ind": ("id", "Indonesian"),
    "ukr": ("uk", "Ukrainian"),
    "bul": ("bg", "Bulgarian"),
    "hrv": ("hr", "Croatian"),
    "srp": ("sr", "Serbian"),
    "slv": ("sl", "Slovenian"),
    "est": ("et", "Estonian"),
    "lav": ("lv", "Latvian"),
    "lit": ("lt", "Lithuanian"),
    "ice": ("is", "Icelandic"),
    "isl": ("is", "Icelandic"),
    "may": ("ms", "Malay"),
    "msa": ("ms", "Malay"),
    "fil": ("fil", "Filipino"),
    "tgl": ("tl", "Tagalog"),
}

# How many channels reads as what on the audio menu. Anything else is shown as
# the raw count, which is still more use than nothing.
CHANNEL_LABELS = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}


class ProbeError(Exception):
    """Raised when ffprobe couldn't read a file."""


def language_code(tag: str | None) -> str | None:
    """
    A track's language as a browser-usable code, or None when unknown.

    ffprobe writes "und" for a track nobody tagged, which is an absence rather
    than a language.
    """
    if not tag:
        return None
    normalised = tag.strip().casefold()
    if not normalised or normalised in ("und", "unknown", "none"):
        return None
    if normalised in LANGUAGES:
        return LANGUAGES[normalised][0]
    # Already a two-letter code, or something we don't recognise. Passing it
    # through is better than dropping the track.
    return normalised[:3] if len(normalised) <= 3 else normalised


def language_name(tag: str | None) -> str:
    """A track's language as a person reads it."""
    if not tag:
        return "Unknown"
    normalised = tag.strip().casefold()
    if normalised in LANGUAGES:
        return LANGUAGES[normalised][1]
    # A two-letter code we know the long form of, via the same table.
    for code, name in LANGUAGES.values():
        if code == normalised:
            return name
    return tag.strip().upper() if len(normalised) <= 3 else tag.strip().title()


# Transfer characteristics that mean high dynamic range. A file carrying one
# of these has to be tone-mapped on the way to a browser, not merely converted
# to 8-bit: dropping the bit depth without remapping the curve is what makes
# an HDR film play back grey and flat.
HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67", "smpte428"})


@dataclass
class ProbeResult:
    """
    What one file turned out to contain.

    ``subtitle_tracks`` includes the sidecar files Bazarr wrote next to the
    media as well as the streams inside it, because the player's menu doesn't
    distinguish them and the only difference is how the text is fetched.
    """

    container: str | None = None
    video_codec: str | None = None
    pixel_format: str | None = None
    width: int | None = None
    height: int | None = None
    duration_s: float | None = None
    size: int | None = None
    color_transfer: str | None = None
    """
    The video's transfer characteristic, e.g. "smpte2084" for HDR10.

    Kept because it is the one thing that decides whether the transcode needs
    tone mapping, and re-probing a 27 GB remux to find out is not free.
    """
    audio_tracks: list[dict[str, Any]] = field(default_factory=list)
    subtitle_tracks: list[dict[str, Any]] = field(default_factory=list)
    intro_start_s: float | None = None
    intro_end_s: float | None = None
    credits_start_s: float | None = None

    @property
    def is_hdr(self) -> bool:
        """
        Whether the picture needs tone mapping rather than just converting.

        Read off the transfer curve rather than the bit depth: 10-bit SDR
        exists and needs nothing special, while the thing that actually breaks
        in a browser is an HDR curve being interpreted as if it were SDR.
        """
        return (self.color_transfer or "").casefold() in HDR_TRANSFERS

    @property
    def can_direct_play(self) -> bool:
        """
        Whether a browser can be handed this file as-is.

        All three have to hold: the container, the video codec, and the audio
        track that plays by default. A file that fails any of them goes
        through ffmpeg. That track has to be the first too, because Firefox
        plays the first one whichever is the default.
        """
        if not _container_is_direct(self.container):
            return False
        if self.needs_transcode:
            return False
        track = self.default_audio
        if track is None or track is not self.audio_tracks[0]:
            return False
        return (track.get("codec") or "").casefold() in DIRECT_AUDIO_CODECS

    @property
    def default_audio(self) -> dict[str, Any] | None:
        """The audio track that plays until another is chosen."""
        marked = [track for track in self.audio_tracks if track.get("default")]
        return next(iter(marked or self.audio_tracks), None)

    @property
    def needs_transcode(self) -> bool:
        """
        Whether the video itself is something a browser can't decode.
        """
        if (self.video_codec or "").casefold() not in DIRECT_VIDEO_CODECS:
            return True
        return bool(self.pixel_format) and self.pixel_format not in DIRECT_PIXEL_FORMATS


def _container_is_direct(container: str | None) -> bool:
    """
    Whether ffprobe's format name is one a browser accepts.

    ffprobe reports a comma-separated list of every format that matched -
    "mov,mp4,m4a,3gp,3g2,mj2" for an ordinary MP4 - so this is a membership
    test over the parts rather than a string comparison.

    An ambiguous part vetoes the whole thing, which is the point: an MKV
    reports "matroska,webm", and matching on the "webm" half would hand every
    Matroska file straight to a browser that can't open it.
    """
    if not container:
        return False
    parts = {part.strip() for part in container.split(",")}
    if parts & AMBIGUOUS_CONTAINERS:
        return False
    return bool(parts & DIRECT_CONTAINERS)


async def probe_file(path: str) -> ProbeResult:
    """
    Read one file's streams, duration, and chapters.

    Args:
        path: Absolute path, already translated to where this process can
            read it (see app/services/stream.py).

    Raises:
        ProbeError: The file is missing, unreadable, or ffprobe failed.
    """
    return await asyncio.to_thread(probe_file_sync, path)


def probe_file_sync(path: str) -> ProbeResult:
    """The blocking half of :func:`probe_file`. Runs ffprobe and parses it."""
    settings = get_settings()
    if not os.path.isfile(path):
        raise ProbeError(f"No such media file: {path}")

    command = [
        settings.FFPROBE_PATH,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        path,
    ]

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as e:
        raise ProbeError(f"ffprobe isn't installed or isn't on PATH: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise ProbeError(f"ffprobe timed out reading {path}") from e

    if completed.returncode != 0:
        raise ProbeError(
            f"ffprobe failed on {path}: {(completed.stderr or '').strip()[:400]}"
        )

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as e:
        raise ProbeError(f"ffprobe returned unreadable JSON for {path}") from e

    result = parse_probe(payload)
    result.subtitle_tracks.extend(external_subtitles(path))
    return result


def parse_probe(payload: dict[str, Any]) -> ProbeResult:
    """
    Turn ffprobe's JSON into a ProbeResult.

    Split out from the subprocess call so the parsing - which is where the
    interesting decisions are - is testable against canned payloads without
    needing ffprobe or a file on disk.
    """
    container = payload.get("format", {})
    streams = payload.get("streams") or []

    result = ProbeResult(
        container=container.get("format_name"),
        duration_s=_as_float(container.get("duration")),
        size=_as_int(container.get("size")),
    )

    for stream in streams:
        kind = stream.get("codec_type")
        if kind == "video" and result.video_codec is None:
            # The first video stream is the picture. Later ones are cover art
            # and thumbnails, which is why this takes the first rather than
            # the last.
            result.video_codec = stream.get("codec_name")
            result.pixel_format = stream.get("pix_fmt")
            result.width = _as_int(stream.get("width"))
            result.height = _as_int(stream.get("height"))
            result.color_transfer = stream.get("color_transfer")
        elif kind == "audio":
            result.audio_tracks.append(_audio_track(stream))
        elif kind == "subtitle":
            track = _subtitle_track(stream)
            if track is not None:
                result.subtitle_tracks.append(track)

    # A container that doesn't report a duration - some remuxes don't - but
    # whose video stream does is still a file the scrub bar can be drawn for.
    if result.duration_s is None:
        for stream in streams:
            if stream.get("codec_type") == "video":
                result.duration_s = _as_float(stream.get("duration"))
                break

    intro, credits_start = chapter_markers(
        payload.get("chapters") or [], result.duration_s
    )
    if intro is not None:
        result.intro_start_s, result.intro_end_s = intro
    result.credits_start_s = credits_start

    return result


def _audio_track(stream: dict[str, Any]) -> dict[str, Any]:
    """One audio stream as the captions panel lists it."""
    tags = stream.get("tags") or {}
    language = tags.get("language")
    channels = _as_int(stream.get("channels"))
    disposition = stream.get("disposition") or {}

    return {
        "index": stream.get("index"),
        "codec": stream.get("codec_name"),
        "language": language_code(language),
        "channels": channels,
        "title": tags.get("title") or None,
        "default": bool(disposition.get("default")),
        "label": _audio_label(language, channels, tags.get("title"), disposition),
    }


def _audio_label(
    language: str | None,
    channels: int | None,
    title: str | None,
    disposition: dict[str, Any],
) -> str:
    """
    What the audio menu shows for a track: "English · 5.1".

    A track with its own title keeps it - whoever muxed the file was being
    specific, usually "Commentary" or "Director's cut" - with the channel
    layout appended, because that is the part you pick between.
    """
    parts: list[str] = [title.strip() if title and title.strip() else language_name(language)]
    if channels:
        parts.append(CHANNEL_LABELS.get(channels, f"{channels}ch"))
    if disposition.get("visual_impaired"):
        parts.append("Audio description")
    return " · ".join(parts)


def _subtitle_track(stream: dict[str, Any]) -> dict[str, Any] | None:
    """
    One embedded subtitle stream, or None if it can't become WebVTT.

    Image-based subtitles (PGS, VobSub) are dropped rather than listed and
    broken: offering a track that renders as nothing is worse than not
    offering it.
    """
    codec = (stream.get("codec_name") or "").casefold()
    if codec not in TEXT_SUBTITLE_CODECS:
        return None

    tags = stream.get("tags") or {}
    disposition = stream.get("disposition") or {}
    language = tags.get("language")
    title = tags.get("title") or None
    forced = bool(disposition.get("forced"))
    sdh = bool(disposition.get("hearing_impaired")) or _looks_sdh(title)

    return {
        "index": stream.get("index"),
        "source": SUBTITLE_EMBEDDED,
        "codec": stream.get("codec_name"),
        "language": language_code(language),
        "title": title,
        "forced": forced,
        "sdh": sdh,
        "default": bool(disposition.get("default")),
        "label": _subtitle_label(language, title, forced, sdh),
    }


def _subtitle_label(
    language: str | None, title: str | None, forced: bool, sdh: bool
) -> str:
    """
    What the subtitles menu shows: "English (SDH)", "Spanish · Latin American".

    The language leads rather than the track title, because the menu is
    scanned by language. A title that adds something - which variant of
    Spanish, or "Signs & Songs" - is kept as a qualifier after it.
    """
    label = language_name(language)
    if title and title.strip() and title.strip().casefold() != label.casefold():
        label = f"{label} · {title.strip()}"
    if sdh:
        label = f"{label} (SDH)"
    if forced:
        label = f"{label} (Forced)"
    return label


def _looks_sdh(text: str | None) -> bool:
    """Whether a track title or filename marker names an SDH / HI track."""
    if not text:
        return False
    words = {part for part in re.split(r"[^a-z0-9]+", text.casefold()) if part}
    return bool(words & SDH_MARKERS) or "sdh" in text.casefold()


def external_subtitles(media_path: str) -> list[dict[str, Any]]:
    """
    The sidecar subtitle files sitting next to a media file.

    Bazarr writes `Movie (2024).en.srt` beside `Movie (2024).mkv`, so a
    sidecar is recognised by sharing the media file's stem. The dotted tail
    that remains - `en`, `en.sdh`, `en.forced` - is the language and its
    markers, which is also how Bazarr itself reads them.

    Returns them sorted by language so the menu order is stable between
    probes rather than following whatever order the directory happened to be
    read in.
    """
    path = Path(media_path)
    try:
        siblings = sorted(path.parent.iterdir())
    except OSError as e:
        logger.warning(f"Couldn't list {path.parent} for sidecar subtitles: {e}")
        return []

    stem = path.stem
    tracks: list[dict[str, Any]] = []

    for sibling in siblings:
        if not sibling.is_file() or sibling.suffix.casefold() not in EXTERNAL_SUBTITLE_SUFFIXES:
            continue
        name = sibling.name
        # With the dot, or "Show - 1" would take "Show - 10"'s subtitles.
        if not name.startswith(f"{stem}."):
            continue

        # Everything between the media file's stem and the extension: for
        # `movie.en.sdh.srt` next to `movie.mkv`, that's "en.sdh".
        tail = name[len(stem) : -len(sibling.suffix)].strip(".")
        parts = [part for part in tail.split(".") if part]
        markers = [part.casefold() for part in parts]
        language_parts = [part for part in parts if part.casefold() not in SDH_MARKERS | FORCED_MARKERS]
        language = language_parts[0] if language_parts else None
        # "hi" is Hindi when no other language is named. One is taken out, so
        # a second still marks SDH.
        if language is None and "hi" in markers:
            markers.remove("hi")
            language = "hi"

        forced = bool(FORCED_MARKERS.intersection(markers))
        sdh = bool(SDH_MARKERS.intersection(markers))

        tracks.append(
            {
                "index": None,
                "source": SUBTITLE_EXTERNAL,
                "codec": sibling.suffix.lstrip(".").casefold(),
                "path": str(sibling),
                "language": language_code(language),
                "title": None,
                "forced": forced,
                "sdh": sdh,
                "default": False,
                "label": _subtitle_label(language, None, forced, sdh),
            }
        )

    tracks.sort(key=lambda track: (track["label"] or ""))
    return tracks


def chapter_markers(
    chapters: list[dict[str, Any]], duration_s: float | None
) -> tuple[tuple[float, float] | None, float | None]:
    """
    Find the intro and the credits among a file's chapters.

    Returns ``((intro_start, intro_end), credits_start)``, either part None
    when nothing matched.

    Only *named* chapters count. A file whose chapters are "Chapter 01"
    through "Chapter 12" - which is most of them - gets no markers, and the
    player simply doesn't offer Skip intro. Guessing from position instead
    ("the first 90 seconds are probably the intro") would put a Skip button
    over the opening scene of every film on the server.

    The credits also fall back to the last chapter when it is named like one,
    which is the common case for a series: a final "Ending" chapter that runs
    to the end of the file.
    """
    intro: tuple[float, float] | None = None
    credits_start: float | None = None

    for chapter in chapters:
        title = ((chapter.get("tags") or {}).get("title") or "").casefold()
        if not title:
            continue
        start = _as_float(chapter.get("start_time"))
        end = _as_float(chapter.get("end_time"))
        if start is None:
            continue

        if intro is None and any(word in title for word in INTRO_CHAPTER_WORDS):
            # An intro with no end, or an implausibly long one, is not
            # something to offer to skip.
            if end is not None and 0 < end - start <= MAX_INTRO_SECONDS:
                intro = (start, end)
            continue

        if credits_start is None and any(word in title for word in CREDITS_CHAPTER_WORDS):
            # A "credits" chapter at the very start of a file is an opening
            # credits sequence, not the end of the film.
            if duration_s is None or start > duration_s / 2:
                credits_start = start

    return intro, credits_start


def _as_float(value: Any) -> float | None:
    """ffprobe reports numbers as strings, and omits what it doesn't know."""
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    # ffprobe writes "N/A" as a nan for some containers.
    return parsed if parsed == parsed else None  # noqa: PLR0124


def _as_int(value: Any) -> int | None:
    """Likewise, for sizes and channel counts."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
