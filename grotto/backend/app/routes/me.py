"""
me.py

Routes for the signed-in user's own state: My list and ratings.

Endpoints:
    GET    /me/list               - The My list page
    PUT    /me/list/{title_id}    - Save a title
    DELETE /me/list/{title_id}    - Remove a title
    PUT    /me/ratings/{title_id} - Rate a title
    DELETE /me/ratings/{title_id} - Clear a rating
    PUT    /me/progress           - Record how far through a file the viewer is
    DELETE /me/progress/{file_id} - Forget a file's progress ("Start over")
    GET    /me/preferences        - The player settings they want remembered
    PUT    /me/preferences        - Change some of them

Titles are named by the id on their card, e.g. "movie-603" or "tv-81189".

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
)
from app.schemas.play import Preferences, ProgressRequest, ProgressResponse
from app.schemas.titles import TitleId, TitleKind, title_key
from app.services.library import ServerLibrary
from app.services.progress import PreferencesService, WatchProgressService
from app.services.stream import StreamError, StreamService
from app.services.user_state import ListService, RatingService

router = APIRouter(prefix="/me", tags=["me"])

def get_list_service() -> ListService:
    return ListService()


def get_rating_service() -> RatingService:
    return RatingService()


def get_server_library() -> ServerLibrary:
    return ServerLibrary()


def get_progress_service() -> WatchProgressService:
    return WatchProgressService()


def get_stream_service() -> StreamService:
    return StreamService()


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


@router.put("/list/{title_id}", response_model=ListItemResponse)
async def add_to_my_list(
    title_id: TitleId,
    added_at: datetime | None = Query(
        default=None,
        description=(
            "The original save date, for Undo. Omitted, the title is saved now."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: ListService = Depends(get_list_service),
    library: ServerLibrary = Depends(get_server_library),
):
    """
    Save a title. Idempotent.

    Raises:
        HTTPException: 404 if there is no such title.
    """
    title = await library.title(title_key(title_id))
    row = await service.add(db, current_user.id, title, added_at=added_at)
    await db.commit()
    return ListItemResponse(
        title_id=title_id,
        in_my_list=True,
        added_at=row.added_at,
    )


@router.delete("/list/{title_id}", response_model=ListItemResponse)
async def remove_from_my_list(
    title_id: TitleId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: ListService = Depends(get_list_service),
):
    """
    Remove a title from the list. Idempotent.
    """
    await service.remove(db, current_user.id, title_key(title_id))
    await db.commit()
    return ListItemResponse(title_id=title_id, in_my_list=False)


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------


@router.put("/ratings/{title_id}", response_model=RatingResponse)
async def rate_title(
    title_id: TitleId,
    body: RatingRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: RatingService = Depends(get_rating_service),
):
    """
    Rate a title: Hate -2, Dislike -1, Like 1, Love 2.

    Raises:
        HTTPException: 422 if the value isn't
            one of the four levels.
    """
    row = await service.set(
        db, current_user.id, title_key(title_id), body.value
    )
    await db.commit()
    return RatingResponse(title_id=title_id, value=row.value)


@router.delete("/ratings/{title_id}", response_model=RatingResponse)
async def clear_rating(
    title_id: TitleId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: RatingService = Depends(get_rating_service),
):
    """
    Clear a rating. Idempotent.
    """
    await service.clear(db, current_user.id, title_key(title_id))
    await db.commit()
    return RatingResponse(title_id=title_id, value=None)


# ---------------------------------------------------------------------------
# Watch progress
# ---------------------------------------------------------------------------


@router.put("/progress", response_model=ProgressResponse)
async def save_progress(
    body: ProgressRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: WatchProgressService = Depends(get_progress_service),
    streams: StreamService = Depends(get_stream_service),
):
    """
    Record how far through a file the viewer is.

    Called every ten seconds while playing, and again on pause and on close,
    so this is the hottest write in the app: one upsert, no reads around it.

    A position under PROGRESS_MIN_SECONDS is dropped rather than stored, and
    the response says so with `saved: false`. That is a successful call -
    opening something and closing it is not watching it, and there is nothing
    the player needs to do about it.

    Raises:
        HTTPException: 404 if there is no such file.
    """
    try:
        media_file = await streams.file_by_id(db, body.file_id)
    except StreamError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    row = await service.save(
        db,
        current_user.id,
        media_file,
        position_s=body.position_s,
        duration_s=body.duration_s,
    )
    await db.commit()

    if row is None:
        return ProgressResponse(
            saved=False,
            file_id=body.file_id,
            position_s=body.position_s,
            percent=0,
            completed=False,
        )

    return ProgressResponse(
        saved=True,
        file_id=body.file_id,
        position_s=row.position_s,
        percent=row.percent(),
        completed=row.completed,
    )


@router.delete("/progress/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def clear_progress(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: WatchProgressService = Depends(get_progress_service),
    streams: StreamService = Depends(get_stream_service),
):
    """
    Forget a file's progress. What "Start over" calls. Idempotent.

    The row is deleted rather than zeroed, so the title leaves Continue
    watching rather than sitting at the front of it at 0%.

    Raises:
        HTTPException: 404 if there is no such file.
    """
    try:
        media_file = await streams.file_by_id(db, file_id)
    except StreamError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    await service.restart(db, current_user.id, media_file)
    await db.commit()


# ---------------------------------------------------------------------------
# Player preferences
# ---------------------------------------------------------------------------


@router.get("/preferences", response_model=Preferences)
async def get_preferences(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    The player settings this user wants remembered.

    All-null for an account that has never opened the captions panel, which
    the player reads as "follow the file's own defaults".
    """
    row = await PreferencesService.get(db, current_user.id)
    if row is None:
        return Preferences()
    return Preferences(
        audio_lang=row.audio_lang,
        subtitle_lang=row.subtitle_lang,
        subtitle_size=row.subtitle_size,
        subtitle_bg=row.subtitle_bg,
        autoplay_next=row.autoplay_next,
    )


@router.put("/preferences", response_model=Preferences)
async def update_preferences(
    body: Preferences,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Change some of the player settings, leaving the rest alone.

    A partial update rather than a replace: the player saves the caption size
    the moment it changes, and that write must not clear the audio language
    chosen an hour ago. Only the fields actually present in the request body
    are touched - which is how an explicit null, meaning "no preference",
    stays tellable apart from "didn't mention it".
    """
    row = await PreferencesService.set(
        db, current_user.id, body.model_dump(exclude_unset=True)
    )
    await db.commit()
    return Preferences(
        audio_lang=row.audio_lang,
        subtitle_lang=row.subtitle_lang,
        subtitle_size=row.subtitle_size,
        subtitle_bg=row.subtitle_bg,
        autoplay_next=row.autoplay_next,
    )
