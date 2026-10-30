"""
browse.py

Routes for the browse surfaces: Home, a category page's Featured view, and
Browse all.

Endpoints:
    GET /home                     - Hero slides and Home's rows
    GET /browse/{kind}/featured   - Hero slides and a category page's rows
    GET /browse/{kind}            - One page of the Browse all grid

`kind` is a path segment here rather than a query parameter, because unlike
the title endpoints these aren't about one ambiguous TMDB id - they are the
three category pages, and each has its own URL in the client.

Security:
    All endpoints require a valid JWT bearer token.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.schemas.browse import (
    BrowseAudio,
    BrowseAvailability,
    BrowsePage,
    BrowseSort,
    RowsPage,
)
from app.schemas.titles import TitleKind
from app.services.browse import BrowseService
from app.services.tmdb import TmdbError

router = APIRouter(tags=["browse"])


def get_browse_service() -> BrowseService:
    return BrowseService()


@router.get("/home", response_model=RowsPage)
async def get_home(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: BrowseService = Depends(get_browse_service),
):
    """
    Return Home: the hero carousel and every row on the page.

    Continue watching comes back empty until the streaming slice lands, as
    does "Because you loved" for anyone who hasn't rated anything yet; the
    client hides any row with no items.

    Raises:
        HTTPException: 502 if TMDB can't be reached.
    """
    try:
        return await service.home(db, current_user.id)
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/browse/{kind}/featured", response_model=RowsPage)
async def get_featured(
    kind: TitleKind,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: BrowseService = Depends(get_browse_service),
):
    """
    Return a category page's Featured view: the hero plus its rows.

    Raises:
        HTTPException: 502 if TMDB can't be reached.
    """
    try:
        return await service.featured(db, kind, current_user.id)
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/browse/{kind}", response_model=BrowsePage)
async def browse_titles(
    kind: TitleKind,
    availability: BrowseAvailability = BrowseAvailability.ALL,
    genre: str | None = Query(
        default=None, description="A TMDB genre name, e.g. \"Drama\". Omit for all."
    ),
    sort: BrowseSort = BrowseSort.ADDED,
    audio: BrowseAudio = Query(
        default=BrowseAudio.ANY,
        description="Anime only. `dub` keeps titles whose file has a non-Japanese track.",
    ),
    page: int = Query(default=1, ge=1, description="1-based page number."),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: BrowseService = Depends(get_browse_service),
):
    """
    Return one page of the Browse all grid.

    The server's own titles come first in the chosen order, then titles from
    TMDB that the server doesn't have. There is no total: TMDB's half has no
    end, so `has_more` is what Load more reads.

    Raises:
        HTTPException: 502 if TMDB can't be reached.
    """
    try:
        return await service.browse(
            db,
            kind,
            availability=availability,
            genre=genre,
            sort=sort,
            audio=audio,
            page=page,
            user_id=current_user.id,
        )
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
