"""
test_migrations.py

The move from `titles` rows to TMDB/TVDB ids, on a real Postgres. The rest of
the suite builds its tables from the models and never runs a migration.

Skipped unless MIGRATION_TEST_DATABASE_URL names a throwaway database, e.g.
postgresql://user@localhost/grotto_test. Everything in it is deleted, so its
name has to end in _test.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

URL = os.environ.get("MIGRATION_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not URL, reason="MIGRATION_TEST_DATABASE_URL is not set")

BEFORE = "d61e0f4c8b27"
AFTER = "e8b3f1a6c942"
DROPPED = "f3a7c2d95e18"

SEED = """
INSERT INTO users (id, email, username, hashed_password) VALUES (1, 'a@b.c', 'a', 'x');
INSERT INTO titles (id, tmdb_id, tmdb_namespace, kind, tvdb_id, title, year, genres) VALUES
    (1, 603, 'movie', 'movie', NULL, 'The Matrix', 1999, '[]'),
    (2, 1396, 'tv', 'show', 81189, 'Breaking Bad', 2008, '[]'),
    (3, 777, 'tv', 'show', NULL, 'No TVDB', 2020, '[]'),
    (4, 9999, 'tv', 'show', 81189, 'Breaking Bad again', 2008, '[]');
INSERT INTO episodes (id, title_id, season, number, has_file, status, synced_at) VALUES
    (1, 2, 1, 2, true, 'ready', now());
INSERT INTO media_files (id, title_id, episode_id, path, audio_tracks, subtitle_tracks) VALUES
    (1, 1, NULL, '/matrix-720.mkv', '[]', '[]'),
    (2, 1, NULL, '/matrix-1080.mkv', '[]', '[]'),
    (3, 2, 1, '/bb-s1e2.mkv', '[]', '[]');
INSERT INTO watch_progress
    (user_id, media_file_id, title_id, episode_id, position_s, completed, updated_at) VALUES
    (1, 1, 1, NULL, 100, false, '2026-01-01'),
    (1, 2, 1, NULL, 200, false, '2026-02-01'),
    (1, 3, 2, 1, 300, false, '2026-01-01');
INSERT INTO list_items (user_id, title_id, added_at) VALUES
    (1, 1, '2026-01-01'), (1, 2, '2026-01-01'), (1, 3, '2026-01-01'), (1, 4, '2026-02-01');
INSERT INTO ratings (user_id, title_id, value, created_at, updated_at) VALUES
    (1, 1, 2, now(), now());
INSERT INTO requests (user_id, title_id, scope, seasons, episodes, status, attempts, created_at)
    VALUES (1, 2, 'title', '[]', '[]', 'sent', 1, now()),
           (1, 3, 'title', '[]', '[]', 'pending', 1, now());
"""


def alembic(*args: str, fails: bool = False) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=Path(__file__).parent.parent,
        env={
            **os.environ,
            "ENVIRONMENT": "testing",
            "TEST_DATABASE_URL": URL.replace("postgresql://", "postgresql+asyncpg://"),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode != 0) == fails, result.stderr
    return result.stderr


@pytest.fixture
def migrated():
    engine = create_engine(URL)
    assert engine.url.database.endswith("_test"), "refusing to wipe this database"
    with engine.begin() as db:
        db.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    alembic("upgrade", BEFORE)
    with engine.begin() as db:
        db.execute(text(SEED))
    log = alembic("upgrade", AFTER)

    def run(sql: str) -> list[tuple]:
        # Its own transaction, or an open one would block the next migration.
        with engine.begin() as db:
            result = db.execute(text(sql))
            return [tuple(row) for row in result] if result.returns_rows else []

    yield run, log
    engine.dispose()


def test_rows_are_rekeyed_and_duplicates_keep_the_newest(migrated):
    rows, log = migrated

    assert rows(
        "SELECT namespace, external_id, title, year, kind FROM list_items ORDER BY external_id"
    ) == [
        ("movie", 603, "The Matrix", 1999, "movie"),
        # Two TMDB entries for one show become one saved title.
        ("tv", 81189, "Breaking Bad again", 2008, "show"),
        ("tv", None, "No TVDB", 2020, "show"),
    ]
    assert rows(
        "SELECT namespace, external_id, season, episode, position_s "
        "FROM watch_progress ORDER BY namespace"
    ) == [("movie", 603, 0, 0, 200.0), ("tv", 81189, 1, 2, 300.0)]
    assert rows("SELECT external_id, season, episode FROM media_files ORDER BY id") == [
        (603, 0, 0),
        (603, 0, 0),
        (81189, 1, 2),
    ]
    assert rows("SELECT namespace, external_id, value FROM ratings") == [("movie", 603, 2)]
    assert rows("SELECT external_id, status FROM requests ORDER BY id") == [
        (81189, "sent"),
        (None, "cancelled"),
    ]
    assert "1 list_items row(s) for 'No TVDB'" in log


def test_the_old_tables_are_still_there_and_it_can_be_undone(migrated):
    rows, _ = migrated
    assert rows("SELECT count(*) FROM titles") == [(4,)]
    assert rows("SELECT count(*) FROM episodes") == [(1,)]


def test_downgrade(migrated):
    alembic("downgrade", BEFORE)
    alembic("upgrade", AFTER)


def test_the_old_tables_stay_while_a_row_depends_on_them(migrated):
    rows, _ = migrated
    error = alembic("upgrade", DROPPED, fails=True)
    assert "list_items: 1 row(s) for 'No TVDB'" in error
    assert "requests: 1 row(s) for 'No TVDB'" in error
    assert rows("SELECT count(*) FROM titles") == [(4,)]
    assert rows("SELECT version_num FROM alembic_version") == [(AFTER,)]


def test_dropping_keeps_everything_personal(migrated):
    rows, _ = migrated
    tables = ("list_items", "ratings", "requests", "watch_progress")
    for table in tables:
        rows(f"DELETE FROM {table} WHERE external_id IS NULL")
    before = [rows(f"SELECT count(*) FROM {table}") for table in tables]

    alembic("upgrade", DROPPED)

    assert [rows(f"SELECT count(*) FROM {table}") for table in tables] == before
    assert rows("SELECT external_id, season, episode FROM watch_progress ORDER BY season") == [
        (603, 0, 0),
        (81189, 1, 2),
    ]
    assert rows(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
        "AND table_name IN ('titles', 'title_availability', 'episodes')"
    ) == []


def test_the_migrations_end_at_the_models(migrated):
    rows, _ = migrated
    for table in ("list_items", "requests"):
        rows(f"DELETE FROM {table} WHERE external_id IS NULL")
    alembic("upgrade", "head")
    alembic("check")
    assert rows("SELECT count(*) FROM known_titles") == [(0,)]
    # `media_files` was only a cache, so this one can be undone.
    alembic("downgrade", DROPPED)
    alembic("upgrade", "head")


BEFORE_LOWERCASE = "b9d4f6a21c73"


def before_lowercasing(rows) -> None:
    for table in ("list_items", "requests"):
        rows(f"DELETE FROM {table} WHERE external_id IS NULL")
    alembic("upgrade", BEFORE_LOWERCASE)


def add_user(rows, user_id: int, email: str) -> None:
    rows(
        "INSERT INTO users (id, email, username, hashed_password) "
        f"VALUES ({user_id}, '{email}', 'user{user_id}', 'x')"
    )


def test_emails_become_lowercase(migrated):
    rows, _ = migrated
    before_lowercasing(rows)
    add_user(rows, 2, "Bob@X.com")
    alembic("upgrade", "head")
    assert rows("SELECT email FROM users ORDER BY id") == [("a@b.c",), ("bob@x.com",)]


def test_emails_that_differ_only_by_capitals_stop_the_upgrade(migrated):
    rows, _ = migrated
    before_lowercasing(rows)
    add_user(rows, 2, "Bob@x.com")
    add_user(rows, 3, "bob@x.com")

    error = alembic("upgrade", "head", fails=True)
    assert "id 2" in error and "Bob@x.com" in error
    assert "id 3" in error and "bob@x.com" in error
    assert rows("SELECT email FROM users ORDER BY id") == [
        ("a@b.c",),
        ("Bob@x.com",),
        ("bob@x.com",),
    ]
    assert rows("SELECT version_num FROM alembic_version") == [(BEFORE_LOWERCASE,)]

    rows("UPDATE users SET email = 'robert@x.com' WHERE id = 2")
    alembic("upgrade", "head")


def test_a_refusal_on_the_way_to_head_can_be_put_right(migrated):
    rows, _ = migrated
    rows("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    alembic("upgrade", BEFORE)
    rows(SEED)

    error = alembic("upgrade", "head", fails=True)
    assert "DELETE FROM <table> WHERE external_id IS NULL" in error
    for table in ("list_items", "requests"):
        rows(f"DELETE FROM {table} WHERE external_id IS NULL")
    alembic("upgrade", "head")
