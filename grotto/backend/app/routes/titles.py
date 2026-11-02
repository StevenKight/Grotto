"""
titles.py

Routes for reading a title: TMDB metadata joined with where it stands on
this server.

Endpoints:
    GET  /titles/{tmdb_id}                  - Everything the detail page shows
    GET  /titles/{tmdb_id}/seasons/{number} - One season's episodes
    POST /titles/availability               - Current availability for a batch

The two GETs take a required `kind`. A TMDB id on its own doesn't identify a
title: TMDB numbers movies and TV separately, so 603 is The Matrix as a movie
and something else entirely as a series. Every caller already knows which it
has, because the card it came from said so.

Security:
    All endpoints require a valid JWT bearer token.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.schemas.titles import (
    AvailabilityBody,
    AvailabilityPage,
    SeasonDetail,
    TitleDetail,
    TitleKind,
)
from app.services.titles import TitleNotFoundError, TitleService
from app.services.tmdb import TmdbError

router = APIRouter(prefix="/titles", tags=["titles"])

KindQuery = Query(
    description=(
        "Which TMDB namespace the id belongs to. Required: TMDB numbers "
        "movies and TV separately, so an id alone is ambiguous."
    )
)


def get_title_service() -> TitleService:
    return TitleService()


@router.post("/availability", response_model=AvailabilityPage)
async def get_availability(
    body: AvailabilityBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return where each of the named titles stands on the server, right now.

    A POST because the batch is a list of (id, kind) pairs rather than one id,
    and it is still a read: nothing is created, and calling it twice says the
    same thing. What it writes is the availability cache, which is a cache.

    This is the one endpoint that re-reads Sonarr and Radarr rather than
    answering from the library snapshot, because it exists to drive a progress
    bar. The client only asks about titles that are both on screen and
    mid-flight, so there is nothing to poll once everything has arrived.

    Raises:
        HTTPException: 413 if the batch is over AVAILABILITY_BATCH_LIMIT.
    """
    limit = get_settings().AVAILABILITY_BATCH_LIMIT
    if len(body.titles) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Ask about at most {limit} titles at a time",
        )

    return AvailabilityPage(items=await service.availability_for(db, body.titles))


@router.get("/{tmdb_id}", response_model=TitleDetail)
async def get_title(
    tmdb_id: int,
    kind: TitleKind = KindQuery,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return everything the detail page shows for one title.

    Metadata comes from TMDB; availability comes from Sonarr or Radarr and is
    cached, so opening the same title twice in quick succession doesn't read
    them twice.

    Raises:
        HTTPException: 404 if TMDB has no such title, 502 if TMDB can't be
            reached.
    """
    try:
        return await service.get_detail(db, tmdb_id, kind, current_user.id)
    except TitleNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/{tmdb_id}/seasons/{season_number}", response_model=SeasonDetail)
async def get_title_season(
    tmdb_id: int,
    season_number: int,
    kind: TitleKind = KindQuery,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return one season's episodes, with each episode's state on this server.

    Raises:
        HTTPException: 404 if TMDB has no such title or season, or the title
            is a movie; 502 if TMDB can't be reached.
    """
    try:
        return await service.get_season(
            db, tmdb_id, kind, season_number, current_user.id
        )
    except TitleNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TmdbError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
