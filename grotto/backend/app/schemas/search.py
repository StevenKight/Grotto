"""
search.py

Pydantic models for the search endpoints: the start screen and the
results.

Titles are still TitleCard (see schemas/titles.py) and the grouped sections are
still TitleRow (see schemas/browse.py), so search renders with the same two
React components as Home and the browse grids. The only new shapes here are the
things only search has: a genre link and the type-chip counts.
"""

from pydantic import BaseModel, Field

from app.schemas.browse import TitleRow
from app.schemas.titles import TitleCard, TitleKind


class SearchGenre(BaseModel):
    """
    A genre the query matched, as a link into Browse all.

    `kind` is which category page to open it on, so the link lands on
    `/movies?view=browse&genre=Horror` rather than a genre with no home.
    """

    kind: TitleKind
    genre: str


class SearchCounts(BaseModel):
    """
    What each type chip says next to its label.

    Counted after the "On my server only" switch and before the type chip, so
    each number is what pressing that chip would show.
    """

    all: int
    movie: int
    show: int
    anime: int


class SearchSuggestions(BaseModel):
    """The search start screen: somewhere to go before anything is typed."""

    genres: list[SearchGenre] = Field(
        description="Genre tiles, strongest on this server first."
    )
    popular: TitleRow = Field(
        description="What is popular on the indexers. Empty until that is known."
    )


class SearchTopResult(TitleCard):
    """
    The one card that leads the page.

    A TitleCard with the synopsis added, because the top result is given the
    room to say what the title actually is - the same reason a hero slide
    carries one. Everything else about it is the card the groups below show,
    so the two can't disagree.
    """

    overview: str | None = None


class SearchResults(BaseModel):
    """
    One search: the best answer, the genres, and everything else grouped by
    where it stands on the server.
    """

    query: str
    top_result: SearchTopResult | None = Field(
        default=None, description="The one title the query most likely meant."
    )
    genres: list[SearchGenre]
    groups: list[TitleRow] = Field(
        description="On your server, on the way, and not on your server yet."
    )
    counts: SearchCounts
    has_more: bool = Field(description="Whether asking for another page would add any.")
    indexers_searched: bool = Field(
        description="False when Prowlarr couldn't be asked, so only the server was."
    )
