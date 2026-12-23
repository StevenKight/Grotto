"""
indexer_check.py

Whether the indexers have a title, and the queue that finds out.

Prowlarr spaces the searches of one indexer seconds apart, so there is one
queue for the whole process and one search at a time: a title somebody has
open first, then what they are searching for, then what is on their screen.

Example:
    from app.services.indexer_check import checks

    states = await checks.ask([title], term="matrix")
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from app.db.models import KIND_ANIME, utcnow
from app.schemas.titles import IndexerState
from app.services import known_titles
from app.services.library import Title, TitleKey, _KeyedCache, is_release_of
from app.services.popular import popular_so_far
from app.services.prowlarr import (
    CATEGORY_ANIME,
    CATEGORY_MOVIES,
    CATEGORY_TV,
    PROWLARR_ERRORS,
    RELEASE_LIMIT,
    ProwlarrClient,
    ReleaseName,
    normal_name,
    release_name,
)
from app.services.shoko import ShokoClient, ShokoError
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long each answer is believed.
SEEN_FOR = timedelta(hours=24)
MISSING_FOR = timedelta(hours=6)
# How long a title stays queued after anybody last asked about it.
ABANDONED_SECONDS = 10
# How soon to try again after Prowlarr or Shoko couldn't be asked.
FAILED_SECONDS = 60
# How long a search term's own search is good for.
TERM_SECONDS = 900
# The most other names an anime is searched under.
OTHER_NAMES = 3
SEARCH_TIMEOUT_SECONDS = 30
MIN_TERM_LENGTH = 2


@dataclass
class _Job:
    """One search waiting its turn: for a title, or for a term."""

    title: Title | None
    term: str | None
    asked: float = 0.0
    opened: float = 0.0
    place: int = 0
    running: bool = False

    def priority(self) -> tuple[int, int]:
        if time.monotonic() - self.opened < ABANDONED_SECONDS:
            return 0, self.place
        return (1 if self.term else 2), self.place


class CheckQueue:
    """The queue, and what this process has learned."""

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self._jobs: dict[object, _Job] = {}
        # (seen, missing) by title, for when the table can't be written.
        self._marks = _KeyedCache()
        self._failed = _KeyedCache()
        self._searched = _KeyedCache()
        self.worker: asyncio.Task | None = None

    async def states(self, keys: list[TitleKey]) -> dict[TitleKey, IndexerState]:
        """Where each title stands, without asking anything of the indexers."""
        dates = await known_titles.dates(keys)
        popular = {title.key for title in popular_so_far()}
        self._drop_abandoned()
        now = utcnow()
        states = {}
        for key in keys:
            seen, missing = _latest(dates.get(key), self._marks.get(key))
            seen = seen if seen and now - seen < SEEN_FOR else None
            missing = missing if missing and now - missing < MISSING_FOR else None
            if key in popular or (seen and (not missing or seen >= missing)):
                states[key] = IndexerState.AVAILABLE
            elif missing:
                states[key] = IndexerState.NOT_FOUND
            elif key in self._jobs:
                states[key] = IndexerState.CHECKING
            else:
                states[key] = IndexerState.UNKNOWN
        return states

    async def ask(
        self, titles: list[Title], term: str | None = None, opened: TitleKey | None = None
    ) -> dict[TitleKey, IndexerState]:
        """
        Each title's state, queueing a check of the ones nobody knows about.

        Args:
            titles: In the order they are on screen.
            term: What the viewer searched for, if these are its results.
            opened: The one whose page is open.
        """
        states = await self.states([title.key for title in titles])
        now = time.monotonic()
        queued = False
        for place, title in enumerate(titles):
            key = title.key
            if states[key] not in (IndexerState.UNKNOWN, IndexerState.CHECKING):
                continue
            if self._failed.get(key):
                continue
            job = self._jobs.setdefault(key, _Job(title, None))
            job.asked, job.place = now, place
            if key == opened:
                job.opened = now
            states[key] = IndexerState.CHECKING
            queued = True

        term = (term or "").strip()
        folded = term.casefold()
        if (
            queued
            and len(term) >= MIN_TERM_LENGTH
            and not self._searched.get(folded)
        ):
            self._jobs.setdefault(("term", folded), _Job(None, term)).asked = now

        if self._jobs and (self.worker is None or self.worker.done()):
            self.worker = asyncio.create_task(self._work())
        return states

    def _drop_abandoned(self) -> None:
        cutoff = time.monotonic() - ABANDONED_SECONDS
        self._jobs = {
            key: job for key, job in self._jobs.items() if job.running or job.asked > cutoff
        }

    async def _work(self) -> None:
        while True:
            self._drop_abandoned()
            if not self._jobs:
                return
            key, job = min(self._jobs.items(), key=lambda item: item[1].priority())
            job.running = True
            try:
                if job.title is None:
                    await self._search_term(job.term)
                else:
                    await self._check(job.title)
            except PROWLARR_ERRORS as e:
                # The rest would only fail the same way, one after another.
                logger.warning(f"Prowlarr couldn't be asked: {e}")
                for waiting in self._jobs:
                    self._failed.set(waiting, True, FAILED_SECONDS)
                self._jobs.clear()
            except Exception as e:
                logger.warning(f"'{job.term or job.title.title}' couldn't be checked: {e}")
                self._failed.set(key, True, FAILED_SECONDS)
            self._jobs.pop(key, None)

    async def _search_term(self, term: str) -> None:
        """Proves what is there, never what isn't: most results are never seen."""
        await _search(term, [CATEGORY_MOVIES, CATEGORY_TV])
        self._searched.set(term.casefold(), True, TERM_SECONDS)

    async def _check(self, title: Title) -> None:
        """The only thing that may say a title is not there."""
        # A term's search may have found it while it waited.
        state = (await self.states([title.key]))[title.key]
        if state is not IndexerState.CHECKING:
            return
        if title.is_series:
            categories = [CATEGORY_TV]
        elif title.kind == KIND_ANIME:
            categories = [CATEGORY_MOVIES, CATEGORY_ANIME]
        else:
            categories = [CATEGORY_MOVIES]

        found = _names_it(title, await _search(title.title, categories))
        if not found and title.kind == KIND_ANIME:
            try:
                names = await asyncio.to_thread(ShokoClient().anime_titles, title.title)
            except ShokoError as e:
                logger.warning(f"'{title.title}' couldn't be searched under other names: {e}")
                self._failed.set(title.key, True, FAILED_SECONDS)
                return
            names = [n for n in names if normal_name(n) != normal_name(title.title)]
            known_as = replace(title, aliases=[*title.aliases, *names])
            for name in names[:OTHER_NAMES]:
                found = _names_it(known_as, await _search(name, categories))
                if found:
                    break

        now = utcnow()
        seen, missing = _latest(self._marks.get(title.key))
        mark = (now, missing) if found else (seen, now)
        self._marks.set(title.key, mark, SEEN_FOR.total_seconds())
        await known_titles.mark(title.key, seen=found, at=now)


def _latest(*marks: tuple | None) -> tuple[datetime | None, datetime | None]:
    """The newer of each date among (seen, missing) pairs."""
    return tuple(
        max((mark[i] for mark in marks if mark and mark[i]), default=None) for i in (0, 1)
    )


def _names_it(title: Title, releases: list[ReleaseName]) -> bool:
    return any(is_release_of(title, release) for release in releases)


async def _search(term: str, categories: list[int]) -> list[ReleaseName]:
    """One indexer search, noting every known title among what comes back."""
    # Release names have no punctuation, and some indexers read it as syntax.
    term = " ".join(re.sub(r"[^\w\s']", " ", term).split())
    releases = await asyncio.to_thread(
        lambda: ProwlarrClient(timeout=SEARCH_TIMEOUT_SECONDS).search(
            term, categories, RELEASE_LIMIT
        )
    )
    names = [name for release in releases if (name := release_name(release))]
    await known_titles.note_releases(names)
    return names


# One for the process.
checks = CheckQueue()
