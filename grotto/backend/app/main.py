import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress

import yaml
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import IS_TESTING, get_settings
from app.db.database import AsyncSessionLocal, engine
from app.routes import router
from app.services.library import LibraryUnavailableError, TitleNotFoundError
from app.services.popular import (
    REFRESH_INTERVAL_SECONDS,
    load_saved_popular,
    refresh_popular,
)
from app.services.requests import RequestService
from app.services.stream import HlsService
from app.utils.logger import setup_logger

settings = get_settings()
logger = setup_logger(__name__)

# How often the dispatch loop looks for requests that need retrying. Requests
# are sent inline when they are made, so this only ever picks up the ones that
# failed - a minute is quick enough that a Sonarr restart costs nobody much.
DISPATCH_INTERVAL_SECONDS = 60

# Every blocking call goes through these: file reads for playback, and requests
# to Sonarr, Radarr and Prowlarr that can take a minute. The default is about one
# per core, which a few slow searches would use up.
WORKER_THREADS = 64

# How often cached HLS segments nobody is watching are cleared out.
SWEEP_INTERVAL_SECONDS = 900


async def _run_forever(
    name: str, interval_seconds: int, pass_fn, at_start: bool = False
) -> None:
    """
    Run one background pass on a timer, for as long as the process lives.

    Plain asyncio tasks rather than a scheduler: each of these is a query and
    a timer, and a dependency that owns the process lifecycle is a lot to take
    on for that. If the full job list in docs/backend-plan.md lands, this is
    the thing to replace.

    Nothing a pass does is allowed to kill the loop. A failure is logged and
    the next pass happens on schedule, because a silently dead background loop
    is worse than a noisy one - it leaves work undone with nothing to say so.
    """
    if not at_start:
        await asyncio.sleep(interval_seconds)
    while True:
        try:
            await pass_fn()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"{name} pass failed: {e}")
        await asyncio.sleep(interval_seconds)


async def dispatch_requests_pass() -> None:
    """Retry what couldn't be sent, and follow up on what season searches missed."""
    async with AsyncSessionLocal() as db:
        service = RequestService()
        sent = await service.dispatch_pending(db)
        await service.search_missed_episodes(db)
    if sent:
        logger.info(f"Dispatched {sent} pending request(s)")


async def sweep_segments_pass() -> None:
    """Delete HLS segments nobody has asked for lately."""
    swept = await asyncio.to_thread(HlsService().sweep)
    if swept:
        logger.info(f"Swept {swept} idle file(s) from the HLS cache")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan context manager for the FastAPI application.
    Handles startup and shutdown events.

    The schema is not touched here: Alembic owns it, and
    ``alembic upgrade head`` runs before the server starts.
    """
    # Startup
    logger.info("Starting application")
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(WORKER_THREADS))
    jobs: list[asyncio.Task] = []
    try:
        with open("openapi.yaml", "w") as f:
            yaml.dump(app.openapi(), f, allow_unicode=True, sort_keys=False)
        logger.info("OpenAPI schema written to openapi.yaml")
        if not settings.SHOKO_API_KEY:
            logger.warning("No SHOKO_API_KEY, so fansub releases won't be recognized")
        if not settings.TMDB_API_KEY:
            logger.warning("No TMDB_API_KEY, so title pages will have less on them")

        # Not under test: the suite is hermetic and a loop waking up mid-test
        # to talk to a faked Sonarr would make it anything but.
        if not IS_TESTING:
            jobs.append(
                asyncio.create_task(
                    _run_forever(
                        "Request dispatch",
                        DISPATCH_INTERVAL_SECONDS,
                        dispatch_requests_pass,
                    )
                )
            )
            jobs.append(
                asyncio.create_task(
                    _run_forever(
                        "Segment sweep", SWEEP_INTERVAL_SECONDS, sweep_segments_pass
                    )
                )
            )
            # What was popular before the restart, until the first refresh is done.
            await load_saved_popular()
            # At once too, or the first page on a new install waits for it.
            jobs.append(
                asyncio.create_task(
                    _run_forever(
                        "Popular titles",
                        REFRESH_INTERVAL_SECONDS,
                        refresh_popular,
                        at_start=True,
                    )
                )
            )
            logger.info(f"{len(jobs)} background job(s) started")

        logger.info("Application started successfully")
        yield
    except Exception as e:
        logger.error(f"Error during startup: {str(e)}")
        raise
    finally:
        # Cleanup
        logger.info("Shutting down application")
        for job in jobs:
            job.cancel()
        for job in jobs:
            with suppress(asyncio.CancelledError):
                await job
        await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description=settings.APP_DESCRIPTION,
    lifespan=lifespan,
    # Temporary: Disable docs in production for security hardening
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)



@app.exception_handler(TitleNotFoundError)
async def title_not_found(_: Request, error: TitleNotFoundError) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=404)


@app.exception_handler(LibraryUnavailableError)
async def library_unavailable(_: Request, error: LibraryUnavailableError) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=503)


# Include router
app.include_router(router, prefix="/api")

logger.info("Application routes configured")
