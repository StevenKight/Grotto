"""
titles.py

Pydantic models for the title endpoints.

The important one is TitleCard: every list endpoint in the app returns that
same shape, so a single React component renders Home's rows, the browse
grids, search results, and My list. Nothing should return a card-like object
that isn't this.

"""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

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


# How the API names a title: "movie-<TMDB id>" or "tv-<TVDB id>". Radarr is keyed
# on one and Sonarr on the other, so a number alone doesn't say which title. The
# length limit keeps the number inside the database's integer range.
TitleId = Annotated[str, StringConstraints(pattern=r"^(movie|tv)-[1-9][0-9]{0,8}$")]


def title_key(title_id: str) -> tuple[str, int]:
    """A TitleId as the services use it: ("movie", 603)."""
    namespace, _, external_id = title_id.partition("-")
    return namespace, int(external_id)


class TitleRef(BaseModel):
    """The smallest way to name a title."""

    title_id: TitleId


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


class IndexerState(StrEnum):
    """Whether the indexers have a title the server doesn't."""

    AVAILABLE = "available"
    NOT_FOUND = "not_found"
    CHECKING = "checking"
    # Couldn't be asked, or nobody has.
    UNKNOWN = "unknown"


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
        default=None, description="Artwork URL for the episode, for still cards."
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

    title_id: TitleId
    kind: TitleKind
    title: str
    year: int | None = None
    poster_path: str | None = None
    backdrop_path: str | None = None
    # Required rather than defaulted: the API always sends a list, and a
    # schema that says otherwise makes every consumer null-check a field
    # that is never null.
    genres: list[str]
    rating: float | None = Field(default=None, description="0-10.")
    availability: Availability
    indexer_state: IndexerState | None = Field(
        default=None,
        description="Filled in by search, recommendations and title details only.",
    )
    in_my_list: bool = False
    my_rating: int | None = None
    progress: TitleProgress | None = None
    requested_by_me: bool = Field(
        default=False, description="Filled in by the Coming soon rows only."
    )


class CastMember(BaseModel):
    """One performer, in billing order."""

    name: str
    character: str | None = None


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
    episodes_have: int
    episodes_total: int
    episodes: list[EpisodeDetail]


class TitleDetail(TitleCard):
    """
    Everything the detail page shows.

    A superset of TitleCard, so the card the user clicked and the page they
    land on can never disagree about the title's availability.
    """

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
    requested_at: datetime | None = Field(
        default=None,
        description="When this user last asked for it, until it arrives.",
    )
    odd_length_seasons: list[int] = Field(
        description="Seasons that may hold another show's files, going by their "
        "length. Always empty for anyone but an admin."
    )


class AnimeDetail(BaseModel):
    """What AniDB adds to an anime's detail page. A series is its first season."""

    anidb_id: int
    other_titles: list[str] = Field(description="Its romanized and Japanese titles.")
    rating: float | None = Field(default=None, description="0-10.")
    votes: int
    aired_from: str | None = Field(
        default=None, description="As much as is known: 2024, 2024-03 or 2024-03-09."
    )
    aired_to: str | None = None
    episode_count: int | None = None
    cast: list[CastMember] = Field(
        description="Voice cast, for anime in Shoko's collection."
    )


class AvailabilityBody(BaseModel):
    """Which titles the caller wants the current availability of."""

    titles: list[TitleRef] = Field(
        default_factory=list,
        description="The titles to re-read, at most AVAILABILITY_BATCH_LIMIT of them.",
    )


class IndexerCheckBody(BaseModel):
    """Which titles the caller wants to know the indexers have."""

    titles: list[TitleRef] = Field(
        default_factory=list, description="In the order they are on screen, at most 18."
    )
    term: str | None = Field(
        default=None, max_length=100, description="The search these are the results of."
    )
    open: TitleId | None = Field(default=None, description="The title whose page is open.")


class IndexerCheckEntry(TitleRef):
    state: IndexerState


class IndexerCheckPage(BaseModel):
    items: list[IndexerCheckEntry]


class AvailabilityEntry(TitleRef):
    """One title's availability, as the poll endpoint reports it."""

    availability: Availability


class AvailabilityPage(BaseModel):
    """
    Availability for a batch of titles, read fresh.

    A title neither Sonarr nor Radarr has is reported as missing.
    """

    items: list[AvailabilityEntry]
