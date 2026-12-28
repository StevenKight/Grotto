"""
auth.py

Authentication service for access tokens, refresh tokens, and the cookie they
travel in.

Two kinds of token are issued:

- **Access tokens** are short-lived JWTs (15 minutes by default) sent in the
  ``Authorization`` header. They carry the user's email in ``sub`` and their
  role in ``role``.
- **Refresh tokens** are opaque random strings that live for 30 days in an
  httpOnly cookie and are stored only as a hash. They rotate on every use, so
  a redeemed token is immediately revoked and replaced. Presenting a token
  that was redeemed a while ago means the cookie leaked, and every refresh
  token for that user is deleted in response.

Example:
    from app.services.auth import create_access_token, issue_refresh_token

    access_token = create_access_token(user)
    refresh_token = await issue_refresh_token(db, user)
    set_refresh_cookie(response, refresh_token)
"""

from datetime import UTC, datetime, timedelta

from fastapi import Response
from jose import jwt
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import RefreshToken, User, utcnow
from app.utils.logger import setup_logger
from app.utils.security import generate_token, hash_token

settings = get_settings()
logger = setup_logger(__name__)

# How long a redeemed refresh token still works. Browser tabs share one cookie,
# so two that wake up together both send it.
REUSE_GRACE = timedelta(seconds=30)


class RefreshTokenError(Exception):
    """Raised when a refresh token is missing, unknown, expired, or reused."""


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------


def create_access_token(user: User) -> str:
    """
    Create a short-lived JWT access token for a user.

    The token lifetime comes from ACCESS_TOKEN_EXPIRE_MINUTES. Claims are
    ``sub`` (the user's email), ``role``, and ``exp``.

    Args:
        user: The authenticated user the token is for.

    Returns:
        Encoded JWT access token as a string.

    Example:
        >>> token = create_access_token(user)
        >>> # Returns: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
    """
    expire = datetime.now(UTC) + timedelta(
        minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    to_encode = {"sub": user.email, "role": user.role, "exp": expire}
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


# ---------------------------------------------------------------------------
# Refresh tokens
# ---------------------------------------------------------------------------


async def issue_refresh_token(db: AsyncSession, user: User) -> str:
    """
    Issue a new refresh token for a user and store its hash.

    The user's expired tokens are deleted on the way. Revoked ones that haven't
    expired stay, since they are how a reused cookie is noticed.

    Args:
        db: Database session. The caller commits.
        user: The user the token belongs to.

    Returns:
        The plain text refresh token, which is the only copy. Put it in the
        refresh cookie and discard it.
    """
    # Skips locked rows: waiting could deadlock with revoke_user_refresh_tokens.
    expired = (
        select(RefreshToken.id)
        .where(RefreshToken.user_id == user.id, RefreshToken.expires_at <= utcnow())
        .with_for_update(skip_locked=True)
    )
    await db.execute(
        delete(RefreshToken).where(RefreshToken.id.in_(expired)),
        execution_options={"synchronize_session": False},
    )
    token = generate_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_token(token),
            expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
    )
    return token


async def rotate_refresh_token(
    db: AsyncSession, token: str | None
) -> tuple[User, str | None]:
    """
    Redeem a refresh token and issue its replacement.

    The presented token is revoked and a fresh one is issued in the same
    transaction. A token that is unknown or expired is rejected. So is one that
    was redeemed before, and every refresh token for that user goes with it,
    since that means the cookie leaked. Except moments after it was redeemed:
    then it is another tab that sent the same cookie. That tab gets no new
    token, because the cookie they share already holds one, and whoever copied
    the cookie mustn't get a session of their own.

    Args:
        db: Database session. The caller commits.
        token: The plain text refresh token from the cookie, if any.

    Returns:
        A tuple of the owning user and the new plain text refresh token, or
        None in place of the token for a tab that came second.

    Raises:
        RefreshTokenError: If the token is missing, unknown, expired, reused,
            or belongs to an inactive user.
    """
    if not token:
        raise RefreshTokenError("No refresh token provided")

    result = await db.execute(
        select(RefreshToken)
        .filter(RefreshToken.token_hash == hash_token(token))
        .with_for_update()  # Or two at the same moment would both come first.
    )
    stored = result.scalar_one_or_none()
    if stored is None:
        raise RefreshTokenError("Unknown refresh token")

    if stored.revoked_at is not None and stored.revoked_at < utcnow() - REUSE_GRACE:
        # The token was already redeemed. Treat the whole family as burned.
        logger.warning(
            f"Reused refresh token for user {stored.user_id}; revoking all tokens"
        )
        await revoke_user_refresh_tokens(db, stored.user_id)
        await db.commit()
        raise RefreshTokenError("Refresh token has already been used")

    if stored.expires_at <= utcnow():
        raise RefreshTokenError("Refresh token has expired")

    result = await db.execute(select(User).filter(User.id == stored.user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise RefreshTokenError("Refresh token owner is not available")

    if stored.revoked_at is not None:
        return user, None
    stored.revoke()
    new_token = await issue_refresh_token(db, user)
    return user, new_token


async def revoke_refresh_token(db: AsyncSession, token: str | None) -> None:
    """
    Revoke a single refresh token, if it exists.

    Deleted rather than marked, because a marked one was redeemed and still
    works for REUSE_GRACE.

    One that was redeemed already means somebody else holds its replacement, so
    then every token of that user goes.

    Used on logout. A token that is missing or unknown is ignored, so logging
    out twice is harmless.

    Args:
        db: Database session. The caller commits.
        token: The plain text refresh token from the cookie, if any.
    """
    if not token:
        return

    result = await db.execute(
        delete(RefreshToken)
        .where(RefreshToken.token_hash == hash_token(token))
        .returning(RefreshToken.user_id, RefreshToken.revoked_at)
    )
    row = result.one_or_none()
    if row is not None and row.revoked_at is not None:
        await revoke_user_refresh_tokens(db, row.user_id)


async def revoke_user_refresh_tokens(db: AsyncSession, user_id: int) -> None:
    """
    Revoke every refresh token belonging to a user, by deleting them.

    Args:
        db: Database session. The caller commits.
        user_id: The user whose tokens should be revoked.
    """
    everything = delete(RefreshToken).where(RefreshToken.user_id == user_id)
    # Again until nothing is left: a refresh this had to wait for has added a
    # token that the same DELETE can't see.
    while (await db.execute(everything)).rowcount:
        pass


# ---------------------------------------------------------------------------
# Refresh cookie
# ---------------------------------------------------------------------------


def set_refresh_cookie(response: Response, token: str) -> None:
    """
    Write the refresh token to its httpOnly cookie.

    The cookie is scoped to the auth routes, so it is never sent with ordinary
    API calls. Secure, SameSite, and domain come from config: the default
    deployment serves the client and the API on one origin, where SameSite=Lax
    is enough.

    Args:
        response: The response to set the cookie on.
        token: The plain text refresh token.
    """
    response.set_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        value=token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=settings.REFRESH_COOKIE_SECURE,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
        domain=settings.REFRESH_COOKIE_DOMAIN,
        path=settings.REFRESH_COOKIE_PATH,
    )


def clear_refresh_cookie(response: Response) -> None:
    """
    Delete the refresh cookie.

    Args:
        response: The response to clear the cookie on.
    """
    response.delete_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        httponly=True,
        secure=settings.REFRESH_COOKIE_SECURE,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
        domain=settings.REFRESH_COOKIE_DOMAIN,
        path=settings.REFRESH_COOKIE_PATH,
    )
