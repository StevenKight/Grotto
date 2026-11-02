"""
browse.py

Pydantic models for the browse surfaces: Home, a category page's Featured
view, and Browse all.

Everything here is built out of TitleCard (see schemas/titles.py). A row is a
heading and a list of cards; a hero slide is a card with the few extra fields
the big treatment needs. One React component renders cards everywhere, which
is only true because nothing in this module invents a second card shape.

Rows are returned even when they are empty. Continue watching has nothing in
it until the playback slice lands, and "Because you loved" has nothing in it
for someone who hasn't rated anything; the client hides any row with no items,
so a row arriving empty is a normal state rather than a missing one.
"""

from enum import StrEnum

from pydantic import BaseModel, Field

from app.schemas.titles import TitleCard


class BrowseAvailability(StrEnum):
    """
    The availability chips on Browse all.

    Four buckets over the seven availability statuses, because "is it on my
    server, on its way, or neither" is the only distinction worth a filter.
    """

    ALL = "all"
    ON_SERVER = "on"
    COMING_SOON = "coming"
    NOT_ON_SERVER = "not"


class BrowseSort(StrEnum):
    """
    Browse all's sort order.

    ADDED is when *this server* got the title, which is the one people
    actually want and the one TMDB can't answer. Titles the server doesn't
    have fall to the end of that order.
    """

    ADDED = "added"
    RATING = "rating"
    YEAR = "year"
    AZ = "az"


class BrowseAudio(StrEnum):
    """
    The anime page's audio filter.

    DUB reads the audio languages Sonarr reports for the file on disk, so it
    only ever narrows to anime the server actually has dubbed.
    """

    ANY = "any"
    DUB = "dub"


class HeroKicker(StrEnum):
    """
    Which icon sits next to a hero slide's kicker line.

    The slide says what kind of news it is - something arrived, or something
    is worth a look - and the icon has to agree with the words.
    """

    CHECK = "check"
    SPARKLE = "sparkle"


class HeroSlide(TitleCard):
    """
    One slide of the hero carousel.

    A superset of TitleCard, so the hero and the cards below it can never
    disagree about a title's availability.
    """

    kicker: str = Field(description='The line above the title, e.g. "Just added".')
    kicker_icon: HeroKicker
    overview: str | None = None
    certification: str | None = None
    runtime: int | None = None
    season_count: int | None = Field(
        default=None, description="Seasons TMDB lists. None for films."
    )


class TitleRow(BaseModel):
    """
    One horizontal rail: a heading and the cards in it.

    `genre` and `availability` are the row's "See all" destination - the
    filters Browse all should open with. A genre row sends you to that genre;
    Coming soon and Popular-not-on-your-server send you to their chip.
    """

    id: str
    title: str
    subtitle: str | None = None
    link_label: str | None = Field(
        default=None, description='Overrides the "See all" link text.'
    )
    genre: str | None = None
    availability: BrowseAvailability | None = None
    still: bool = Field(
        default=False,
        description=(
            "Render this row as 16:9 still cards rather than posters. "
            "Continue watching does: the card is about an episode you are "
            "partway through, so it shows that episode's still and a "
            "progress bar, which a poster has no room for."
        ),
    )
    items: list[TitleCard]


class RowsPage(BaseModel):
    """A hero carousel over a stack of rows: Home, and each Featured view."""

    hero: list[HeroSlide]
    rows: list[TitleRow]


class BrowsePage(BaseModel):
    """
    One page of the Browse all grid.

    There is no total. The candidate set is the server's library plus however
    much of TMDB's catalogue the filters reach, and TMDB's half is effectively
    unbounded - any number here would be a number about Grotto's paging rather
    than about how many titles match. `has_more` is the question that can be
    answered honestly, and it's the only one Load more asks.
    """

    items: list[TitleCard]
    page: int = Field(description="1-based page number.")
    has_more: bool
    genres: list[str] = Field(
        description="TMDB's genre names for this kind, for the genre filter."
    )
