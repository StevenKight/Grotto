"""
requests.py

Routes for asking the server to get something.

Endpoints:
    POST /requests       - Request a title, a season, or specific episodes
    POST /requests/batch - Request several titles at once (My list's banner)

A request is written down before it is sent, and sending is attempted inline so
the button that was pressed gives a real answer. Anything that fails is retried
by the dispatch loop (see app/services/requests.py and the lifespan in
app/main.py), which is why a 200 here means "we have your request" rather than
"Sonarr has it" - the response's `status` says which.

Security:
    Both endpoints require a valid JWT bearer token, and both are subject to
    the per-user daily quota (REQUEST_DAILY_LIMIT). Admins are exempt.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import User
from app.routes.auth import get_current_user
from app.schemas.me import (
    BatchRequestBody,
    BatchRequestResponse,
    RequestResponse,
    RequestScope,
)
from app.schemas.titles import title_key
from app.services.requests import (
    RequestQuotaError,
    RequestResult,
    RequestService,
)

router = APIRouter(prefix="/requests", tags=["requests"])

# A batch bigger than this is refused outright rather than walked: Request all
# is sized by somebody's list, and a list of ten thousand would be one HTTP
# request holding the event loop for minutes. The daily quota caps what can
# actually be created anyway.
MAX_BATCH = 100


def get_request_service() -> RequestService:
    return RequestService()


def _to_response(result: RequestResult) -> RequestResponse:
    return RequestResponse(
        id=result.request.id,
        title_id=result.title.title_id,
        scope=result.request.scope,
        status=result.request.status,
        availability=result.availability,
        created_at=result.request.created_at,
    )


@router.post("", response_model=RequestResponse)
async def create_request(
    body: RequestScope,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: RequestService = Depends(get_request_service),
):
    """
    Ask the server for a title, a season, or a set of episodes.

    Returns the request and the title's new availability, so the card that was
    clicked can redraw its badge without refetching the title.

    Raises:
        HTTPException: 404 if there is no such title, 429 if the user is out of
            requests for today.
    """
    try:
        result = await service.create(
            db,
            current_user,
            title_key(body.title_id),
            scope=body.scope,
            seasons=body.seasons,
            episodes=[(s, n) for s, n in body.episodes],
        )
    except RequestQuotaError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e)
        )

    await db.commit()
    service.library.invalidate()
    return _to_response(result)


@router.post("/batch", response_model=BatchRequestResponse)
async def create_requests(
    body: BatchRequestBody,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    service: RequestService = Depends(get_request_service),
):
    """
    Request several titles at once, which is My list's "Request all".

    Partial by design: a list can be longer than a daily quota, so this
    requests what it can and reports the rest as `skipped` rather than
    refusing the lot. Titles that can't be requested at all count as `failed`
    and don't stop the others.

    Raises:
        HTTPException: 413 if the batch is implausibly large.
    """
    if len(body.titles) > MAX_BATCH:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"A batch can hold at most {MAX_BATCH} titles.",
        )

    result = await service.create_batch(
        db, current_user, [title_key(ref.title_id) for ref in body.titles]
    )
    await db.commit()
    service.library.invalidate()

    return BatchRequestResponse(
        requested=[_to_response(r) for r in result.created],
        skipped=result.skipped,
        failed=result.failed,
    )
