"""
subtitles.py

Turns whatever subtitles a file has into WebVTT, which is the only format a
``<track>`` element reads.

Two sources, one output. Bazarr writes `.srt` files next to the media, and
most releases also carry text tracks inside the container. Both are listed
together by the probe (see app/services/probe.py); this module is what fetches
one of them as VTT when the viewer picks it.

The conversion is cached on disk next to the HLS segments, because the same
track is re-fetched on every seek in some browsers and SubRip for a
three-hour film is not free to re-parse each time.

Example:
    from app.services.subtitles import SubtitleService

    service = SubtitleService()
    vtt = await service.webvtt(media_file, track_index=2)
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.db.models import SUBTITLE_EXTERNAL
from app.services.library import lock_for
from app.services.stream import MediaFile, StreamError, within_media_root
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long ffmpeg gets to pull one subtitle stream out of a container. Text
# subtitles are tiny, but ffmpeg still has to walk the whole file to find
# them all, which on a 27 GB remux off a spinning disk is not instant.
EXTRACT_TIMEOUT_SECONDS = 900
# Apart from video's limit, so a long extraction never makes playback wait.
_extracting = asyncio.Semaphore(4)

# SubRip timestamps are `HH:MM:SS,mmm`; WebVTT wants a dot. Matched rather
# than blanket-replaced because commas are also ordinary punctuation in the
# subtitle text itself, and "Well, hello" must not become "Well. hello".
SRT_TIMESTAMP = re.compile(
    r"(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2})[,.](?P<ms>\d{1,3})"
)

# Where the ASS/SSA dialogue text sits: the tenth comma-separated field.
ASS_DIALOGUE_FIELDS = 9

# ASS inline override codes, e.g. `{\i1}`. Stripped rather than translated:
# WebVTT has no equivalent for most of them and leaving them in puts literal
# braces on screen. `{` is excluded inside too, or a line full of them takes
# quadratic time.
ASS_OVERRIDE = re.compile(r"\{[^{}]*\}")
# The same codes as found in SubRip files. Only those starting with a
# backslash, so real text in braces stays, and never across lines. A line of
# nothing else goes whole, because a blank line would end the cue.
SRT_OVERRIDE = re.compile(r"(?m)^(?:\{\\[^{}\n]*\})+\n|\{\\[^{}\n]*\}")


class SubtitleError(Exception):
    """Raised when a subtitle track can't be read or converted."""


def srt_to_vtt(text: str) -> str:
    """
    Convert SubRip to WebVTT.

    Three things have to change: the file needs a WEBVTT header, timestamps
    use a dot for the fractional second rather than a comma, and millisecond
    fields have to be exactly three digits - some tools write two, which a
    strict WebVTT parser rejects outright.

    Done in Python rather than by shelling out to ffmpeg because it is a dozen
    lines, and a subprocess per subtitle track per seek is not.
    """
    # A BOM before WEBVTT makes the parser reject the whole file.
    body = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")

    def _timestamp(match: re.Match[str]) -> str:
        milliseconds = match.group("ms").ljust(3, "0")[:3]
        return (
            f"{int(match.group('h')):02d}:{match.group('m')}:"
            f"{match.group('s')}.{milliseconds}"
        )

    converted = SRT_TIMESTAMP.sub(_timestamp, SRT_OVERRIDE.sub("", body))
    return f"WEBVTT\n\n{converted.strip()}\n"


def ass_to_vtt(text: str) -> str:
    """
    Convert ASS/SSA to WebVTT, keeping the text and dropping the styling.

    ASS is a styling language as much as a subtitle format, and almost none of
    it survives the trip - position, rotation, karaoke timing. What a viewer
    wants from a subtitle track is the words at the right moment, so that is
    what this keeps.
    """
    lines = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: list[str] = []
    index = 0

    for line in lines:
        if not line.startswith("Dialogue:"):
            continue
        fields = line[len("Dialogue:") :].split(",", ASS_DIALOGUE_FIELDS)
        if len(fields) <= ASS_DIALOGUE_FIELDS:
            continue

        start = _ass_timestamp(fields[1].strip())
        end = _ass_timestamp(fields[2].strip())
        if start is None or end is None:
            continue

        body = ASS_OVERRIDE.sub("", fields[ASS_DIALOGUE_FIELDS])
        body = body.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        body = body.strip()
        if not body:
            continue

        index += 1
        cues.append(f"{index}\n{start} --> {end}\n{body}")

    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n"


def _ass_timestamp(raw: str) -> str | None:
    """
    ASS times are `H:MM:SS.cc` - centiseconds, and a single-digit hour.

    Returns a WebVTT timestamp, or None if the field isn't one.
    """
    match = re.fullmatch(r"(\d+):(\d{2}):(\d{2})[.,](\d{1,3})", raw)
    if match is None:
        return None
    hours, minutes, seconds, fraction = match.groups()
    milliseconds = fraction.ljust(3, "0")[:3] if len(fraction) != 2 else f"{fraction}0"
    return f"{int(hours):02d}:{minutes}:{seconds}.{milliseconds}"


def to_webvtt(text: str, codec: str | None) -> str:
    """
    Convert subtitle text of a known codec to WebVTT.

    A track that is already VTT is passed through with its header ensured,
    because a `.vtt` sidecar missing its WEBVTT line is a file no browser will
    load and is trivially fixable here.
    """
    kind = (codec or "").casefold()
    if kind in ("ass", "ssa"):
        return ass_to_vtt(text)
    if kind in ("webvtt", "vtt"):
        stripped = text.lstrip("﻿")
        if stripped.lstrip().upper().startswith("WEBVTT"):
            return stripped
        return f"WEBVTT\n\n{stripped.strip()}\n"
    # SubRip, mov_text, and anything else text-shaped: ffmpeg writes mov_text
    # out as SubRip, so they share a path.
    return srt_to_vtt(text)


class SubtitleService:
    """Fetches one subtitle track as WebVTT, caching the conversion."""

    def __init__(self) -> None:
        settings = get_settings()
        # Beside the HLS segments rather than next to the media, because the
        # media root is mounted read-only and this is derived data anyway.
        self.cache_dir = Path(settings.HLS_CACHE_DIR) / "subtitles"

    @staticmethod
    def track_for(file: MediaFile, track_index: int) -> dict[str, Any]:
        """
        One track off a media file's list, by its position in it.

        Addressed by position rather than by the stream's own index, because
        external sidecar files have no stream index at all and the player's
        menu is a single list of both kinds.

        Raises:
            SubtitleError: There is no such track.
        """
        tracks = file.probe.subtitle_tracks
        if track_index < 0 or track_index >= len(tracks):
            raise SubtitleError(f"No subtitle track {track_index} on file {file.id}")
        return tracks[track_index]

    async def webvtt(self, file: MediaFile, track_index: int) -> str:
        """
        One track's text as WebVTT.

        Raises:
            SubtitleError: The track doesn't exist, or couldn't be read.
        """
        track = self.track_for(file, track_index)
        cache_path = self._cache_path(file, track)

        cached = await asyncio.to_thread(_read_if_present, cache_path)
        if cached is not None:
            return cached

        async with lock_for(str(cache_path)):
            cached = await asyncio.to_thread(_read_if_present, cache_path)
            if cached is not None:
                return cached

            if track.get("source") == SUBTITLE_EXTERNAL:
                vtt = await self._from_sidecar(track)
            else:
                vtt = await self._from_container(file, track)

            await asyncio.to_thread(_write, cache_path, vtt)
        return vtt

    async def _from_sidecar(self, track: dict[str, Any]) -> str:
        """Read a Bazarr `.srt` (or `.ass`, or `.vtt`) off disk and convert it."""
        path = track.get("path")
        if not path:
            raise SubtitleError("External subtitle track has no path")
        # The same jail as the media itself: the path came from a directory
        # listing rather than from a user, but it is still a path being opened.
        if not within_media_root(path):
            raise SubtitleError("Subtitle file is outside MEDIA_ROOT")

        def _read() -> str:
            try:
                raw = Path(path).read_bytes()
            except OSError as e:
                raise SubtitleError(f"Couldn't read {path}: {e}") from e
            # Subtitles come from everywhere and are encoded accordingly.
            # UTF-8 first, then the Windows-1252 that most of the rest are,
            # which decodes any byte sequence rather than failing.
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.decode("cp1252", errors="replace")

        text = await asyncio.to_thread(_read)
        return to_webvtt(text, track.get("codec"))

    async def _from_container(self, file: MediaFile, track: dict[str, Any]) -> str:
        """Pull an embedded text track out with ffmpeg and convert it."""
        index = track.get("index")
        if index is None:
            raise SubtitleError("Embedded subtitle track has no stream index")

        settings = get_settings()
        command = [
            settings.FFMPEG_PATH,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            file.path,
            "-map",
            f"0:{index}",
            # ffmpeg's own WebVTT muxer, so there is nothing left to convert.
            # It handles the timestamp and escaping rules properly, which is
            # more than a hand-rolled pass over ASS would.
            "-f",
            "webvtt",
            "-",
        ]

        def _run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=EXTRACT_TIMEOUT_SECONDS,
                check=False,
            )

        try:
            async with _extracting:
                completed = await asyncio.to_thread(_run)
        except FileNotFoundError as e:
            raise SubtitleError(f"ffmpeg isn't installed or isn't on PATH: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise SubtitleError("ffmpeg timed out extracting subtitles") from e

        if completed.returncode != 0 or not (completed.stdout or "").strip():
            raise SubtitleError(
                f"ffmpeg couldn't extract track {index}: "
                f"{(completed.stderr or '').strip()[:300]}"
            )

        return to_webvtt(completed.stdout, "webvtt")

    def _cache_path(self, file: MediaFile, track: dict[str, Any]) -> Path:
        """
        Where one converted track is kept.

        Named by what the track is rather than its place in the menu, which
        moves when Bazarr adds another file. And by when a sidecar was written,
        because Bazarr replaces a bad one with a better one of the same name.
        """
        sidecar = track.get("path")
        source = f"{file.path}:{sidecar or track.get('index')}"
        if sidecar and os.path.exists(sidecar):
            source += f":{os.stat(sidecar).st_mtime_ns}"
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
        return self.cache_dir / f"{file.id}-{digest}.vtt"


def _read_if_present(path: Path) -> str | None:
    """The cached conversion, or None when there isn't one."""
    try:
        if path.exists() and path.stat().st_size > 0:
            return path.read_text(encoding="utf-8")
    except OSError as e:
        logger.warning(f"Couldn't read cached subtitles at {path}: {e}")
    return None


def _write(path: Path, text: str) -> None:
    """Cache a conversion, via a temporary file so a reader never sees half."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".vtt.part")
        partial.write_text(text, encoding="utf-8")
        partial.replace(path)
    except OSError as e:
        # The cache is an optimisation; failing to write it is not a reason to
        # fail the request that produced the text.
        logger.warning(f"Couldn't cache subtitles at {path}: {e}")


__all__ = [
    "StreamError",
    "SubtitleError",
    "SubtitleService",
    "ass_to_vtt",
    "srt_to_vtt",
    "to_webvtt",
]
