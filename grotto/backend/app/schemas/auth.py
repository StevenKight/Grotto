"""
auth.py

Pydantic models for authentication and user management.

Handles JWT token responses, user registration, login requests, and user profile data.

Example:
    from auth import UserCreate, LoginRequest, UserResponse

    # User registration
    new_user = UserCreate(
        email="user@example.com",
        username="john_doe",
        password="secure_password"
    )

    # User login
    login_data = LoginRequest(email="user@example.com", password="secure_password")

    # User profile (returned from API)
    user = UserResponse(
        id=1,
        email="user@example.com",
        username="john_doe",
        is_active=True,
        email_verified=True,
        role="user",
        created_at=datetime.now(),
        updated_at=datetime.now()
    )
"""

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field

# Stored and looked up in lowercase, so capitals never make a second account.
Email = Annotated[EmailStr, AfterValidator(str.lower)]


class Token(BaseModel):
    access_token: str
    token_type: str


class TokenData(BaseModel):
    email: str | None = None


class UserCreate(BaseModel):
    email: Email
    username: str = Field(min_length=1)
    password: str = Field(min_length=8)


class LoginRequest(BaseModel):
    email: Email
    password: str


class MessageResponse(BaseModel):
    message: str


class UserResponse(BaseModel):
    id: int
    email: str
    username: str
    is_active: bool
    email_verified: bool
    role: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
