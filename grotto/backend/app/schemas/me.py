"""
me.py

Pydantic models for the per-user endpoints: My list, ratings, and requests.

Everything that renders as a card is still a TitleCard (see schemas/titles.py).
My list adds two dates to it and nothing else, because the whole point of the
shared card shape is that the same React component renders My list, Home, and
the browse grids.

The availability and sort vocabularies are deliberately Browse all's
(schemas/browse.py) rather than new ones. My list's chips are worded
differently - "Ready to watch" instead of "On your server" - but they mean the
same four buckets, and a second set of values would mean a second
chip-matching function that could drift from the first.
"""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.db.models import (
    RATING_VALUES,
    SCOPE_EPISODES,
    SCOPE_SEASON,
    SCOPE_TITLE,
)
from app.schemas.titles import TitleCard, TitleKind
from app.services.availability import AvailabilityStatus


class TitleRef(BaseModel):
    """
    The smallest way to name a title: an id plus which namespace it's in.

    A TMDB id alone is ambiguous, so every per-user write takes both.
    """

    tmdb_id: int
    kind: TitleKind


class RequestableTitle(TitleRef):
    """
    One saved title the server hasn't got, for the request-all banner.

    Carries its poster because the banner stacks three of them, and it has to
    be able to do that whatever the grid below is currently filtered to -
    looking the art up among the visible cards would leave empty tiles the
    moment somebody pressed a chip.
    """

    title: str
    poster_path: str | None = None


class MyListEntry(TitleCard):
    """
    One saved title.

    ``arrived_at`` is only set when the title became watchable *after* it was
    saved - that being the thing worth telling somebody ("Arrived yesterday").
    A title that was already on the server when you saved it never arrived;
    it was just there.
    """

    added_at: datetime
    arrived_at: datetime | None = Field(
        default=None,
        description="When the title arrived, if that happened after it was saved.",
    )


class AvailabilityCounts(BaseModel):
    """
    How many saved titles sit under each availability chip.

    Counted after the type filter and before the availability one, so the
    numbers describe what pressing each chip would show you.
    """

    all: int
    on: int
    coming: int
    not_on_server: int


class KindCounts(BaseModel):
    """How many saved titles of each kind, for the type select's labels."""

    movie: int
    show: int
    anime: int


class MyListPage(BaseModel):
    """
    The whole My list page.

    `arrivals` and `requestable` describe the *whole* list rather than the
    current filters, because the rail and the banner they drive are about the
    list as a whole - a banner that said "3 titles aren't on your server" only
    while a particular chip was selected would be telling a different truth
    per click.
    """

    items: list[MyListEntry]
    arrivals: list[MyListEntry] = Field(
        description="Saved titles that arrived in the last 14 days, newest first."
    )
    counts: AvailabilityCounts
    kind_counts: KindCounts
    requestable: list[RequestableTitle] = Field(
        description="Saved titles that aren't on the server and can be requested."
    )


class RatingRequest(BaseModel):
    """
    A thumbs rating: Hate -2, Dislike -1, Like 1, Love 2.

    There is no 0. "No opinion" is clearing the rating, which is a DELETE -
    which is also what makes "Because you loved" a query over rows that exist
    rather than one that has to exclude a neutral value.
    """

    value: int = Field(description="One of -2, -1, 1, 2.")

    @field_validator("value")
    @classmethod
    def _known_level(cls, value: int) -> int:
        if value not in RATING_VALUES:
            raise ValueError(
                f"value must be one of {list(RATING_VALUES)} (Hate, Dislike, Like, Love)"
            )
        return value


class RatingResponse(BaseModel):
    """The rating as it now stands, or null once cleared."""

    tmdb_id: int
    kind: TitleKind
    value: int | None


class ListItemResponse(BaseModel):
    """The saved title as it now stands, so the card can redraw from it."""

    tmdb_id: int
    kind: TitleKind
    in_my_list: bool
    added_at: datetime | None = None


class SaveSearchRequest(BaseModel):
    """
    A search worth remembering.

    In the body rather than the query string, because it is what somebody
    typed and search terms have no business in an access log.
    """

    query: str = Field(min_length=1, max_length=200)

    @field_validator("query")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        term = value.strip()
        if not term:
            raise ValueError("query must not be blank")
        return term


class RequestScope(BaseModel):
    """
    What a request asks for.

    `title` is the whole thing and needs nothing else. `season` takes the
    season numbers. `episodes` takes explicit (season, number) pairs, which is
    the detail page's "Request missing" button.
    """

    tmdb_id: int
    kind: TitleKind
    scope: str = Field(default=SCOPE_TITLE, description="title, season, or episodes.")
    seasons: list[int] = Field(default_factory=list)
    episodes: list[tuple[int, int]] = Field(
        default_factory=list, description="(season, episode number) pairs."
    )

    @field_validator("scope")
    @classmethod
    def _known_scope(cls, value: str) -> str:
        if value not in (SCOPE_TITLE, SCOPE_SEASON, SCOPE_EPISODES):
            raise ValueError(
                f"scope must be one of {SCOPE_TITLE}, {SCOPE_SEASON}, {SCOPE_EPISODES}"
            )
        return value


class RequestResponse(BaseModel):
    """
    What happened to one request.

    `availability` is what the card should now show, so the client can redraw
    the badge from the response rather than guessing or refetching the title.
    """

    id: int
    tmdb_id: int
    kind: TitleKind
    scope: str
    status: str
    availability: AvailabilityStatus
    created_at: datetime


class BatchRequestBody(BaseModel):
    """Request all, from the My list banner."""

    titles: list[TitleRef]


class BatchRequestResponse(BaseModel):
    """
    What happened to a Request all.

    `skipped` is how many the daily quota didn't stretch to and `failed` how
    many couldn't be requested at all, so the toast can say what actually
    happened instead of claiming the whole list went through.
    """

    requested: list[RequestResponse]
    skipped: int
    failed: int
