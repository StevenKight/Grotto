"""
play.py

Routes for playback: starting one, and serving the bytes.

Endpoints:
    POST /play                                  - Everything the player needs
    GET  /stream/{file_id}                      - The file, with byte ranges
    GET  /hls/{file_id}/{quality}/index.m3u8    - The HLS playlist
    GET  /hls/{file_id}/{quality}/{index}.ts    - One transcoded segment
    GET  /subtitles/{file_id}/{track_id}.vtt    - One subtitle track as WebVTT

Security is split in two, deliberately.

``POST /play`` takes a JWT like every other endpoint. The four GETs **cannot**:
they are fetched by a ``<video>`` element and an ``hls.js`` worker, neither of
which can set an Authorization header. So those four are authorised by a
signature in the URL instead - an HMAC over the user, the file, the kind of
resource, and an expiry, minted by ``POST /play``. The JWT never appears in a
URL, where it would end up in browser history and access logs.

The signature binds the *user*, so a URL is not transferable, and the resource,
so a subtitle URL can't be replayed against the media file. See
app/services/stream.py for the signing itself.
"""

import os
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import (
    FileResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.db.models import PLAY_DIRECT, User
from app.routes.auth import get_current_user
from app.routes.turns import in_turn
from app.schemas.play import (
    AudioTrack,
    Markers,
    NextEpisode,
    PlayRequest,
    PlayStart,
    QualityOption,
    SubtitleTrack,
)
from app.schemas.titles import TitleKind, title_key
from app.services.availability import EpisodeAvailability, EpisodeStatus
from app.services.library import ServerLibrary, TitleKey
from app.services.probe import ProbeResult
from app.services.progress import (
    PreferencesService,
    WatchProgressService,
    find_episode,
    next_episode,
)
from app.services.stream import (
    QUALITY_PRESETS,
    ByteRange,
    HlsService,
    MediaFile,
    SignatureError,
    StreamError,
    StreamService,
    available_qualities,
    build_playlist,
    choose_mode,
    iter_file_range,
    parse_range,
    sign_for,
    verify,
)
from app.services.subtitles import SubtitleError, SubtitleService
from app.services.titles import availability_of

router = APIRouter(tags=["play"])

# The three resource kinds a signature can be minted for. In the signed
# payload, so one can't be used in place of another.
RESOURCE_FILE = "file"
RESOURCE_HLS = "hls"
RESOURCE_SUBTITLE = "subtitle"

# Episode states with a file behind them. Only these get the autoplay
# countdown; the rest get the blocked card.
PLAYABLE_EPISODE_STATUSES = (EpisodeStatus.READY,)


def get_stream_service() -> StreamService:
    return StreamService()


def get_server_library() -> ServerLibrary:
    return ServerLibrary()


def get_hls_service() -> HlsService:
    return HlsService()


def get_subtitle_service() -> SubtitleService:
    return SubtitleService()


def get_progress_service() -> WatchProgressService:
    return WatchProgressService()


SignatureQuery = Query(
    alias="sig", description="HMAC signature minted by POST /play."
)
ExpiryQuery = Query(
    alias="exp", description="Unix seconds at which the signature lapses."
)
UserQuery = Query(
    alias="u",
    description=(
        "Which user the signature was minted for. Not a secret - the "
        "signature is what proves anything - but it has to be in the URL "
        "because these endpoints carry no bearer token."
    ),
)


def _authorise(
    user_id: int, file_id: str, resource: str, expires_at: int, signature: str
) -> None:
    """Check a signed URL, or 403."""
    try:
        verify(user_id, file_id, resource, expires_at, signature)
    except SignatureError as e:
        # 403 rather than 401: there is nothing to re-authenticate with here,
        # and a browser prompting for credentials over a video request would
        # be a strange thing to see.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except StreamError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)
        )


async def _file_or_404(service: StreamService, file_id: str) -> MediaFile:
    try:
        return await service.file(file_id)
    except StreamError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


# ---------------------------------------------------------------------------
# Starting a play
# ---------------------------------------------------------------------------


@router.post("/play", response_model=PlayStart)
async def start_play(
    body: PlayRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: StreamService = Depends(get_stream_service),
    progress: WatchProgressService = Depends(get_progress_service),
    library: ServerLibrary = Depends(get_server_library),
):
    """
    Everything the player needs to open, in one call.

    Locates the file, probes it, decides between
    direct play and HLS, mints the signed URLs, and reads back where this
    viewer got to last time.

    Raises:
        HTTPException: 404 if there is no such title, 409 if there is nothing
            playable on the server, 503 if streaming isn't configured.
    """
    key = title_key(body.title_id)
    season, episode = body.season, body.episode
    if season is None and episode is None:
        entry = (await library.snapshot()).entries.get(key)
        if entry is not None and entry.title.is_series:
            episodes = (await library.with_episodes(entry)).episodes
            chosen = await progress.episode_to_play(db, current_user.id, key, episodes)
            if chosen is not None:
                season, episode = chosen.season, chosen.number

    try:
        media_file = await service.play(key, season, episode)
    except StreamError as e:
        # 409 rather than 404: the title exists and the request is well formed;
        # the server just hasn't got the file. That is the difference the
        # client needs to tell a broken link from "request this first".
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    quality = body.quality if body.quality in QUALITY_PRESETS else "original"
    preferences = await PreferencesService.get(db, current_user.id)
    audio_track = body.audio_track
    if audio_track is None and preferences is not None:
        preferred = _in_language(media_file.probe.audio_tracks, preferences.audio_lang)
        audio_track = preferred["index"] if preferred else None
    mode = choose_mode(media_file, quality, audio_track)

    try:
        payload = await _play_start(
            db,
            library,
            progress,
            current_user.id,
            key,
            media_file,
            quality,
            mode,
            season,
            episode,
            audio_track,
            preferences.subtitle_lang if preferences else None,
        )
    except StreamError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)
        )

    await db.commit()
    return payload


async def _play_start(
    db: AsyncSession,
    library: ServerLibrary,
    progress: WatchProgressService,
    user_id: int,
    key: TitleKey,
    media_file: MediaFile,
    quality: str,
    mode: str,
    season: int | None,
    episode: int | None,
    audio_track: int | None,
    subtitle_lang: str | None,
) -> PlayStart:
    """Assemble the PlayStart payload. Split out to keep the route readable."""
    settings = get_settings()
    prefix = settings.API_PREFIX
    probe = media_file.probe
    file_id = str(media_file.id)

    resource = RESOURCE_FILE if mode == PLAY_DIRECT else RESOURCE_HLS
    signature, expires_at = sign_for(user_id, file_id, resource)
    auth = f"sig={signature}&exp={expires_at}&u={user_id}"

    if mode == PLAY_DIRECT:
        url = f"{prefix}/stream/{file_id}?{auth}"
    else:
        url = f"{prefix}/hls/{file_id}/{quality}/index.m3u8?{auth}"
        if audio_track is not None:
            url = f"{url}&audio={audio_track}"

    # One signature covers every subtitle track on this file: they expire
    # together with the stream, so switching language mid-film doesn't need a
    # round trip back here.
    sub_signature, sub_expires = sign_for(user_id, file_id, RESOURCE_SUBTITLE)
    sub_auth = f"sig={sub_signature}&exp={sub_expires}&u={user_id}"

    entry = (await library.snapshot()).entries.get(key)
    if entry is None:
        # The file was just found in Sonarr/Radarr, so the cached copy is behind.
        library.invalidate()
        entry = (await library.snapshot()).entries.get(key)
    if entry is None:
        raise StreamError("Sonarr or Radarr stopped answering. Try again shortly.")
    title = entry.title
    snapshot = await library.with_episodes(entry)
    current = find_episode(snapshot.episodes, season, episode)

    return PlayStart(
        file_id=file_id,
        mode=mode,
        url=url,
        expires_at=expires_at,
        title=title.title,
        kind=TitleKind(title.kind),
        title_id=title.title_id,
        year=title.year,
        certification=title.certification,
        backdrop_path=title.backdrop_path,
        duration_s=probe.duration_s,
        quality=quality,
        qualities=[QualityOption(**option) for option in available_qualities(media_file)],
        source_quality=snapshot.quality,
        audio_tracks=_audio_tracks(probe, audio_track),
        subtitle_tracks=_subtitle_tracks(
            probe, file_id, prefix, sub_auth, subtitle_lang
        ),
        markers=Markers(
            intro_start_s=probe.intro_start_s,
            intro_end_s=probe.intro_end_s,
            credits_start_s=probe.credits_start_s,
        ),
        resume_position_s=await progress.resume_position(db, user_id, media_file.id),
        # A film has neither, whatever was asked for.
        season=season if title.is_series else None,
        episode=episode if title.is_series else None,
        episode_name=current.name if current else None,
        still_path=current.still_path if current else None,
        next_episode=_next_episode(
            next_episode(snapshot.episodes, media_file.id.season, media_file.id.episode)
        ),
        availability=availability_of(snapshot),
    )


def _in_language(
    tracks: list[dict[str, Any]], language: str | None
) -> dict[str, Any] | None:
    """The track to use for a preferred language, the file's own default first."""
    matches = [
        t
        for t in tracks
        if language and t.get("language") == language and not t.get("forced")
    ]
    return next((t for t in matches if t.get("default")), matches[0] if matches else None)


def _audio_tracks(probe: ProbeResult, playing: int | None = None) -> list[AudioTrack]:
    """
    The file's audio tracks, as the captions panel lists them. The default is
    the one playing, which is the file's own unless another was chosen.
    """
    if playing is None:
        playing = (probe.default_audio or {}).get("index")
    return [
        AudioTrack(
            index=track["index"],
            label=track.get("label") or "Audio",
            language=track.get("language"),
            codec=track.get("codec"),
            channels=track.get("channels"),
            default=track["index"] == playing,
        )
        for track in probe.audio_tracks
        if track.get("index") is not None
    ]


def _subtitle_tracks(
    probe: ProbeResult, file_id: str, prefix: str, auth: str, language: str | None
) -> list[SubtitleTrack]:
    """
    The file's subtitle tracks, each with its own signed WebVTT URL.

    Identified by position in the list rather than by stream index, because
    the external Bazarr files in here have no stream index at all.

    The default is the track in the preferred language, none at all when that
    is "off", and the file's own when there is no such track.
    """
    preferred = _in_language(probe.subtitle_tracks, language)
    return [
        SubtitleTrack(
            id=index,
            label=track.get("label") or "Subtitles",
            language=track.get("language"),
            url=f"{prefix}/subtitles/{file_id}/{index}.vtt?{auth}",
            forced=bool(track.get("forced")),
            sdh=bool(track.get("sdh")),
            default=track is preferred
            if preferred or language == "off"
            else bool(track.get("default")),
        )
        for index, track in enumerate(probe.subtitle_tracks)
    ]


def _next_episode(upcoming: EpisodeAvailability | None) -> NextEpisode | None:
    """The next-episode reference as the end card reads it."""
    if upcoming is None:
        return None
    return NextEpisode(
        season=upcoming.season,
        number=upcoming.number,
        name=upcoming.name,
        still_path=upcoming.still_path,
        status=upcoming.status,
        progress_pct=upcoming.progress_pct,
        air_date=upcoming.air_date,
        playable=upcoming.status in PLAYABLE_EPISODE_STATUSES,
    )


# ---------------------------------------------------------------------------
# Direct play
# ---------------------------------------------------------------------------


@router.get("/stream/{file_id}")
async def stream_file(
    file_id: str,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    range_header: str | None = Header(default=None, alias="Range"),
    service: StreamService = Depends(get_stream_service),
):
    """
    Serve the file itself, honouring byte ranges.

    Range support is not optional for video: a browser opens a file with
    `Range: bytes=0-` and then seeks by asking for the bytes it wants. Without
    a 206 it has to download the whole film before it will let anyone scrub.

    Authorised by the URL signature rather than a bearer token - see the module
    docstring.

    Raises:
        HTTPException: 403 if the signature is wrong or expired, 404 if the
            file has gone, 416 if the range can't be satisfied.
    """
    _authorise(user_id, file_id, RESOURCE_FILE, expires_at, signature)
    media_file = await _file_or_404(service, file_id)

    # The size is read off disk rather than taken from the probe: the probe
    # can predate a replaced file, and answering ranges against a stale length
    # is how a player ends up stuck at 99%.
    size = os.path.getsize(media_file.path)
    content_type = _content_type(media_file.path)

    try:
        byte_range = parse_range(range_header, size)
    except ValueError:
        return Response(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{size}"},
        )

    if byte_range is None:
        # No range asked for: hand it over whole, and advertise that ranges
        # work so the browser knows it may seek.
        return FileResponse(
            media_file.path,
            media_type=content_type,
            headers={"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=0"},
        )

    return StreamingResponse(
        iter_file_range(media_file.path, byte_range),
        status_code=status.HTTP_206_PARTIAL_CONTENT,
        media_type=content_type,
        headers=_range_headers(byte_range, size),
    )


def _range_headers(byte_range: ByteRange, size: int) -> dict[str, str]:
    """The headers a 206 must carry."""
    return {
        "Content-Range": f"bytes {byte_range.start}-{byte_range.end}/{size}",
        "Content-Length": str(byte_range.length),
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=0",
    }


def _content_type(path: str) -> str:
    """
    The media type for a file, from its extension.

    Guessed rather than taken from the probe because this is about what the
    browser should be *told*, and for direct play the extension is reliable:
    only browser-playable containers get here.
    """
    suffix = path.rsplit(".", 1)[-1].casefold() if "." in path else ""
    return {
        "mp4": "video/mp4",
        "m4v": "video/mp4",
        "mov": "video/quicktime",
        "webm": "video/webm",
        "mkv": "video/x-matroska",
    }.get(suffix, "application/octet-stream")


# ---------------------------------------------------------------------------
# HLS
# ---------------------------------------------------------------------------


@router.get("/hls/{file_id}/{quality}/index.m3u8")
async def hls_playlist(
    file_id: str,
    quality: str,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    audio: int | None = Query(default=None, description="Audio stream index."),
    service: StreamService = Depends(get_stream_service),
    hls: HlsService = Depends(get_hls_service),
):
    """
    The HLS playlist for a file at one quality.

    Written out rather than produced by ffmpeg, because the segments it names
    don't exist yet - each is transcoded when it is asked for. ENDLIST is what
    tells the player this is a complete VOD timeline it may seek anywhere in,
    rather than a live stream it has to follow.

    Raises:
        HTTPException: 403 on a bad signature, 404 if the file has gone, 409
            if the file has no duration to segment.
    """
    _authorise(user_id, file_id, RESOURCE_HLS, expires_at, signature)
    media_file = await _file_or_404(service, file_id)

    if quality not in QUALITY_PRESETS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No quality preset {quality}"
        )

    lengths = hls.lengths(media_file)
    if not lengths:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This file has no readable duration, so it can't be segmented",
        )

    # The segments carry the playlist's own credentials forward: the player
    # fetches them itself and has no way to add anything.
    query = f"sig={signature}&exp={expires_at}&u={user_id}"
    if audio is not None:
        query = f"{query}&audio={audio}"
    segment_url = (
        f"{get_settings().API_PREFIX}/hls/{file_id}/{quality}/{{index}}.ts?{query}"
    )

    return PlainTextResponse(
        build_playlist(lengths, segment_url),
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "private, max-age=0"},
    )


@router.get("/hls/{file_id}/{quality}/{index}.ts")
async def hls_segment(
    request: Request,
    file_id: str,
    quality: str,
    index: int,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    audio: int | None = Query(default=None, description="Audio stream index."),
    service: StreamService = Depends(get_stream_service),
    hls: HlsService = Depends(get_hls_service),
):
    """
    One transcoded segment, produced on demand and cached.

    Each segment is its own short ffmpeg run, which is what makes seeking
    cheap: jumping an hour into a film costs the one segment landed on rather
    than restarting an encode from the beginning.

    Raises:
        HTTPException: 403 on a bad signature, 404 if the file or segment has
            gone, 503 if ffmpeg failed.
    """
    _authorise(user_id, file_id, RESOURCE_HLS, expires_at, signature)
    media_file = await _file_or_404(service, file_id)

    if quality not in QUALITY_PRESETS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No quality preset {quality}"
        )

    try:
        async with in_turn(request, "convert", user_id):
            path = await hls.segment(media_file, quality, index, audio)
    except StreamError as e:
        # A segment outside the file is a 404; everything else is the
        # transcoder failing, which the player should retry rather than
        # treat as a missing resource.
        detail = str(e)
        if "outside this file" in detail:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail
        )

    return FileResponse(
        path,
        media_type="video/mp2t",
        # Segments are deterministic for a given file and quality, so the
        # browser may keep them for as long as the signature lasts.
        headers={"Cache-Control": "private, max-age=3600"},
    )


# ---------------------------------------------------------------------------
# Subtitles
# ---------------------------------------------------------------------------


@router.get("/subtitles/{file_id}/{track_id}.vtt")
async def subtitle_track(
    request: Request,
    file_id: str,
    track_id: int,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    service: StreamService = Depends(get_stream_service),
    subtitles: SubtitleService = Depends(get_subtitle_service),
):
    """
    One subtitle track as WebVTT, which is the only format `<track>` reads.

    Covers both kinds the same way: a Bazarr `.srt` next to the media is
    converted in-process, and an embedded text stream is pulled out with
    ffmpeg. Either way the conversion is cached, because some browsers
    re-fetch the track on every seek.

    Raises:
        HTTPException: 403 on a bad signature, 404 if the file or track has
            gone, 503 if the track couldn't be converted.
    """
    _authorise(user_id, file_id, RESOURCE_SUBTITLE, expires_at, signature)
    media_file = await _file_or_404(service, file_id)

    try:
        async with in_turn(request, "convert", user_id):
            vtt = await subtitles.webvtt(media_file, track_id)
    except SubtitleError as e:
        detail = str(e)
        if "No subtitle track" in detail:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail
        )

    return PlainTextResponse(
        vtt,
        media_type="text/vtt",
        headers={"Cache-Control": "private, max-age=3600"},
    )
