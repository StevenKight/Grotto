"""
turns.py

Turns at slow work, so one user can't fill the queue everybody waits in.
"""

import asyncio
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from fastapi import HTTPException, Request

_turns: WeakValueDictionary[tuple[str, int], asyncio.Semaphore] = WeakValueDictionary()


@asynccontextmanager
async def in_turn(request: Request, work: str, user_id: int):
    """Wait to be one of this user's three at this work, and give up if they left."""
    async with _turns.setdefault((work, user_id), asyncio.Semaphore(3)):
        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail="The browser has left")
        yield
