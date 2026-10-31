"""
search.py

Pydantic models for the search endpoints: the start screen, the results, and
a person's page.

Titles are still TitleCard (see schemas/titles.py) and the grouped sections are
still TitleRow (see schemas/browse.py), so search renders with the same two
React components as Home and the browse grids. The only new shapes here are the
things only search has: a person, a genre link, and the type-chip counts.
"""

from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.browse import TitleRow
from app.schemas.titles import TitleCard, TitleKind


class SearchPerson(BaseModel):
    """
    One person in the results, or at the head of the person view.

    ``known_for`` stands in for the title count the design shows under a
    person's name. A count would mean reading every result's full credits -
    six extra TMDB calls per keystroke-worth of search - and the two titles
    TMDB already sends with a search hit say more about who this is anyway.
    The person *view* does know the real count, because it has the credits.
    """

    tmdb_id: int
    name: str
    role: str = Field(description='What they are, e.g. "Actor" or "Director".')
    profile_path: str | None = None
    known_for: list[str] = Field(
        default_factory=list, description="A couple of titles TMDB knows them for."
    )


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
    each number is what pressing that chip would show. `all` includes the
    people, because the All chip shows them too.
    """

    all: int
    movie: int
    show: int
    anime: int
    people: int


class RecentSearchEntry(BaseModel):
    """One remembered query. The id is what the remove button sends."""

    id: int
    query: str
    searched_at: datetime


class SearchSuggestions(BaseModel):
    """
    The search start screen: what you searched for, what everyone is
    searching for, and somewhere to go if neither helps.

    `popular` is TMDB's trending list joined with this server's availability,
    which is why it is cards rather than strings - the point of the list is
    that you can see what you already have.
    """

    recent: list[RecentSearchEntry]
    popular: list[TitleCard]
    genres: list[SearchGenre] = Field(
        description="Genre tiles, strongest on this server first."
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
    One search: the best answer, the people, the genres, and everything else
    grouped by where it stands on the server.

    `via_person` is set when the query matched nobody's title but exactly one
    person's name - "weir" finds no film called that, so the results are what
    Peter Weir directed, and the client says so.
    """

    query: str
    top_result: SearchTopResult | None = Field(
        default=None, description="The one title the query most likely meant."
    )
    people: list[SearchPerson]
    genres: list[SearchGenre]
    groups: list[TitleRow] = Field(
        description="On your server, on the way, and not on your server yet."
    )
    counts: SearchCounts
    via_person: SearchPerson | None = None


class PersonDetail(SearchPerson):
    """
    Everything the person view shows: who they are and what they were in.

    Their titles arrive in the same three groups the search results use, so
    the person view is the results page with a different heading rather than a
    second layout - and "what of theirs can I actually watch" is answered the
    same way everywhere else in the app answers it.
    """

    groups: list[TitleRow] = Field(
        description="Their titles, grouped by where each stands on the server."
    )
    title_count: int = Field(description="How many of their titles are listed.")
    on_server: int = Field(description="How many of those the server has.")
