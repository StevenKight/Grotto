import asyncio
import subprocess

import typer
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import AsyncSessionLocal
from app.db.models import User
from app.schemas.auth import UserCreate
from app.services.auth import revoke_user_refresh_tokens

app = typer.Typer()
settings = get_settings()


@app.command()
def run():
    """Run the FastAPI application."""
    typer.echo("Starting FastAPI app...")
    subprocess.run(
        ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
    )


@app.command()
def makemigrations(message: str = "Auto migration"):
    """Generate a new Alembic migration."""
    typer.echo(f"Generating migration: {message}")
    subprocess.run(["alembic", "revision", "--autogenerate", "-m", message])


@app.command()
def migrate():
    """Apply all pending Alembic migrations."""
    typer.echo("Applying migrations...")
    subprocess.run(["alembic", "upgrade", "head"])


@app.command()
def downgrade(revision: str = "-1"):
    """Rollback the last Alembic migration (default: one step)."""
    typer.echo(f"Rolling back to {revision}...")
    subprocess.run(["alembic", "downgrade", revision])


@app.command()
def db_status():
    """Show current database migration status."""
    typer.echo("Checking Alembic migration status...")
    subprocess.run(["alembic", "current"])


async def _create_superuser_async(email: str, username: str, password: str) -> bool:
    """Create a superuser. False if the email or username is taken."""
    async with AsyncSessionLocal() as session:
        async with session.begin():
            stmt = select(User).where(
                (User.email == email) | (User.username == username)
            )
            result = await session.execute(stmt)
            existing_user = result.scalar_one_or_none()

            if existing_user:
                if existing_user.email == email:
                    typer.secho(
                        f"Error: User with email '{email}' already exists.",
                        fg=typer.colors.RED,
                        err=True,
                    )
                    return False
                if existing_user.username == username:
                    typer.secho(
                        f"Error: User with username '{username}' already exists.",
                        fg=typer.colors.RED,
                        err=True,
                    )
                    return False

            new_user = User(
                email=email,
                username=username,
                is_superuser=True,
                role="admin",
                is_active=True,
                email_verified=True,  # Superusers created via CLI can be considered verified
            )
            new_user.set_password(password)
            session.add(new_user)
    return True


@app.command()
def createsuperuser(
    email: str = typer.Option(
        ..., prompt=True, help="The email address for the superuser."
    ),
    username: str = typer.Option(
        ..., prompt=True, help="The username for the superuser."
    ),
    password: str = typer.Option(
        ...,
        prompt=True,
        hide_input=True,
        confirmation_prompt=True,
        help="The password for the superuser.",
    ),
):
    """Creates a new superuser with admin privileges."""
    try:
        user = UserCreate(email=email, username=username, password=password)
    except ValidationError as e:
        # Field and message only: printing the error itself would show the password.
        raise typer.BadParameter(
            "; ".join(f"{error['loc'][0]}: {error['msg']}" for error in e.errors())
        ) from None

    typer.echo("Creating superuser...")
    try:
        created = asyncio.run(
            _create_superuser_async(user.email, user.username, user.password)
        )
    except Exception as e:
        typer.secho(
            f"An error occurred during superuser creation: {e}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1) from None
    if not created:
        raise typer.Exit(1)
    typer.secho(
        f"Superuser '{user.username}' created successfully with email '{user.email}'.",
        fg=typer.colors.GREEN,
    )


async def _set_password(db: AsyncSession, email: str, password: str) -> bool:
    """Set a password and end every session it had. False if nobody has the email."""
    # Locked, so that a sign-in under way finishes first and is ended as well.
    user = await db.scalar(
        select(User).where(User.email == email.lower()).with_for_update(key_share=True)
    )
    if user is None:
        return False
    user.set_password(password)
    await revoke_user_refresh_tokens(db, user.id)
    await db.commit()
    return True


@app.command()
def set_password(
    email: str = typer.Option(..., prompt=True, help="Whose password to set."),
    password: str = typer.Option(
        ...,
        prompt=True,
        hide_input=True,
        confirmation_prompt=True,
        help="The new password.",
    ),
):
    """Set the password of somebody who forgot theirs."""
    if len(password) < 8:  # The sign-in page takes nothing shorter.
        raise typer.BadParameter("Use at least 8 characters.")

    async def _run() -> bool:
        async with AsyncSessionLocal() as db:
            return await _set_password(db, email, password)

    if not asyncio.run(_run()):
        typer.secho(f"Error: No user with email '{email}'.", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.secho(f"Password set for '{email}'.", fg=typer.colors.GREEN)


if __name__ == "__main__":
    app()
