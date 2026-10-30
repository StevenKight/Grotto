import asyncio
from contextlib import asynccontextmanager, suppress

import yaml
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import IS_TESTING, get_settings
from app.db.database import AsyncSessionLocal, engine
from app.routes import router
from app.services.requests import RequestService
from app.utils.logger import setup_logger

settings = get_settings()
logger = setup_logger(__name__)

# How often the dispatch loop looks for requests that need retrying. Requests
# are sent inline when they are made, so this only ever picks up the ones that
# failed - a minute is quick enough that a Sonarr restart costs nobody much.
DISPATCH_INTERVAL_SECONDS = 60


async def dispatch_requests_forever() -> None:
    """
    Retry requests that couldn't be sent when they were made.

    The one background job in Grotto so far, and deliberately a plain asyncio
    task rather than a scheduler: it is one query on a timer, and a dependency
    that owns the process lifecycle is a lot to take on for that. If the jobs
    in docs/backend-plan.md all land, this is the thing to replace.

    Nothing in here is allowed to kill the loop. A failed pass is logged and
    the next one happens on schedule, because a silently dead retry loop would
    leave requests pending forever with nothing to say so.
    """
    service = RequestService()
    while True:
        await asyncio.sleep(DISPATCH_INTERVAL_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                sent = await service.dispatch_pending(db)
            if sent:
                logger.info(f"Dispatched {sent} pending request(s)")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Request dispatch pass failed: {e}")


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
    dispatcher: asyncio.Task | None = None
    try:
        with open("openapi.yaml", "w") as f:
            yaml.dump(app.openapi(), f, allow_unicode=True, sort_keys=False)
        logger.info("OpenAPI schema written to openapi.yaml")

        # Not under test: the suite is hermetic and a loop waking up mid-test
        # to talk to a faked Sonarr would make it anything but.
        if not IS_TESTING:
            dispatcher = asyncio.create_task(dispatch_requests_forever())
            logger.info("Request dispatch loop started")

        logger.info("Application started successfully")
        yield
    except Exception as e:
        logger.error(f"Error during startup: {str(e)}")
        raise
    finally:
        # Cleanup
        logger.info("Shutting down application")
        if dispatcher is not None:
            dispatcher.cancel()
            with suppress(asyncio.CancelledError):
                await dispatcher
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

# Include router
app.include_router(router, prefix="/api")

logger.info("Application routes configured")
