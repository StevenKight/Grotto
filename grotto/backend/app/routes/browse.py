"""
browse.py

Routes for the browse surfaces: Home, a category page's Featured view, and
Browse all.

Endpoints:
    GET /home                     - Hero slides and Home's rows
    GET /browse/{kind}/featured   - Hero slides and a category page's rows
    GET /browse/{kind}            - One page of the Browse all grid

`kind` is a path segment here rather than a query parameter, because unlike
the title endpoints these aren't about one title - they are the three
category pages, and each has its own URL in the client.

Security:
    All endpoints require a valid JWT bearer token.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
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

router = APIRouter(tags=["browse"])

Indexers = Annotated[
    bool,
    Query(description="False answers from the server alone, without waiting on Prowlarr."),
]


def get_browse_service() -> BrowseService:
    return BrowseService()


@router.get("/home", response_model=RowsPage)
async def get_home(
    indexers: Indexers = True,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: BrowseService = Depends(get_browse_service),
):
    """
    Return Home: the hero carousel and every row on the page.

    The client hides any row with no items.
    """
    return await service.home(db, current_user.id, indexers)


@router.get("/browse/{kind}/featured", response_model=RowsPage)
async def get_featured(
    kind: TitleKind,
    indexers: Indexers = True,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: BrowseService = Depends(get_browse_service),
):
    """
    Return a category page's Featured view: the hero plus its rows.
    """
    return await service.featured(db, kind, current_user.id, indexers)


@router.get("/browse/{kind}", response_model=BrowsePage)
async def browse_titles(
    kind: TitleKind,
    availability: BrowseAvailability = BrowseAvailability.ALL,
    genre: str | None = Query(
        default=None, description="A genre name, e.g. \"Drama\". Omit for all."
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

    The server's own titles and what's popular on the indexers.
    """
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
