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

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.routes.turns import in_turn
from app.schemas.search import SearchResults, SearchSuggestions
from app.schemas.titles import TitleKind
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
        description=(
            "False answers at once from what is already known, without waiting on "
            "Radarr and Sonarr."
        ),
    ),
    films_first: bool = Query(
        default=False,
        description="Answer as soon as the films are in, without waiting for shows.",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """Find titles by name, on the server and beyond it, and the genres here."""
    user_id = current_user.id
    asks_apps = indexers and not on_server
    async with in_turn(request, "search", user_id) if asks_apps else nullcontext():
        return await service.search(
            db,
            q,
            kind=kind,
            on_server=on_server,
            indexers=indexers,
            films_first=films_first,
            user_id=user_id,
        )


@router.get("/search/suggestions", response_model=SearchSuggestions)
async def search_suggestions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: SearchService = Depends(get_search_service),
):
    """Return the popular titles and genre tiles for the search start screen."""
    return await service.suggestions(db, current_user.id)


