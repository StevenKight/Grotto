"""
Two first saves at once: both look, neither finds a row, both insert.

Each test lets the first lookup find nothing although the row is already there.
"""

from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.progress import PreferencesService, WatchProgressService
from app.services.stream import FileId
from app.services.user_state import ListService, RatingService
from tests.conftest import PASSWORD


def miss_once(db, monkeypatch):
    """The next lookup on this session finds nothing."""
    real = db.scalar

    async def miss(*args, **kwargs):
        monkeypatch.setattr(db, "scalar", real)
        return None

    monkeypatch.setattr(db, "scalar", miss)


async def test_progress_that_loses_the_race_still_lands(db, monkeypatch):
    service, file_id = WatchProgressService(), FileId.parse("movie-603-7")
    first = await service.save(db, 1, file_id, position_s=100, duration_s=1000)
    await db.commit()

    miss_once(db, monkeypatch)
    row = await service.save(db, 1, file_id, position_s=950, duration_s=1000)
    await db.commit()

    assert (row.id, row.position_s, row.completed) == (first.id, 950, True)


async def test_preferences_that_lose_the_race_keep_both_settings(db, monkeypatch):
    await PreferencesService.set(db, 1, {"subtitle_size": "L"})
    await db.commit()

    miss_once(db, monkeypatch)
    row = await PreferencesService.set(db, 1, {"subtitle_bg": True})
    await db.commit()

    assert (row.subtitle_size, row.subtitle_bg) == ("L", True)


async def test_a_list_add_that_loses_the_race_keeps_the_first_date(db, monkeypatch):
    title = SimpleNamespace(
        namespace="movie", external_id=603, key=("movie", 603),
        title="The Matrix", year=1999, kind="movie",
    )
    first = await ListService().add(db, 1, title)
    await db.commit()
    added_at = first.added_at

    miss_once(db, monkeypatch)
    row = await ListService().add(db, 1, title)
    await db.commit()

    assert (row.id, row.added_at) == (first.id, added_at)


async def test_a_rating_that_loses_the_race_still_lands(db, monkeypatch):
    first = await RatingService().set(db, 1, ("movie", 603), 1)
    await db.commit()

    miss_once(db, monkeypatch)
    row = await RatingService().set(db, 1, ("movie", 603), 2)
    await db.commit()

    assert (row.id, row.value) == (first.id, 2)


async def test_a_sign_up_that_loses_the_race_is_refused(client, monkeypatch):
    account = {"email": "a@example.com", "username": "a", "password": PASSWORD}
    assert (await client.post("/api/auth/register", json=account)).status_code == 200

    real = AsyncSession.execute

    async def execute(self, statement, *args, **kwargs):
        if "WHERE users." in str(statement):
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        return await real(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute)
    response = await client.post("/api/auth/register", json=account)

    assert response.status_code == 400
    assert response.json()["detail"] == "Email or username already taken"
