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


def alembic(*args: str) -> str:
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
    assert result.returncode == 0, result.stderr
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

    with engine.connect() as db:
        yield lambda sql: [tuple(row) for row in db.execute(text(sql))], log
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
