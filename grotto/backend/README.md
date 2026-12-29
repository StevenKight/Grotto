# Grotto — Backend

The API for Grotto, built with FastAPI and PostgreSQL. To run the whole stack instead, see the [root README](../../README.md).

## Setup

You need Python 3.13, a running PostgreSQL 17, and `ffmpeg` (with `ffprobe`) for playback.

Run every command here from `grotto/backend`:

```bash
python3.13 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
```

Then edit `.env`, which explains each setting. The `DB_*` settings must name a database that already exists. Never commit this file.

## Run

```bash
alembic upgrade head
uvicorn app.main:app --reload
```

The app does not create or change tables itself, so run the first command before the first start and after every update. In Docker, the container does this when it starts.

The API is at `http://localhost:8000`, with interactive docs at `/api/docs` and `/api/redoc`. Each start also rewrites `openapi.yaml`, which the client's API code is generated from.

## Accounts

```bash
python manage.py createsuperuser  # Make an admin
python manage.py set-password     # Set a new password for somebody who forgot theirs
```

## Test

```bash
python -m pytest -q
python -m ruff check .
```

The migration tests are skipped unless `MIGRATION_TEST_DATABASE_URL` names a throwaway PostgreSQL database, such as `postgresql://user@localhost/grotto_test`. Its name must end in `_test`, because **everything in it is deleted**.

## Database migrations

After changing `app/db/models.py`, write a migration and read it through before applying it:

```bash
alembic revision --autogenerate -m "what changed"
alembic upgrade head
```

`alembic current` shows the database's version, `alembic history` lists them all, and `alembic downgrade -1` undoes the last one, which can delete data.
