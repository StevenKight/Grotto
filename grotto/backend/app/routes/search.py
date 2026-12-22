"""
search.py

Routes for the search page.

Endpoints:
    GET /search              - Results: top result, genres, groups
    GET /search/suggestions  - The start screen, before anything is typed

The recent searches the start screen also shows live in the browser.

Security:
    All endpoints require a valid JWT bearer token.
"""

from contextlib import nullcontext

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.routes.turns import in_turn
from app.schemas.search import SearchResults, SearchSuggestions
from app.schemas.titles import TitleKind
from app.services.library import LibraryUnavailableError
from app.services.search import SearchService

router = APIRouter(tags=["search"])


def get_search_service() -> SearchService:
    return SearchService()


@router.get("/search", response_model=SearchResults)
async def search(
    request: Request,
    q: str = Query(min_length=1, max_length=100, description="What the user typed."),
    kind: TitleKind | None = Query(
        default=None, description="Narrow the titles to one kind. Omit for all."
    ),
    on_server: bool = Query(
        default=False,
        description='The "On my server only" switch.',
    ),
    indexers: bool = Query(
        default=True,
        description="False answers from the server alone, without waiting on Prowlarr.",
    ),
    pages: int = Query(
        default=1,
        ge=1,
        le=20,
        description="How many pages of results to return, from the first.",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """
    Search the server and Prowlarr's indexers for titles, and the genres here.

    Raises:
        HTTPException: 503 if Sonarr and Radarr couldn't name what was found.
    """
    user_id = current_user.id
    asks_indexers = indexers and not on_server
    try:
        async with in_turn(request, "search", user_id) if asks_indexers else nullcontext():
            return await service.search(
                db,
                q,
                kind=kind,
                on_server=on_server,
                indexers=indexers,
                pages=pages,
                user_id=user_id,
            )
    except LibraryUnavailableError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)
        ) from e


@router.get("/search/suggestions", response_model=SearchSuggestions)
async def search_suggestions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """Return the popular titles and genre tiles for the search start screen."""
    return await service.suggestions(db, current_user.id)


