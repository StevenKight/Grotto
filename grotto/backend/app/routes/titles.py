"""
titles.py

Routes for reading a title: its details joined with where it stands on this
server.

Endpoints:
    GET  /titles/{title_id}                  - Everything the detail page shows
    GET  /titles/{title_id}/anime            - What AniDB adds for an anime
    GET  /titles/{title_id}/recommended      - Similar titles that can be had
    GET  /titles/{title_id}/seasons/{number} - One season's episodes
    POST /titles/availability               - Current availability for a batch
    POST /titles/indexer-check              - Whether the indexers have a batch

Titles are named by the id on their card, e.g. "movie-603" or "tv-81189".

Security:
    All endpoints require a valid JWT bearer token.
"""

from contextlib import nullcontext
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.routes.turns import in_turn
from app.schemas.titles import (
    AnimeDetail,
    AvailabilityBody,
    AvailabilityPage,
    IndexerCheckBody,
    IndexerCheckPage,
    SeasonDetail,
    TitleCard,
    TitleDetail,
    TitleId,
    title_key,
)
from app.services.library import anime_cache
from app.services.titles import TitleService

router = APIRouter(prefix="/titles", tags=["titles"])

# As many as search puts on screen; more would outlast anyone's patience.
INDEXER_CHECK_BATCH_LIMIT = 18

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

    A POST because the batch is a list, and it is still a read: nothing is
    created, and calling it twice says the same thing.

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

    keys = [title_key(ref.title_id) for ref in body.titles]
    return AvailabilityPage(items=await service.availability_for(db, keys))


@router.post("/indexer-check", response_model=IndexerCheckPage)
async def check_indexers(
    body: IndexerCheckBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return whether the indexers have each of the named titles, and queue a
    check of those nobody knows about. Ask again while any are "checking": one
    nobody asks about leaves the queue.

    Raises:
        HTTPException: 413 if the batch is over INDEXER_CHECK_BATCH_LIMIT.
    """
    if len(body.titles) > INDEXER_CHECK_BATCH_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Ask about at most {INDEXER_CHECK_BATCH_LIMIT} titles at a time",
        )

    keys = [title_key(ref.title_id) for ref in body.titles]
    opened = title_key(body.open) if body.open else None
    return IndexerCheckPage(
        items=await service.indexer_check(db, keys, body.term, opened)
    )


@router.get("/{title_id}", response_model=TitleDetail)
async def get_title(
    title_id: TitleId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return everything the detail page shows for one title.

    It comes from Sonarr or Radarr, and the cast, crew, trailer and the seasons
    of a show the server hasn't got from TMDB. All of it is cached.

    Raises:
        HTTPException: 404 if there is no such title.
    """
    return await service.get_detail(db, title_key(title_id), current_user.id)


@router.get("/{title_id}/anime", response_model=AnimeDetail | None)
async def get_title_anime(
    title_id: TitleId,
    request: Request,
    current_user: User = Depends(get_current_user),
    service: TitleService = Depends(get_title_service),
):
    """
    Return what AniDB adds to an anime's detail page, or null if it has nothing.

    Apart from the details themselves, because the first time anybody opens an
    anime Shoko downloads its record, which can take several seconds.

    Raises:
        HTTPException: 404 if there is no such title.
    """
    key = title_key(title_id)
    if (cached := anime_cache.get(key)) is not None:
        return cached[0]
    async with in_turn(request, "anime", current_user.id):
        return await service.get_anime(key)


@router.get("/{title_id}/recommended", response_model=list[TitleCard])
async def get_recommended_titles(
    title_id: TitleId,
    request: Request,
    indexers: bool = True,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return what TMDB recommends to people who liked this title, leaving out
    anything that neither the server nor an indexer has.

    Slow the first time, because the indexers are searched for each one.
    ``indexers=false`` answers at once with those already known to be had.

    Raises:
        HTTPException: 404 if there is no such title.
    """
    user_id = current_user.id
    async with in_turn(request, "recommended", user_id) if indexers else nullcontext():
        return await service.get_recommended(
            db,
            title_key(title_id),
            user_id,
            search=indexers,
            abandoned=request.is_disconnected,
        )


@router.get("/{title_id}/seasons/{season_number}", response_model=SeasonDetail)
async def get_title_season(
    title_id: TitleId,
    season_number: Annotated[int, Path(ge=0, le=9999)],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: TitleService = Depends(get_title_service),
):
    """
    Return one season's episodes, with each episode's state on this server.

    Raises:
        HTTPException: 404 if there is no such title or season, or the title
            is a movie.
    """
    return await service.get_season(
        db, title_key(title_id), season_number, current_user.id
    )
