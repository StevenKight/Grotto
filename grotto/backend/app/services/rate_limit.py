"""
rate_limit.py

A small in-process rate limiter for the auth routes.

Login, register, and the password reset routes are the endpoints worth
throttling, and the API runs as a single container, so an in-memory sliding
window is enough — there is no Redis in the stack to coordinate through. If
Grotto ever runs more than one API replica this needs to move to a shared
store, since each process would otherwise keep its own count.

Hits are bucketed per route and per client IP. Requests outside the window are
forgotten lazily on the next check, so memory stays proportional to recent
traffic.

Example:
    login_limit = RateLimiter("login", limit=10, window_seconds=300)

    @router.post("/login", dependencies=[Depends(login_limit)])
    async def login(...):
        ...
"""

import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

from app.config import get_settings
from app.utils.logger import setup_logger

settings = get_settings()
logger = setup_logger(__name__)


def client_ip(request: Request) -> str:
    """
    Best-effort client IP for a request.

    Behind the bundled nginx the real address arrives in X-Real-IP. Not
    X-Forwarded-For: nginx only adds to what the client wrote there, so a new
    made-up address for each try would get around the limit.

    Args:
        request: The incoming request.

    Returns:
        The client's IP address, or "unknown" if it can't be determined.
    """
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip
    return request.client.host if request.client else "unknown"


class RateLimiter:
    """
    A sliding-window rate limiter usable as a FastAPI dependency.

    Attributes:
        name: Route name the bucket is keyed under, so two routes sharing an
            IP don't share a budget.
        limit: How many requests are allowed per window.
        window_seconds: Length of the window, in seconds.
    """

    def __init__(self, name: str, limit: int, window_seconds: int):
        self.name = name
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        """Forget all recorded hits. Used between tests."""
        self._hits.clear()

    def __call__(self, request: Request) -> None:
        """
        Record a hit and reject the request if the window is full.

        Args:
            request: The incoming request.

        Raises:
            HTTPException: 429 Too Many Requests once the limit is reached.
        """
        if not settings.RATE_LIMIT_ENABLED:
            return

        key = f"{self.name}:{client_ip(request)}"
        now = time.monotonic()
        hits = self._hits[key]

        cutoff = now - self.window_seconds
        while hits and hits[0] <= cutoff:
            hits.popleft()

        if len(hits) >= self.limit:
            retry_after = int(hits[0] + self.window_seconds - now) + 1
            logger.warning(f"Rate limit hit for {key}")
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(retry_after)},
            )

        hits.append(now)


# Shared limiters, one per throttled route.
login_rate_limit = RateLimiter(
    "login",
    limit=settings.LOGIN_RATE_LIMIT,
    window_seconds=settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS,
)
register_rate_limit = RateLimiter(
    "register",
    limit=settings.REGISTER_RATE_LIMIT,
    window_seconds=settings.REGISTER_RATE_LIMIT_WINDOW_SECONDS,
)
password_reset_rate_limit = RateLimiter(
    "password_reset",
    limit=settings.PASSWORD_RESET_RATE_LIMIT,
    window_seconds=settings.PASSWORD_RESET_RATE_LIMIT_WINDOW_SECONDS,
)

ALL_LIMITERS = (login_rate_limit, register_rate_limit, password_reset_rate_limit)
