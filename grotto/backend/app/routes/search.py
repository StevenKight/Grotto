"""
search.py

Routes for the search page.

Endpoints:
    GET /search              - Results: top result, genres, groups
    GET /search/suggestions  - The start screen, before anything is typed

The recent searches the start screen shows are written through the per-user
routes in app/routes/me.py, because they belong to the user rather than to the
search - `POST /me/searches` is the same kind of thing as `PUT /me/list/{id}`.

Security:
    All endpoints require a valid JWT bearer token.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.schemas.search import SearchResults, SearchSuggestions
from app.schemas.titles import TitleKind
from app.services.search import SearchService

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
        description='The "On my server only" switch.',
    ),
    current_user: User = Depends(get_current_user),
    service: SearchService = Depends(get_search_service),
):
    """
    Search titles and genres. Always empty for now: there is no search source,
    so the filters are accepted and unused.
    """
    return await service.search(q)


@router.get("/search/suggestions", response_model=SearchSuggestions)
async def search_suggestions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """
    Return the search start screen: this user's recent searches and
    the genre tiles.
    """
    return await service.suggestions(db, current_user.id)


