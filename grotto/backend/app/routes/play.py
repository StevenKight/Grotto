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
from app.db.models import PLAY_DIRECT, MediaFile, Title, User
from app.routes.auth import get_current_user
from app.schemas.play import (
    AudioTrack,
    Markers,
    NextEpisode,
    PlayRequest,
    PlayStart,
    QualityOption,
    SubtitleTrack,
)
from app.schemas.titles import TitleKind
from app.services.availability import EpisodeStatus
from app.services.probe import ProbeResult
from app.services.progress import NextEpisodeRef, WatchProgressService
from app.services.stream import (
    QUALITY_PRESETS,
    ByteRange,
    HlsService,
    MediaFileService,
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
from app.services.titles import TitleNotFoundError, availability_of
from app.services.tmdb import TmdbError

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
    user_id: int, file_id: int, resource: str, expires_at: int, signature: str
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


async def _file_or_404(
    db: AsyncSession, service: StreamService, file_id: int
) -> MediaFile:
    try:
        return await service.file_by_id(db, file_id)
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
):
    """
    Everything the player needs to open, in one call.

    Locates the file, probes it the first time it is played, decides between
    direct play and HLS, mints the signed URLs, and reads back where this
    viewer got to last time.

    Raises:
        HTTPException: 404 if TMDB has no such title, 409 if there is nothing
            playable on the server, 502 if TMDB can't be reached, 503 if
            streaming isn't configured.
    """
    try:
        title = await service.resolve_title(db, body.tmdb_id, body.kind)
    except TitleNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))

    try:
        media_file = await service.media_file(db, title, body.season, body.episode)
    except StreamError as e:
        # 409 rather than 404: the title exists and the request is well formed;
        # the server just hasn't got the file. That is the difference the
        # client needs to tell a broken link from "request this first".
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    quality = body.quality if body.quality in QUALITY_PRESETS else "original"
    mode = choose_mode(media_file, quality)

    try:
        payload = await _play_start(
            db,
            service,
            progress,
            current_user.id,
            title,
            media_file,
            quality,
            mode,
            body.season,
            body.episode,
            body.audio_track,
        )
    except StreamError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)
        )

    await db.commit()
    return payload


async def _play_start(
    db: AsyncSession,
    service: StreamService,
    progress: WatchProgressService,
    user_id: int,
    title: Title,
    media_file: MediaFile,
    quality: str,
    mode: str,
    season: int | None,
    episode: int | None,
    audio_track: int | None,
) -> PlayStart:
    """Assemble the PlayStart payload. Split out to keep the route readable."""
    settings = get_settings()
    prefix = settings.API_PREFIX
    probe = MediaFileService.as_probe_result(media_file)

    resource = RESOURCE_FILE if mode == PLAY_DIRECT else RESOURCE_HLS
    signature, expires_at = sign_for(user_id, media_file.id, resource)
    auth = f"sig={signature}&exp={expires_at}&u={user_id}"

    if mode == PLAY_DIRECT:
        url = f"{prefix}/stream/{media_file.id}?{auth}"
    else:
        url = f"{prefix}/hls/{media_file.id}/{quality}/index.m3u8?{auth}"
        if audio_track is not None:
            url = f"{url}&audio={audio_track}"

    # One signature covers every subtitle track on this file: they expire
    # together with the stream, so switching language mid-film doesn't need a
    # round trip back here.
    sub_signature, sub_expires = sign_for(user_id, media_file.id, RESOURCE_SUBTITLE)
    sub_auth = f"sig={sub_signature}&exp={sub_expires}&u={user_id}"

    availability_row = (
        await service.titles.stored_availability(db, [title.id])
    ).get(title.id)

    upcoming = await progress.next_episode(db, title, season, episode)
    episode_row = (
        await MediaFileService.episode_row(db, title.id, season, episode)
        if season is not None and episode is not None
        else None
    )

    return PlayStart(
        file_id=media_file.id,
        mode=mode,
        url=url,
        expires_at=expires_at,
        title=title.title,
        kind=TitleKind(title.kind),
        tmdb_id=title.tmdb_id,
        year=title.year,
        certification=title.certification,
        backdrop_path=title.backdrop_path,
        duration_s=media_file.duration_s,
        quality=quality,
        qualities=[QualityOption(**option) for option in available_qualities(media_file)],
        source_quality=availability_row.quality if availability_row else None,
        audio_tracks=_audio_tracks(probe),
        subtitle_tracks=_subtitle_tracks(probe, media_file.id, prefix, sub_auth),
        markers=Markers(
            intro_start_s=media_file.intro_start_s,
            intro_end_s=media_file.intro_end_s,
            credits_start_s=media_file.credits_start_s,
        ),
        resume_position_s=await progress.resume_position(db, user_id, media_file.id),
        season=season,
        episode=episode,
        episode_name=episode_row.name if episode_row is not None else None,
        still_path=episode_row.still_path if episode_row is not None else None,
        next_episode=_next_episode(upcoming),
        availability=availability_of(availability_row),
    )


def _audio_tracks(probe: ProbeResult) -> list[AudioTrack]:
    """The file's audio tracks, as the captions panel lists them."""
    return [
        AudioTrack(
            index=track["index"],
            label=track.get("label") or "Audio",
            language=track.get("language"),
            codec=track.get("codec"),
            channels=track.get("channels"),
            default=bool(track.get("default")),
        )
        for track in probe.audio_tracks
        if track.get("index") is not None
    ]


def _subtitle_tracks(
    probe: ProbeResult, file_id: int, prefix: str, auth: str
) -> list[SubtitleTrack]:
    """
    The file's subtitle tracks, each with its own signed WebVTT URL.

    Identified by position in the list rather than by stream index, because
    the external Bazarr files in here have no stream index at all.
    """
    return [
        SubtitleTrack(
            id=index,
            label=track.get("label") or "Subtitles",
            language=track.get("language"),
            url=f"{prefix}/subtitles/{file_id}/{index}.vtt?{auth}",
            forced=bool(track.get("forced")),
            sdh=bool(track.get("sdh")),
            default=bool(track.get("default")),
        )
        for index, track in enumerate(probe.subtitle_tracks)
    ]


def _next_episode(upcoming: NextEpisodeRef | None) -> NextEpisode | None:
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
    file_id: int,
    request: Request,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    range_header: str | None = Header(default=None, alias="Range"),
    db: AsyncSession = Depends(get_db),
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
    media_file = await _file_or_404(db, service, file_id)

    # The size is read off disk rather than taken from the probed row: the row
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

    # HEAD gets the headers and none of the body, which is how some players
    # discover the length before they start.
    if request.method == "HEAD":
        return Response(
            status_code=status.HTTP_206_PARTIAL_CONTENT,
            media_type=content_type,
            headers=_range_headers(byte_range, size),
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
    file_id: int,
    quality: str,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    audio: int | None = Query(default=None, description="Audio stream index."),
    db: AsyncSession = Depends(get_db),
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
    media_file = await _file_or_404(db, service, file_id)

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
    file_id: int,
    quality: str,
    index: int,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    audio: int | None = Query(default=None, description="Audio stream index."),
    db: AsyncSession = Depends(get_db),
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
    media_file = await _file_or_404(db, service, file_id)

    if quality not in QUALITY_PRESETS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No quality preset {quality}"
        )

    try:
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
    file_id: int,
    track_id: int,
    signature: str = SignatureQuery,
    expires_at: int = ExpiryQuery,
    user_id: int = UserQuery,
    db: AsyncSession = Depends(get_db),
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
    media_file = await _file_or_404(db, service, file_id)

    try:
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
