"""
models.py

SQLAlchemy database models for user authentication and account management.

Defines the User model with password hashing, email verification, and password
reset functionality using bcrypt for secure password storage, plus the
RefreshToken model backing rotating refresh tokens.

Example:
    from app.db.models import User
    from app.db.database import get_db

    # Create a new user
    user = User(email="user@example.com", username="johndoe")
    user.set_password("secure_password")
    db.add(user)
    await db.commit()

    # Verify password
    if user.verify_password("attempted_password"):
        print("Password is correct")

    # Generate password reset token (returns the token to email out)
    token = user.generate_reset_token()
    await db.commit()
"""

from datetime import UTC, datetime, timedelta

from passlib.context import CryptContext
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.sql import func

from app.utils.security import generate_token, hash_token, tokens_match

from .database import Base

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Roles the API enforces. "admin" may remove titles and delete files.
ROLE_ADMIN = "admin"
ROLE_USER = "user"


def utcnow() -> datetime:
    """
    Current UTC time as a naive datetime.

    The DateTime columns in this module are timezone-naive (they match
    ``func.now()`` on Postgres and SQLite), so every value written to them
    goes through here to keep comparisons consistent.
    """
    return datetime.now(UTC).replace(tzinfo=None)


class User(Base):
    """
    User model for authentication and account management.

    Stores user credentials, profile information, and account status.
    Passwords are hashed using bcrypt. Includes methods for password
    verification, password reset token generation, and account management.

    Attributes:
        id: Primary key, auto-incrementing user ID.
        email: Unique email address for user login and communication.
        username: Unique username for user identification.
        hashed_password: Bcrypt-hashed password (never store plain text).
        role: User role for permissions ("user", "admin", "moderator").
        is_superuser: Flag for superuser/root access.
        is_active: Whether account is active and can log in.
        email_verified: Whether email address has been verified.
        created_at: Timestamp of account creation.
        updated_at: Timestamp of last account update (auto-updated).
        reset_token_hash: SHA-256 digest of the current password reset token
            (nullable). The token itself is never stored.
        reset_token_expires_at: When the current reset token stops working.
    """

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False)
    username = Column(String, unique=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    role = Column(String, default=ROLE_USER)  # Roles: "user", "admin"
    is_superuser = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    email_verified = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())
    reset_token_hash = Column(String, unique=True, nullable=True)
    reset_token_expires_at = Column(DateTime, nullable=True)

    @property
    def is_admin(self) -> bool:
        """True when this account may use admin-only routes."""
        return self.role == ROLE_ADMIN

    def verify_password(self, password: str) -> bool:
        """
        Check if a plain password matches the hashed password.

        Args:
            password: Plain text password to verify.

        Returns:
            True if password matches, False otherwise.

        Example:
            >>> if user.verify_password("user_input"):
            >>>     # Password is correct
        """
        return pwd_context.verify(password, self.hashed_password)

    def set_password(self, password: str):
        """
        Hash and store a password securely.

        Uses bcrypt to hash the password before storing. Never stores
        plain text passwords.

        Args:
            password: Plain text password to hash and store.

        Example:
            >>> user.set_password("new_secure_password")
            >>> db.commit()
        """
        self.hashed_password = pwd_context.hash(password)

    def generate_reset_token(self, expires_in_minutes: int) -> str:
        """
        Generate a secure password reset token.

        Creates a URL-safe random token for password reset links. Only the
        token's hash and expiry are stored, so the plain token returned here
        is the only copy: email it to the user and discard it.

        Args:
            expires_in_minutes: How long the token stays valid.

        Returns:
            The plain text reset token to send to the user.

        Example:
            >>> token = user.generate_reset_token(60)
            >>> db.commit()
            >>> send_email(user.email, f"Reset link: /reset?token={token}")
        """
        token = generate_token()
        self.reset_token_hash = hash_token(token)
        self.reset_token_expires_at = utcnow() + timedelta(minutes=expires_in_minutes)
        return token

    def reset_token_is_valid(self, token: str) -> bool:
        """
        Check a presented password reset token against the stored hash.

        Args:
            token: The plain text token presented by the client.

        Returns:
            True if the token matches and has not expired, False otherwise.
        """
        if not self.reset_token_hash or not self.reset_token_expires_at:
            return False
        if self.reset_token_expires_at <= utcnow():
            return False
        return tokens_match(token, self.reset_token_hash)

    def clear_reset_token(self):
        """
        Clear password reset token after use.

        Should be called after successful password reset to invalidate
        the token and prevent reuse.

        Example:
            >>> user.set_password("new_password")
            >>> user.clear_reset_token()
            >>> db.commit()
        """
        self.reset_token_hash = None
        self.reset_token_expires_at = None


class RefreshToken(Base):
    """
    A single issued refresh token.

    Refresh tokens are opaque random strings stored only as a hash. They live
    in an httpOnly cookie and are rotated on every use: redeeming one revokes
    it and issues a replacement. A token that is presented after it was
    already revoked means the cookie leaked, so the whole family of tokens for
    that user is revoked.

    Attributes:
        id: Primary key.
        user_id: Owner of the token.
        token_hash: SHA-256 digest of the token. The token is never stored.
        expires_at: When the token stops being redeemable.
        created_at: When the token was issued.
        revoked_at: When the token was revoked, or None while it is live.
    """

    __tablename__ = "refresh_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash = Column(String, unique=True, nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    revoked_at = Column(DateTime, nullable=True)

    @property
    def is_active(self) -> bool:
        """True when the token has neither been revoked nor expired."""
        return self.revoked_at is None and self.expires_at > utcnow()

    def revoke(self):
        """Mark the token as revoked so it can never be redeemed again."""
        if self.revoked_at is None:
            self.revoked_at = utcnow()
