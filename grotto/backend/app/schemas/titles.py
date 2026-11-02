"""
titles.py

Pydantic models for the title endpoints.

The important one is TitleCard: every list endpoint in the app returns that
same shape, so a single React component renders Home's rows, the browse
grids, search results, and My list. Nothing should return a card-like object
that isn't this.

Image fields are TMDB *paths*, not URLs. The client builds URLs against the
TMDB CDN at whatever size the slot needs, which is both smaller over the wire
and the only way to avoid serving one poster size to every screen.
"""

from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from app.services.availability import AvailabilityStatus, EpisodeStatus


class TitleKind(StrEnum):
    """
    What the UI files a title under.

    These are the three category pages. Anime is separate from shows because
    it has its own page, its own Sonarr root folder, and its own dub/sub
    filter.
    """

    MOVIE = "movie"
    SHOW = "show"
    ANIME = "anime"


class TitleRef(BaseModel):
    """
    The smallest way to name a title: an id plus which namespace it's in.

    A TMDB id alone is ambiguous, so everything that names a title takes both.
    """

    tmdb_id: int
    kind: TitleKind


class Availability(BaseModel):
    """Where a title stands on the server, as every badge and chip reads it."""

    status: AvailabilityStatus
    episodes_have: int | None = None
    episodes_total: int | None = None
    progress_pct: int | None = None
    quality: str | None = None
    available_at: datetime | None = Field(
        default=None, description="When the title first became watchable on this server."
    )


class TitleProgress(BaseModel):
    """
    Where the signed-in viewer is in a title.

    Present only once they've actually started it, which is what makes
    `progress` on a card the same question as "should this show a progress
    bar". For a series it describes one episode, named by `episode_label`.

    The labels are built on the server rather than left to the client because
    the same wording appears on a still card, an episode row, and the player's
    resume chip, and three implementations of "24m left" is three chances to
    disagree.
    """

    media_file_id: int = Field(description="The file this progress is against.")
    position_s: float
    duration_s: float | None = None
    percent: int = Field(description="How far through, 0-100.")
    completed: bool = Field(
        description="Whether they got past PROGRESS_COMPLETE_PCT of it."
    )
    season: int | None = None
    episode: int | None = None
    episode_label: str | None = Field(default=None, description='e.g. "S2 · E4".')
    episode_name: str | None = None
    still_path: str | None = Field(
        default=None, description="TMDB still path for the episode, for still cards."
    )
    time_left_label: str | None = Field(default=None, description='e.g. "24m left".')
    up_next: bool = Field(
        default=False,
        description=(
            "True when this names the *next* episode rather than one in "
            "progress - the viewer finished the last one. The card shows "
            '"Up next" and no progress bar.'
        ),
    )


class TitleCard(BaseModel):
    """
    The shared card shape returned by every list endpoint.

    `in_my_list`, `my_rating`, and `progress` describe the signed-in user
    rather than the title, and are loaded once per page for every card on it
    (see app/services/user_state.py). They default to false/null/absent, which
    is the right answer for the few places that have no user to ask about.
    """

    tmdb_id: int
    kind: TitleKind
    title: str
    year: int | None = None
    poster_path: str | None = None
    backdrop_path: str | None = None
    # Required rather than defaulted: the API always sends a list, and a
    # schema that says otherwise makes every consumer null-check a field
    # that is never null.
    genres: list[str]
    rating: float | None = Field(default=None, description="TMDB vote average, 0-10.")
    availability: Availability
    in_my_list: bool = False
    my_rating: int | None = None
    progress: TitleProgress | None = None


class CastMember(BaseModel):
    """One performer, in TMDB's billing order."""

    name: str
    character: str | None = None
    profile_path: str | None = None


class CrewCredit(BaseModel):
    """A named crew credit, e.g. job "Director"."""

    name: str
    job: str


class SeasonSummary(BaseModel):
    """One season as the picker lists it, without its episodes."""

    season_number: int
    name: str
    episode_count: int
    air_date: date | None = None
    poster_path: str | None = None


class EpisodeDetail(BaseModel):
    """One episode row in the detail page's season list."""

    season: int
    number: int
    name: str | None = None
    overview: str | None = None
    air_date: date | None = None
    runtime: int | None = None
    still_path: str | None = None
    status: EpisodeStatus
    progress_pct: int | None = None
    # How far the viewer got through this episode, for the row's progress bar
    # and its "Watched" / "24m left" line. Absent until they've started it.
    watch_percent: int | None = None
    watched: bool = False
    time_left_label: str | None = None


class SeasonDetail(BaseModel):
    """A season with its episodes, for the detail page's season picker."""

    season_number: int
    name: str
    overview: str | None = None
    episodes_have: int
    episodes_total: int
    episodes: list[EpisodeDetail]


class TitleDetail(TitleCard):
    """
    Everything the detail page shows.

    A superset of TitleCard, so the card the user clicked and the page they
    land on can never disagree about the title's availability.
    """

    tvdb_id: int | None = None
    imdb_id: str | None = None
    overview: str | None = None
    certification: str | None = None
    runtime: int | None = None
    tagline: str | None = None
    cast: list[CastMember]
    crew: list[CrewCredit]
    trailer_key: str | None = Field(
        default=None, description="YouTube key, embedded via youtube-nocookie."
    )
    audio_languages: list[str]
    subtitle_languages: list[str]
    seasons: list[SeasonSummary]
    similar: list[TitleCard]


class AvailabilityBody(BaseModel):
    """Which titles the caller wants the current availability of."""

    titles: list[TitleRef] = Field(
        default_factory=list,
        description="The titles to re-read, at most AVAILABILITY_BATCH_LIMIT of them.",
    )


class AvailabilityEntry(TitleRef):
    """One title's availability, as the poll endpoint reports it."""

    availability: Availability


class AvailabilityPage(BaseModel):
    """
    Availability for a batch of titles, read fresh.

    Titles TMDB no longer recognises are simply absent rather than reported as
    errors: the caller is redrawing badges, and one id it can't place is not a
    reason to leave the rest stale.
    """

    items: list[AvailabilityEntry]
