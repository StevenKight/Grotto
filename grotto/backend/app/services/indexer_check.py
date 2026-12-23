"""
indexer_check.py

Whether the indexers have a title, and the queue that finds out.

Prowlarr spaces the searches of one indexer seconds apart, so there is one
queue for the whole process and one search at a time. Those waiting take turns,
and each gets the title they have open first, then what they are searching for,
then what is on their screen.

Example:
    from app.services.indexer_check import checks

    states = await checks.ask([title], term="matrix", user_id=user.id)
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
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
# How long before trying again a title the searches couldn't settle: an anime
# can take eight of them.
UNSURE_SECONDS = 3600
# How long a search term's own search is good for.
TERM_SECONDS = 900
# The most other names an anime is searched under.
OTHER_NAMES = 3
SEARCH_TIMEOUT_SECONDS = 30
MIN_TERM_LENGTH = 2
# The most titles one user can have waiting, the one they have open included.
TITLES_PER_USER = 18


@dataclass
class _Job:
    """One search waiting its turn: for a title, or for a term."""

    title: Title | None
    term: str | None
    # When each user who wants it last asked, and last had it open.
    users: dict[int, float] = field(default_factory=dict)
    opened: dict[int, float] = field(default_factory=dict)
    place: int = 0
    running: bool = False

    def priority(self) -> tuple[int, int]:
        cutoff = time.monotonic() - ABANDONED_SECONDS
        if any(at > cutoff for at in self.opened.values()):
            return 0, self.place
        return (1 if self.term else 2), self.place

    def release(self, user_id: int) -> None:
        self.users.pop(user_id, None)
        self.opened.pop(user_id, None)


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
        # When each user last had a turn.
        self._served: dict[int, float] = {}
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
        self,
        titles: list[Title],
        term: str | None = None,
        opened: TitleKey | None = None,
        user_id: int = 0,
    ) -> dict[TitleKey, IndexerState]:
        """
        Each title's state, queueing a check of the ones nobody knows about.

        Args:
            titles: In the order they are on screen.
            term: What the viewer searched for, if these are its results.
            opened: The one whose page is open.
            user_id: Who is asking. A new term or open title replaces their old.
        """
        states = await self.states([title.key for title in titles])
        now = time.monotonic()
        term = (term or "").strip()
        folded = term.casefold()
        for key, job in self._jobs.items():
            old_open = opened and key != opened and user_id in job.opened
            old_term = (
                len(term) >= MIN_TERM_LENGTH and job.term and key != ("term", folded)
            )
            if old_open or old_term:
                job.release(user_id)
        queued = False
        for place, title in enumerate(titles):
            key = title.key
            if states[key] not in (IndexerState.UNKNOWN, IndexerState.CHECKING):
                continue
            if self._failed.get(key):
                continue
            job = self._jobs.setdefault(key, _Job(title, None))
            job.users[user_id], job.place = now, place
            if key == opened:
                job.opened[user_id] = now
            states[key] = IndexerState.CHECKING
            queued = True

        if (
            queued
            and len(term) >= MIN_TERM_LENGTH
            and not self._searched.get(folded)
        ):
            job = self._jobs.setdefault(("term", folded), _Job(None, term))
            job.users[user_id] = now

        # Over their share, the open one and the latest asked for are kept.
        theirs = sorted(
            (j for j in self._jobs.values() if j.title and user_id in j.users),
            key=lambda j: (user_id not in j.opened, -j.users[user_id], j.place),
        )
        for job in theirs[TITLES_PER_USER:]:
            job.release(user_id)
        self._drop_abandoned()

        if self._jobs and (self.worker is None or self.worker.done()):
            self.worker = asyncio.create_task(self._work())
        return states

    def _drop_abandoned(self) -> None:
        cutoff = time.monotonic() - ABANDONED_SECONDS
        for job in self._jobs.values():
            for user_id, at in list(job.users.items()):
                if at <= cutoff:
                    job.release(user_id)
        self._jobs = {
            key: job for key, job in self._jobs.items() if job.running or job.users
        }

    def _turn(self, job: _Job) -> tuple:
        """Whoever has waited longest goes first, with their most wanted."""
        return min(self._served.get(u, 0.0) for u in job.users), job.priority()

    async def _work(self) -> None:
        while True:
            self._drop_abandoned()
            if not self._jobs:
                return
            key, job = min(self._jobs.items(), key=lambda item: self._turn(item[1]))
            self._served |= dict.fromkeys(job.users, time.monotonic())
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

        found = await _look_for(title, title.title, categories)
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
                answer = await _look_for(known_as, name, categories)
                if answer is not False:
                    found = answer
                if found:
                    break

        if found is None:
            logger.info(f"'{title.title}' is too common a name to say it isn't there")
            self._failed.set(title.key, True, UNSURE_SECONDS)
            return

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


async def _look_for(title: Title, name: str, categories: list[int]) -> bool | None:
    """
    Whether searching one of its names turns a title up. None if it can't say.

    After a full page, a show's "S01" search can only prove it is there: many
    releases don't say "S01".
    """
    releases, full = await _search(name, categories)
    if _names_it(title, releases):
        return True
    # A full page may have left it out, so ask again for less.
    narrower = "S01" if title.is_series else title.year
    if full and narrower:
        releases, full = await _search(f"{name} {narrower}", categories)
        if _names_it(title, releases):
            return True
        full = full or title.is_series
    return None if full else False


async def _search(term: str, categories: list[int]) -> tuple[list[ReleaseName], bool]:
    """
    One indexer search, noting every known title among what comes back, and
    whether an indexer gave as many releases as it was allowed.
    """
    # Release names have no punctuation, and some indexers read it as syntax.
    term = " ".join(re.sub(r"[^\w\s']", " ", term).split())
    releases = await asyncio.to_thread(
        lambda: ProwlarrClient(timeout=SEARCH_TIMEOUT_SECONDS).search(
            term, categories, RELEASE_LIMIT
        )
    )
    names = [name for release in releases if (name := release_name(release))]
    await known_titles.note_releases(names)
    per_indexer = Counter(release.get("indexerId") for release in releases)
    return names, any(count >= RELEASE_LIMIT for count in per_indexer.values())


# One for the process.
checks = CheckQueue()
