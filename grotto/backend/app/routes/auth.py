"""
auth.py

Routes for user authentication and account management.

Endpoints:
    POST /auth/register             - Register a new user account
    POST /auth/login                - Authenticate user, get an access token and refresh cookie
    POST /auth/refresh              - Exchange the refresh cookie for a new access token
    POST /auth/logout               - Revoke the refresh token and clear the cookie
    GET /auth/me                    - Get current authenticated user's profile

Security:
    Access tokens are 15-minute JWTs sent as a Bearer token. The 30-day
    refresh token lives in an httpOnly cookie scoped to these routes and
    rotates on every use. Login and register are rate limited per client IP.
    A forgotten password is set with `python manage.py set-password`.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.db.models import ROLE_ADMIN, ROLE_USER, User
from app.schemas.auth import (
    LoginRequest,
    MessageResponse,
    Token,
    TokenData,
    UserCreate,
    UserResponse,
)
from app.services.auth import (
    RefreshTokenError,
    clear_refresh_cookie,
    create_access_token,
    issue_refresh_token,
    revoke_refresh_token,
    rotate_refresh_token,
    set_refresh_cookie,
)
from app.services.rate_limit import login_rate_limit, register_rate_limit
from app.utils.logger import setup_logger

settings = get_settings()
logger = setup_logger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------


async def get_current_user(
    token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_db)
):
    """
    Dependency to extract and validate the current authenticated user from JWT token.

    Args:
        token: JWT bearer token from Authorization header.
        db: Database session.

    Returns:
        User object if token is valid.

    Raises:
        HTTPException: 401 Unauthorized if token is invalid, expired, or user not found.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        email: str = payload.get("sub")
        if email is None:
            raise credentials_exception
        token_data = TokenData(email=email)
    except JWTError:
        raise credentials_exception

    result = await db.execute(select(User).filter(User.email == token_data.email))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise credentials_exception
    # Give the connection back: what comes next may wait on another service for
    # a minute, and there are only so many to go round.
    await db.commit()
    return user


# ---------------------------------------------------------------------------
# User Registration and Login
# ---------------------------------------------------------------------------


@router.post(
    "/register", response_model=UserResponse, dependencies=[Depends(register_rate_limit)]
)
async def register(user_data: UserCreate, db: AsyncSession = Depends(get_db)):
    """
    Register a new user account.

    The first account created on a fresh server becomes an admin; every
    account after that is a regular user, and is refused while SIGNUP_OPEN is
    off.

    Args:
        user_data: UserCreate schema with email, username, and password.
        db: Database session.

    Returns:
        UserResponse with the created user's details.

    Raises:
        HTTPException: 400 Bad Request if email or username already exists,
            403 Forbidden if sign-up is closed.
    """
    # The first account to exist owns the server.
    result = await db.execute(select(func.count()).select_from(User))
    is_first_user = result.scalar_one() == 0

    # Before the checks below, which would tell a stranger who has an account.
    if not settings.SIGNUP_OPEN and not is_first_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sign-up is closed. Ask whoever runs this server for an account.",
        )

    # Check if user exists
    result = await db.execute(select(User).filter(User.email == user_data.email))
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
        )

    result = await db.execute(select(User).filter(User.username == user_data.username))
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Username already taken"
        )

    user = User(
        email=user_data.email,
        username=user_data.username,
        role=ROLE_ADMIN if is_first_user else ROLE_USER,
    )
    user.set_password(user_data.password)

    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # Another sign-up took the email or name since the checks above.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email or username already taken",
        ) from None
    await db.refresh(user)

    if is_first_user:
        logger.info(f"First account registered; {user.email} is an admin")

    return user


@router.post("/login", response_model=Token, dependencies=[Depends(login_rate_limit)])
async def login(
    login_data: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Authenticate user with email and password.

    Returns a short-lived access token and sets the rotating refresh token in
    an httpOnly cookie, so a long sitting (a whole movie) never logs the user
    out.

    Args:
        login_data: LoginRequest schema with email and password.
        response: Response the refresh cookie is set on.
        db: Database session.

    Returns:
        Token with access_token and token_type ("bearer").

    Raises:
        HTTPException: 401 Unauthorized if email/password combination is invalid.
    """
    # Locked, or the old password could still sign in while it is being changed.
    # key_share leaves refreshes free to run, which add rows that point here.
    result = await db.execute(
        select(User)
        .filter(User.email == login_data.email)
        .with_for_update(key_share=True)
    )
    user = result.scalar_one_or_none()

    if not user or not user.verify_password(login_data.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This account is disabled"
        )

    refresh_token = await issue_refresh_token(db, user)
    await db.commit()

    set_refresh_cookie(response, refresh_token)
    return {"access_token": create_access_token(user), "token_type": "bearer"}


@router.post("/refresh", response_model=Token)
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Exchange the refresh cookie for a new access token.

    The presented refresh token is revoked and replaced, so each cookie is
    good for exactly one refresh. Moments later it still gets another tab an
    access token, but no new cookie. After that, a used token is treated as a
    leak: every refresh token for that user is revoked and the client has to
    sign in again.

    Args:
        request: Request carrying the refresh cookie.
        response: Response the replacement cookie is set on.
        db: Database session.

    Returns:
        Token with a fresh access_token.

    Raises:
        HTTPException: 401 Unauthorized if the refresh token is missing,
            unknown, expired, or already used.
    """
    token = request.cookies.get(settings.REFRESH_COOKIE_NAME)

    try:
        user, new_token = await rotate_refresh_token(db, token)
    except RefreshTokenError as e:
        clear_refresh_cookie(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
            headers={"WWW-Authenticate": "Bearer"},
        )

    await db.commit()

    if new_token is not None:
        set_refresh_cookie(response, new_token)
    return {"access_token": create_access_token(user), "token_type": "bearer"}


@router.post("/logout", response_model=MessageResponse)
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Revoke the current refresh token and clear its cookie.

    Safe to call without a valid session: an unknown or missing cookie is
    ignored so signing out twice still succeeds.

    Args:
        request: Request carrying the refresh cookie.
        response: Response the cookie is cleared on.
        db: Database session.

    Returns:
        JSON message confirming the user is signed out.
    """
    await revoke_refresh_token(db, request.cookies.get(settings.REFRESH_COOKIE_NAME))
    await db.commit()

    clear_refresh_cookie(response)
    return {"message": "Signed out"}


# ---------------------------------------------------------------------------
# User Profile
# ---------------------------------------------------------------------------


@router.get("/me", response_model=UserResponse)
async def read_users_me(current_user: User = Depends(get_current_user)):
    """
    Get the current authenticated user's profile information.

    Requires valid JWT token in Authorization header.

    Args:
        current_user: Current authenticated user (injected via get_current_user).

    Returns:
        UserResponse with the authenticated user's details.

    Raises:
        HTTPException: 401 Unauthorized if no valid token provided.
    """
    return current_user
