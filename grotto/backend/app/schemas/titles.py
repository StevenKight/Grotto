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


class TitleCard(BaseModel):
    """
    The shared card shape returned by every list endpoint.

    `in_my_list` and `my_rating` describe the signed-in user. They are always
    false/null until the requests-and-my-list slice fills them in; they are
    declared here so that slice adds data rather than reshaping the contract
    every list endpoint and the client's card component already use.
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
