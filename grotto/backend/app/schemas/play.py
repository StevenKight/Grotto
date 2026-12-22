"""
play.py

Pydantic models for the player endpoints.

``PlayStart`` is the one that matters: a single response carrying everything
the player needs to draw itself and start playing, so opening the player is
one round trip rather than six. That includes the signed URL, both track
lists, where to resume from, the intro and credits marks, and what comes next.

Image fields are stored as they came, as everywhere else in the API.
"""

from datetime import date
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from app.schemas.titles import Availability, TitleId, TitleKind
from app.services.availability import EpisodeStatus
from app.services.stream import FILE_ID_PATTERN

# The file a play opened, as POST /play named it: "movie-603-7".
FileIdText = Annotated[str, StringConstraints(pattern=FILE_ID_PATTERN)]


class PlayRequest(BaseModel):
    """
    What to play.

    `season` and `episode` are required together for a series and ignored for
    a film. `quality` names one of the presets the settings panel offers;
    "original" means direct play where the browser can manage it.
    """

    title_id: TitleId
    season: int | None = None
    episode: int | None = None
    quality: str = Field(
        default="original",
        description='A quality preset id: "original", "1080p", "720p", "480p".',
    )
    audio_track: int | None = Field(
        default=None,
        description=(
            "The ffmpeg stream index of the audio track to use. Only honoured "
            "on an HLS stream, where the server picks the track; direct play "
            "hands the browser the whole file and it chooses."
        ),
    )


class AudioTrack(BaseModel):
    """One audio option in the captions panel."""

    index: int = Field(description="The ffmpeg stream index, for an HLS switch.")
    label: str = Field(description='e.g. "English · 5.1".')
    language: str | None = None
    codec: str | None = None
    channels: int | None = None
    default: bool = False


class SubtitleTrack(BaseModel):
    """
    One subtitle option.

    `id` is the track's position in the file's list rather than a stream
    index, because external Bazarr files have no stream index and the menu is
    one list of both kinds. It is what the WebVTT URL names.
    """

    id: int
    label: str = Field(description='e.g. "English (SDH)".')
    language: str | None = None
    url: str = Field(description="Signed WebVTT URL for this track.")
    forced: bool = False
    sdh: bool = False
    default: bool = False


class QualityOption(BaseModel):
    """One row of the settings panel's Quality list."""

    id: str
    label: str
    note: str = Field(description='"Direct play", "Repackaged", or "Converted".')
    height: int | None = None


class Markers(BaseModel):
    """
    The intro and credits marks, from the file's chapters.

    All three are often null: most files have generic chapter names, and
    guessing from position instead would put a Skip intro button over the
    opening scene of every film. The player simply doesn't offer what isn't
    here.
    """

    intro_start_s: float | None = None
    intro_end_s: float | None = None
    credits_start_s: float | None = None


class NextEpisode(BaseModel):
    """
    What follows the episode being played.

    Returned even when it isn't playable, because the end card has something
    to say either way: a countdown when it's ready, and Request or Notify me
    when it isn't.
    """

    season: int
    number: int
    name: str | None = None
    still_path: str | None = None
    status: EpisodeStatus
    progress_pct: int | None = Field(
        default=None, description="Download progress, while it is downloading."
    )
    air_date: date | None = None
    playable: bool = Field(description="Whether there is a file to play right now.")


class PlayStart(BaseModel):
    """Everything the player needs to open."""

    file_id: FileIdText
    mode: str = Field(description='"direct" or "hls".')
    url: str = Field(description="Signed stream URL - the file, or an HLS playlist.")
    expires_at: int = Field(
        description=(
            "Unix seconds at which the signature lapses, so a long film can "
            "re-sign before it does rather than finding out mid-playback."
        )
    )
    title: str
    kind: TitleKind
    title_id: TitleId
    year: int | None = None
    certification: str | None = None
    backdrop_path: str | None = None
    duration_s: float | None = None
    quality: str = Field(description="The preset this URL is for.")
    qualities: list[QualityOption]
    source_quality: str | None = Field(
        default=None, description='The file\'s own quality, e.g. "Bluray-1080p".'
    )
    audio_tracks: list[AudioTrack]
    subtitle_tracks: list[SubtitleTrack]
    markers: Markers
    resume_position_s: float = Field(
        description="Where to start. Zero for something not started or finished."
    )
    # Series only.
    season: int | None = None
    episode: int | None = None
    episode_name: str | None = None
    still_path: str | None = None
    next_episode: NextEpisode | None = None
    availability: Availability


class ProgressRequest(BaseModel):
    """
    One progress save.

    Sent every ten seconds while playing and again on pause and close. The
    file id rather than the title, because a show's progress is per episode.
    """

    file_id: FileIdText
    position_s: float = Field(ge=0)
    duration_s: float | None = Field(default=None, ge=0)


class ProgressResponse(BaseModel):
    """
    What was stored.

    `saved` is false when the position was too early to be worth remembering
    (PROGRESS_MIN_SECONDS), which is a successful call rather than an error -
    the player doesn't need to do anything about it.
    """

    saved: bool
    file_id: FileIdText
    position_s: float
    percent: int
    completed: bool


class Preferences(BaseModel):
    """
    The player settings one user wants remembered.

    Every field is nullable and null means "no preference": the player then
    follows the file's own default track and its own defaults for the rest.
    A PUT only changes the fields it carries, so saving a caption size doesn't
    clear a chosen audio language.
    """

    audio_lang: str | None = None
    subtitle_lang: str | None = Field(
        default=None, description='A language code, or "off" for no subtitles.'
    )
    subtitle_size: str | None = Field(default=None, description='"S", "M", or "L".')
    subtitle_bg: bool | None = Field(
        default=None, description="Captions on a box rather than a shadow."
    )
    autoplay_next: bool | None = None
