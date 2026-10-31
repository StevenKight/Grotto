"""
search.py

Routes for the search page.

Endpoints:
    GET /search              - Results: top result, people, genres, groups
    GET /search/suggestions  - The start screen, before anything is typed
    GET /people/{tmdb_id}    - One person and what they were in

The recent searches the start screen shows are written through the per-user
routes in app/routes/me.py, because they belong to the user rather than to the
search - `POST /me/searches` is the same kind of thing as `PUT /me/list/{id}`.

Security:
    All endpoints require a valid JWT bearer token.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.schemas.search import PersonDetail, SearchResults, SearchSuggestions
from app.schemas.titles import TitleKind
from app.services.search import SearchService
from app.services.tmdb import TmdbError, TmdbNotFoundError

router = APIRouter(tags=["search"])


def get_search_service() -> SearchService:
    return SearchService()


@router.get("/search", response_model=SearchResults)
async def search(
    q: str = Query(min_length=1, description="What the user typed."),
    kind: TitleKind | None = Query(
        default=None, description="Narrow the titles to one kind. Omit for all."
    ),
    on_server: bool = Query(
        default=False,
        description='The "On my server only" switch. People are unaffected.',
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """
    Search titles, people, and genres.

    The counts are taken before `kind` is applied, so the type chips say what
    pressing each of them would show rather than what the current one does.

    Raises:
        HTTPException: 502 if TMDB can't be reached.
    """
    try:
        return await service.search(
            db, q, kind=kind, on_server=on_server, user_id=current_user.id
        )
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/search/suggestions", response_model=SearchSuggestions)
async def search_suggestions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """
    Return the search start screen: this user's recent searches, what's
    popular on TMDB this week, and the genre tiles.

    Raises:
        HTTPException: 502 if TMDB can't be reached.
    """
    try:
        return await service.suggestions(db, current_user.id)
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/people/{tmdb_id}", response_model=PersonDetail)
async def get_person(
    tmdb_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """
    Return one person, their role, and their titles with availability.

    No `kind` here, unlike the title routes: TMDB numbers people in their own
    namespace, so the id is unambiguous on its own.

    Raises:
        HTTPException: 404 if TMDB has no such person, 502 if TMDB can't be
            reached.
    """
    try:
        return await service.person(db, tmdb_id, current_user.id)
    except TmdbNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
