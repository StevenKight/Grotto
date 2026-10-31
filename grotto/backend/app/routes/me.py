"""
me.py

Routes for the signed-in user's own state: My list and ratings.

Endpoints:
    GET    /me/list               - The My list page
    PUT    /me/list/{tmdb_id}     - Save a title
    DELETE /me/list/{tmdb_id}     - Remove a title
    PUT    /me/ratings/{tmdb_id}  - Rate a title
    DELETE /me/ratings/{tmdb_id}  - Clear a rating
    POST   /me/searches           - Remember a finished search
    DELETE /me/searches/{id}      - Forget one search
    DELETE /me/searches           - Forget all of them

The title routes all take a required `kind`, for the same reason the title
endpoints do: TMDB numbers movies and TV separately, so an id alone doesn't
identify a title. The caller always knows which it has, because the card it
came from said so.

The writes are idempotent. Pressing + twice is the same as pressing it once,
and Undo on a removal is a PUT carrying the original `added_at` - which is what
stops an accidental removal reordering a list sorted by when things were saved.

Security:
    All endpoints require a valid JWT bearer token and only ever touch the
    calling user's own rows.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.schemas.browse import BrowseAvailability, BrowseSort
from app.schemas.me import (
    ListItemResponse,
    MyListPage,
    RatingRequest,
    RatingResponse,
    SaveSearchRequest,
)
from app.schemas.search import RecentSearchEntry
from app.schemas.titles import TitleKind
from app.services.search import RecentSearchService
from app.services.titles import TitleNotFoundError, TitleService
from app.services.tmdb import TmdbError
from app.services.user_state import ListService, RatingService

router = APIRouter(prefix="/me", tags=["me"])

KindQuery = Query(
    description=(
        "Which TMDB namespace the id belongs to. Required: TMDB numbers "
        "movies and TV separately, so an id alone is ambiguous."
    )
)


def get_list_service() -> ListService:
    return ListService()


def get_rating_service() -> RatingService:
    return RatingService()


def get_title_service() -> TitleService:
    return TitleService()


async def _resolve(
    db: AsyncSession, service: TitleService, tmdb_id: int, kind: TitleKind
):
    """
    The `titles` row these routes hang off, fetched from TMDB if need be.

    A title can be saved or rated straight from a card, without the detail
    page ever having been opened, so this is where a title Grotto has never
    seen gets written down.
    """
    try:
        return await service.resolve_title(db, tmdb_id, kind)
    except TitleNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


# ---------------------------------------------------------------------------
# My list
# ---------------------------------------------------------------------------


@router.get("/list", response_model=MyListPage)
async def get_my_list(
    availability: BrowseAvailability = BrowseAvailability.ALL,
    kind: TitleKind | None = Query(
        default=None, description="Narrow to one kind. Omit for all."
    ),
    sort: BrowseSort = BrowseSort.ADDED,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: ListService = Depends(get_list_service),
):
    """
    The My list page: the filtered grid, the arrivals rail, the chip counts,
    and what's still worth requesting.

    The last three describe the whole list rather than the current filters,
    because each is a statement about the list - a banner whose number changed
    when you pressed a chip would be answering a different question each time.
    """
    return await service.page(
        db, current_user.id, availability=availability, kind=kind, sort=sort
    )


@router.put("/list/{tmdb_id}", response_model=ListItemResponse)
async def add_to_my_list(
    tmdb_id: int,
    kind: TitleKind = KindQuery,
    added_at: datetime | None = Query(
        default=None,
        description=(
            "The original save date, for Undo. Omitted, the title is saved now."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: ListService = Depends(get_list_service),
    titles: TitleService = Depends(get_title_service),
):
    """
    Save a title. Idempotent.

    Raises:
        HTTPException: 404 if TMDB has no such title, 502 if TMDB can't be
            reached.
    """
    title = await _resolve(db, titles, tmdb_id, kind)
    row = await service.add(db, current_user.id, title, added_at=added_at)
    await db.commit()
    return ListItemResponse(
        tmdb_id=title.tmdb_id,
        kind=title.kind,
        in_my_list=True,
        added_at=row.added_at,
    )


@router.delete("/list/{tmdb_id}", response_model=ListItemResponse)
async def remove_from_my_list(
    tmdb_id: int,
    kind: TitleKind = KindQuery,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: ListService = Depends(get_list_service),
    titles: TitleService = Depends(get_title_service),
):
    """
    Remove a title from the list. Idempotent.

    Raises:
        HTTPException: 404 if TMDB has no such title, 502 if TMDB can't be
            reached.
    """
    title = await _resolve(db, titles, tmdb_id, kind)
    await service.remove(db, current_user.id, title)
    await db.commit()
    return ListItemResponse(
        tmdb_id=title.tmdb_id, kind=title.kind, in_my_list=False, added_at=None
    )


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------


@router.put("/ratings/{tmdb_id}", response_model=RatingResponse)
async def rate_title(
    tmdb_id: int,
    body: RatingRequest,
    kind: TitleKind = KindQuery,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: RatingService = Depends(get_rating_service),
    titles: TitleService = Depends(get_title_service),
):
    """
    Rate a title: Hate -2, Dislike -1, Like 1, Love 2.

    Raises:
        HTTPException: 404 if TMDB has no such title, 422 if the value isn't
            one of the four levels, 502 if TMDB can't be reached.
    """
    title = await _resolve(db, titles, tmdb_id, kind)
    row = await service.set(db, current_user.id, title, body.value)
    await db.commit()
    return RatingResponse(tmdb_id=title.tmdb_id, kind=title.kind, value=row.value)


@router.delete("/ratings/{tmdb_id}", response_model=RatingResponse)
async def clear_rating(
    tmdb_id: int,
    kind: TitleKind = KindQuery,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: RatingService = Depends(get_rating_service),
    titles: TitleService = Depends(get_title_service),
):
    """
    Clear a rating. Idempotent.

    Raises:
        HTTPException: 404 if TMDB has no such title, 502 if TMDB can't be
            reached.
    """
    title = await _resolve(db, titles, tmdb_id, kind)
    await service.clear(db, current_user.id, title)
    await db.commit()
    return RatingResponse(tmdb_id=title.tmdb_id, kind=title.kind, value=None)


# ---------------------------------------------------------------------------
# Recent searches
# ---------------------------------------------------------------------------


@router.post("/searches", response_model=RecentSearchEntry)
async def save_search(
    body: SaveSearchRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Remember a finished search - Enter was pressed, or a result was opened.

    Not every keystroke: the client only calls this when a search is actually
    committed, because a list of the prefixes somebody typed is not a list of
    what they searched for. Saving a query that's already remembered moves it
    to the top rather than repeating it.
    """
    row = await RecentSearchService.save(db, current_user.id, body.query)
    await db.commit()
    return RecentSearchEntry(id=row.id, query=row.query, searched_at=row.searched_at)


@router.delete("/searches/{search_id}", status_code=status.HTTP_204_NO_CONTENT)
async def forget_search(
    search_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Forget one remembered search. Idempotent."""
    await RecentSearchService.forget(db, current_user.id, search_id)
    await db.commit()


@router.delete("/searches", status_code=status.HTTP_204_NO_CONTENT)
async def clear_searches(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Forget every remembered search. Idempotent."""
    await RecentSearchService.clear(db, current_user.id)
    await db.commit()
