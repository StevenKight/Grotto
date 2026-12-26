"""
requests.py

Turns "I want this" into an add on Sonarr or Radarr.

Requests are the differentiator: any title can be asked for in one click,
whether or not the server has ever heard of it. That makes this the one place
in Grotto that *writes* to Sonarr and Radarr on a normal user's behalf, so it
is also where the quota lives.

Two things happen on every request, in this order:

1. **The row is written first.** A `requests` row exists before anything is
   sent, which is what makes a failed dispatch recoverable and what makes rule
   3 of the availability order ("a request is pending but not yet sent ->
   requested") true for the moment in between.
2. **Dispatch is attempted inline.** The user pressed a button, so they get a
   real answer rather than an optimistic one. Anything that fails is left for
   the dispatch loop (see ``dispatch_pending``), which retries with backoff and
   gives up after REQUEST_MAX_ATTEMPTS.

Adds are by id, never by name: ``tvdb:<id>`` into Sonarr and ``tmdbId`` into
Radarr. A text search can add the wrong title with nobody there to notice.

Example:
    from app.services.requests import RequestService

    service = RequestService()
    result = await service.create(db, user, ("movie", 603))
    print(result.request.status, result.availability.status)
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    KIND_ANIME,
    NAMESPACE_MOVIE,
    REQUEST_AVAILABLE,
    REQUEST_CANCELLED,
    REQUEST_FAILED,
    REQUEST_MAX_ATTEMPTS,
    REQUEST_OPEN_STATUSES,
    REQUEST_PENDING,
    REQUEST_SENT,
    SCOPE_TITLE,
    Request,
    User,
    utcnow,
)
from app.services.availability import (
    AvailabilitySnapshot,
    AvailabilityStatus,
)
from app.services.library import (
    BACKEND_ERRORS,
    LibraryUnavailableError,
    ServerLibrary,
    Title,
    TitleKey,
    TitleNotFoundError,
    with_request,
)
from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient, SonarrError
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long to wait before retrying a failed dispatch, by attempt number.
# Doubling, starting at a minute: long enough for a restarting Sonarr to come
# back, short enough that nobody is left wondering.
RETRY_BACKOFF_MINUTES = (1, 5, 15)

# How long a request being sent is left alone before the retry loop takes it,
# which only happens if Grotto stopped half way.
SENDING_MINUTES = 5

# How long after a season search to look for what it missed one by one. Long
# enough for what it did find to be in Sonarr's queue.
EPISODE_SEARCH_MINUTES = 5

# The most of a request's episodes to search for one by one, which Sonarr takes a
# few seconds over each. The rest are still downloaded if a new release turns up.
EPISODE_SEARCH_LIMIT = 200

# What remaining_quota returns for an account the limit doesn't apply to.
# Negative rather than a large number, so "unlimited" can't be mistaken for a
# count by arithmetic that forgot to check.
UNLIMITED = -1


class RequestError(Exception):
    """Raised when a request can't be made at all."""


class RequestQuotaError(RequestError):
    """Raised when the user has no requests left today."""


@dataclass
class RequestResult:
    """A created request and where its title now stands."""

    request: Request
    title: Title
    availability: AvailabilityStatus


@dataclass
class BatchResult:
    """
    The outcome of a Request all.

    ``skipped`` is how many titles the quota didn't stretch to. The banner asks
    for everything on the list, and a list can be longer than a daily quota, so
    the honest answer is "I did these and not those" rather than refusing the
    lot.
    """

    created: list[RequestResult]
    skipped: int
    failed: int


class RequestService:
    """Creates requests, dispatches them, and retries the ones that failed."""

    def __init__(
        self,
        library: ServerLibrary | None = None,
        sonarr: SonarrClient | None = None,
        radarr: RadarrClient | None = None,
    ) -> None:
        self._library = library
        self._sonarr = sonarr
        self._radarr = radarr
        settings = get_settings()
        self.daily_limit = settings.REQUEST_DAILY_LIMIT
        self.sonarr_profile_id = settings.SONARR_QUALITY_PROFILE_ID
        self.sonarr_root_folder = settings.SONARR_ROOT_FOLDER
        self.sonarr_anime_root_folder = settings.SONARR_ANIME_ROOT_FOLDER
        self.radarr_profile_id = settings.RADARR_QUALITY_PROFILE_ID
        self.radarr_root_folder = settings.RADARR_ROOT_FOLDER

    @property
    def library(self) -> ServerLibrary:
        if self._library is None:
            self._library = ServerLibrary()
        return self._library

    @property
    def sonarr(self) -> SonarrClient:
        if self._sonarr is None:
            self._sonarr = SonarrClient()
        return self._sonarr

    @property
    def radarr(self) -> RadarrClient:
        if self._radarr is None:
            self._radarr = RadarrClient()
        return self._radarr

    # ------------------------------------------------------------------
    # Creating
    # ------------------------------------------------------------------

    async def create(
        self,
        db: AsyncSession,
        user: User,
        key: TitleKey,
        *,
        scope: str = SCOPE_TITLE,
        episodes: list[tuple[int, int]] | None = None,
    ) -> RequestResult:
        """
        Ask the server for a title or a set of episodes.

        Raises:
            TitleNotFoundError: There is no such title.
            LibraryUnavailableError: Sonarr/Radarr couldn't be asked about it.
            RequestQuotaError: The user is out of requests for today.
        """
        title = await self.library.title(key)
        before = (await self.library.snapshot()).availability(key)

        # One at a time per user, or several at once would all pass the count.
        await db.execute(select(User.id).where(User.id == user.id).with_for_update())
        if not await self.has_quota(db, user):
            raise RequestQuotaError(
                f"You've used your {self.daily_limit} requests for today. "
                "Try again tomorrow."
            )

        request = Request(
            user_id=user.id,
            namespace=title.namespace,
            external_id=title.external_id,
            title=title.title,
            year=title.year,
            kind=title.kind,
            scope=scope,
            episodes=[[s, n] for s, n in (episodes or [])],
            status=REQUEST_PENDING,
            attempts=0,
            next_attempt_at=utcnow() + timedelta(minutes=SENDING_MINUTES),
        )
        db.add(request)
        # Counted from here on, and no connection held while it is sent.
        await db.commit()

        await self.dispatch(db, request)
        return RequestResult(
            request=request,
            title=title,
            availability=with_request(before, request.status).status,
        )

    async def create_batch(
        self, db: AsyncSession, user: User, wanted: list[TitleKey]
    ) -> BatchResult:
        """
        Request several titles at once, which is the My list banner.

        Stops at the quota rather than failing the whole batch, and skips
        anything that can't be requested at all instead of taking the batch
        down with it.
        """
        created: list[RequestResult] = []
        failed = 0

        for position, key in enumerate(wanted):
            try:
                created.append(await self.create(db, user, key))
            except RequestQuotaError:
                # Out of quota, so every title from here on would say the
                # same. Stop asking and report the rest as skipped.
                return BatchResult(
                    created=created, skipped=len(wanted) - position, failed=failed
                )
            except (LibraryUnavailableError, TitleNotFoundError):
                failed += 1

        return BatchResult(created=created, skipped=0, failed=failed)

    # ------------------------------------------------------------------
    # Quota
    # ------------------------------------------------------------------

    async def has_quota(self, db: AsyncSession, user: User) -> bool:
        """
        Whether the user may make one more request today.

        Admins are exempt: they are the ones who would be clearing the disk,
        and the quota exists so that one ordinary account can't fill it.
        """
        remaining = await self.remaining_quota(db, user)
        return remaining == UNLIMITED or remaining > 0

    async def remaining_quota(self, db: AsyncSession, user: User) -> int:
        """
        How many requests the user has left today, or UNLIMITED.

        "Today" is the last 24 hours rather than a calendar day, so the limit
        can't be doubled by asking at ten to midnight.
        """
        if user.is_admin:
            return UNLIMITED

        since = utcnow() - timedelta(days=1)
        used = await db.scalar(
            select(func.count(Request.id)).where(
                Request.user_id == user.id, Request.created_at >= since
            )
        )
        return max(0, self.daily_limit - (used or 0))

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    async def dispatch(self, db: AsyncSession, request: Request) -> bool:
        """
        Try to send one request to Sonarr or Radarr.

        Returns whether it went through. A failure is recorded on the row with
        a backoff time rather than raised: the user's request still stands, and
        the dispatch loop will come back to it.

        Commits the outcome, so that sending the next one holds no connection.

        The library now holds a title the cached copy of it doesn't, so callers
        invalidate that, once however many they send.
        """
        request.attempts += 1

        try:
            searched_seasons = await asyncio.to_thread(self._send, request)
        except BACKEND_ERRORS as error:
            request.last_error = str(error)[:1000]
            if request.attempts >= REQUEST_MAX_ATTEMPTS:
                request.status = REQUEST_FAILED
                request.next_attempt_at = None
                logger.warning(
                    f"Request {request.id} for '{request.title}' failed after "
                    f"{request.attempts} attempts: {error}"
                )
            else:
                request.status = REQUEST_PENDING
                delay = RETRY_BACKOFF_MINUTES[
                    min(request.attempts - 1, len(RETRY_BACKOFF_MINUTES) - 1)
                ]
                request.next_attempt_at = utcnow() + timedelta(minutes=delay)
            await db.commit()
            return False

        request.status = REQUEST_SENT
        # Taken after sending, so a library copy read meanwhile counts as older.
        request.dispatched_at = utcnow()
        if searched_seasons:
            request.episode_search_at = utcnow() + timedelta(minutes=EPISODE_SEARCH_MINUTES)
        request.next_attempt_at = None
        request.last_error = None
        await db.commit()
        return True

    def _send(self, request: Request) -> bool:
        """
        The actual Sonarr/Radarr write. Synchronous: the clients are.

        Three shapes, which is the whole of what a request can mean:

        - A film is one add on Radarr.
        - A whole show is one add on Sonarr, monitoring everything.
        - A set of episodes monitors exactly those episodes and searches for
          them. The show is added first if it isn't there, with monitoring
          off, so requesting one episode doesn't quietly pull every season.

        Returns whether whole seasons were searched for, which can find nothing
        where a search for each episode would.
        """
        if request.namespace == NAMESPACE_MOVIE:
            self.radarr.add_movie_by_tmdb_id(
                request.external_id,
                quality_profile_id=self.radarr_profile_id,
                root_folder_path=self.radarr_root_folder,
            )
            return False

        self.sonarr.reject_show_packs()
        whole_show = request.scope == SCOPE_TITLE
        series = self.sonarr.add_series_by_tvdb_id(
            request.external_id,
            quality_profile_id=self.sonarr_profile_id,
            root_folder_path=self._sonarr_root_for(request),
            monitored=True,
            search_now=whole_show,
            monitor=None if whole_show else "none",
        )

        if whole_show:
            return True

        # Read now rather than from the episode cache: a show that was only just
        # added isn't in it.
        records = self.sonarr.get_episodes(series.id, include_episode_file=False)
        if not records:
            # Sonarr reads a new show's episodes a moment after adding it.
            raise SonarrError(f"Sonarr has no episodes of '{request.title}' yet")
        episode_ids = self._episode_ids_for(request, records)
        if not episode_ids:
            # Nothing to monitor means the request asked for episodes Sonarr
            # doesn't know about. The add above still stands, so the show is
            # on the server; there is nothing further to do and nothing to
            # retry, so this counts as sent rather than failed.
            return False
        if not series.monitored:
            # Sonarr ignores new releases of a show it isn't monitoring. Its other
            # episodes are stopped first, or they would start downloading too.
            # shortcut: new episodes of a season still monitored do download, unmonitor the season if that is unwanted
            self.sonarr.monitor_episodes(
                [
                    r["id"]
                    for r in records
                    if r.get("monitored") and r["id"] not in episode_ids
                ],
                monitored=False,
            )
        self.sonarr.monitor_episodes(episode_ids)
        if not series.monitored:
            self.sonarr.monitor_series(series.id)

        seasons = _whole_seasons(records, set(episode_ids))
        for season in seasons:
            self.sonarr.search_season(series.id, season)
        self.sonarr.search_episodes(
            [
                r["id"]
                for r in records
                if r["id"] in episode_ids and r["seasonNumber"] not in seasons
            ]
        )
        return bool(seasons)

    def _sonarr_root_for(self, request: Request) -> str:
        """Anime gets its own root folder when one is configured."""
        if request.kind == KIND_ANIME and self.sonarr_anime_root_folder:
            return self.sonarr_anime_root_folder
        return self.sonarr_root_folder

    @staticmethod
    def _episode_ids_for(request: Request, records: list[dict[str, Any]]) -> list[int]:
        """
        Sonarr's episode ids for what the request asked for.

        Episodes that already have a file are left out. "Request missing
        episodes" means the missing ones, and re-searching what is already
        there would have Sonarr hunting for upgrades nobody asked for.
        """
        asked_for = _part_asked_for(request)
        return [
            record["id"]
            for record in records
            if not record.get("hasFile")
            and asked_for(record.get("seasonNumber"), record.get("episodeNumber"))
        ]

    # ------------------------------------------------------------------
    # The retry loop's half
    # ------------------------------------------------------------------

    async def dispatch_pending(self, db: AsyncSession, limit: int = 25) -> int:
        """
        Send every request that is due a (re)try. Returns how many went through.

        Called by the background loop in app/main.py. Due means pending, under
        the attempt cap, and past its backoff time - a request created a moment
        ago by ``create`` has already had its first attempt, so this only picks
        up what actually failed.
        """
        now = utcnow()
        due = await db.scalars(
            select(Request)
            .where(
                Request.status == REQUEST_PENDING,
                Request.attempts < REQUEST_MAX_ATTEMPTS,
                Request.next_attempt_at.is_not(None),
                Request.next_attempt_at <= now,
            )
            .order_by(Request.next_attempt_at)
            .limit(limit)
        )

        due = list(due)
        await db.commit()

        sent = 0
        for request in due:
            if await self.dispatch(db, request):
                sent += 1
        if sent:
            self.library.invalidate()
        return sent

    async def search_missed_episodes(self, db: AsyncSession, limit: int = 25) -> None:
        """Search one by one for the episodes that season searches didn't find."""
        due = list(
            await db.scalars(
                select(Request)
                .where(
                    # A show counts as here from its first episode.
                    Request.status.in_((REQUEST_SENT, REQUEST_AVAILABLE)),
                    Request.episode_search_at <= utcnow(),
                )
                .order_by(Request.episode_search_at)
                .limit(limit)
            )
        )
        await db.commit()

        for request in due:
            try:
                done = await asyncio.to_thread(self._search_missed, request)
            except BACKEND_ERRORS as error:
                logger.warning(f"Episodes of '{request.title}' weren't searched for: {error}")
                done = False
            request.episode_search_at = (
                None if done else utcnow() + timedelta(minutes=EPISODE_SEARCH_MINUTES)
            )
            await db.commit()

    def _search_missed(self, request: Request) -> bool:
        """Returns False if Sonarr hasn't searched yet, so it is too soon to tell."""
        series = self.sonarr.find_in_library_by_tvdb_id(request.external_id)
        if series is None:
            return True
        if self.sonarr.is_searching(series.id):
            return False
        downloading = self.sonarr.download_status_by_episode_id([series.id])
        records = self.sonarr.get_episodes(series.id, include_episode_file=False)
        if not records:
            # A new show's are read first, and only then searched for. One still
            # without any after a day is only announced.
            return request.dispatched_at < utcnow() - timedelta(days=1)
        whole_show = request.scope == SCOPE_TITLE
        asked_for = _part_asked_for(request)
        # The rest of a request for episodes was searched for one by one already.
        seasons = _whole_seasons(
            records,
            {r["id"] for r in records if asked_for(r["seasonNumber"], r["episodeNumber"])},
        )
        missed = [
            r["id"]
            for r in records
            if (whole_show or r["seasonNumber"] in seasons)
            and r.get("monitored")
            and not r.get("hasFile")
            and _has_aired(r)
            and r["id"] not in downloading
        ]
        self.sonarr.search_episodes(missed[:EPISODE_SEARCH_LIMIT])
        return True

    # ------------------------------------------------------------------
    # Reading, for availability and the Home row
    # ------------------------------------------------------------------

    @staticmethod
    async def open_by_title(db: AsyncSession) -> dict[TitleKey, str]:
        """
        The status of every title's open request, for with_request.

        Deliberately not per-user: availability is a fact about the server, so
        a title one person has requested shows as requested to everybody. A
        sent request wins over a pending one for the same title.
        """
        rows = await db.execute(
            select(Request.namespace, Request.external_id, Request.status).where(
                Request.status.in_(REQUEST_OPEN_STATUSES)
            )
        )
        found: dict[TitleKey, str] = {}
        for namespace, external_id, status in rows:
            if found.get((namespace, external_id)) != REQUEST_SENT:
                found[(namespace, external_id)] = status
        return found

    @staticmethod
    async def open_for_user(db: AsyncSession, user_id: int) -> list[Request]:
        """
        A user's live requests, newest first, for Home's "Your requests" row.

        Everything that hasn't arrived yet, plus the failures - a request that
        failed is the one you most need to see, and hiding it would leave
        somebody waiting for a title that is never coming.
        """
        result = await db.scalars(
            select(Request)
            .where(
                Request.user_id == user_id,
                Request.status.in_((*REQUEST_OPEN_STATUSES, REQUEST_FAILED)),
            )
            .order_by(Request.created_at.desc())
        )
        return list(result)

    @staticmethod
    async def mark_available(
        db: AsyncSession, arrived: dict[TitleKey, AvailabilitySnapshot]
    ) -> None:
        """
        Close out requests for titles that have arrived.

        Called when a snapshot shows a requested title is now on the server.
        Not pending ones: a show with some of its episodes counts as on the
        server, and a request for the rest may still be waiting to go out. One
        for part of a show is closed when that part is here, which only a
        snapshot with its episodes read can say.
        The notification that goes with it is a later slice's; this is the
        state change it will read.
        """
        if not arrived:
            return
        requests = await db.scalars(
            select(Request).where(
                _is_one_of(set(arrived)),
                Request.status.in_((REQUEST_SENT, REQUEST_FAILED)),
            )
        )
        now = utcnow()
        for request in requests:
            if _has_arrived(request, arrived[request.title_key]):
                request.status = REQUEST_AVAILABLE
                request.fulfilled_at = now
        await db.flush()

    @staticmethod
    async def mark_cancelled(
        db: AsyncSession, keys: set[TitleKey], evidence_age_seconds: float = 0.0
    ) -> None:
        """
        Close out requests for titles that have gone from Sonarr/Radarr.

        Until this existed, arriving was the only way out of "Your requests":
        a title removed from Radarr, or unmonitored so nothing was looking for
        it any more, left a request open forever and sat in that row for good.

        Only *dispatched* requests are closed this way. A pending one hasn't
        been sent anywhere yet, so there is nothing on the server to have
        removed - the dispatch loop owns that one until it either goes through
        or runs out of attempts.

        Args:
            evidence_age_seconds: How long ago the reading was taken. The
                request has to have been dispatched before that, or the
                reading predates the add and knows nothing about it - see
                ``reconcile``.
        """
        if not keys:
            return
        grace = get_settings().REQUEST_CANCELLED_AFTER_SECONDS
        cutoff = utcnow() - timedelta(seconds=max(grace, evidence_age_seconds))
        requests = await db.scalars(
            select(Request).where(
                _is_one_of(keys),
                Request.status == REQUEST_SENT,
                Request.dispatched_at.is_not(None),
                Request.dispatched_at <= cutoff,
            )
        )
        for request in requests:
            request.status = REQUEST_CANCELLED
        await db.flush()

    @staticmethod
    async def reconcile(
        db: AsyncSession,
        snapshots: dict[TitleKey, AvailabilitySnapshot],
        evidence_age_seconds: float = 0.0,
    ) -> None:
        """
        Settle open requests against what the server now says about their titles.

        The two ends a request can reach on its own: the title turned up, or it
        went away. Everything in between - searching, downloading, requested -
        leaves the request open, which is most of its life.

        "Went away" is the careful half, and two things have to hold before an
        absence is believed:

        - The backend answered. ``is_off_server`` is not "not on the server":
          a Radarr that is restarting reports every title as missing, and
          cancelling the lot would be a spectacular way to lose them.
        - The reading is newer than the request. A title is legitimately absent
          from the library for a moment after the add that put it there, and a
          cached library snapshot can be minutes older than that.

        Args:
            snapshots: Availability by title.
            evidence_age_seconds: How old that availability is. Zero for a read
                taken now; ``LibrarySnapshot.age_seconds`` for a shared
                snapshot, which is what lets one be passed here safely at all.
        """
        arrived = {
            key: snapshot for key, snapshot in snapshots.items() if snapshot.is_on_server
        }
        gone = {
            key for key, snapshot in snapshots.items() if snapshot.is_off_server
        }
        await RequestService.mark_available(db, arrived)
        await RequestService.mark_cancelled(db, gone, evidence_age_seconds)


def _part_asked_for(request: Request) -> Callable[[int | None, int | None], bool]:
    """Tells whether a request for part of a show includes a season's episode."""
    episodes = {(season, number) for season, number in request.episodes or []}
    return lambda season, number: (season, number) in episodes


def _has_aired(record: dict[str, Any]) -> bool:
    """Whether one of Sonarr's episodes is out. One without a date is only announced."""
    return bool(record.get("airDate")) and record["airDate"] <= date.today().isoformat()


def _whole_seasons(records: list[dict[str, Any]], wanted: set[int]) -> set[int]:
    """The seasons, specials aside, that are out and wanted in full."""
    seasons = {r["seasonNumber"] for r in records if r["seasonNumber"]}
    return seasons - {
        r["seasonNumber"] for r in records if r["id"] not in wanted or not _has_aired(r)
    }


def _has_arrived(request: Request, snapshot: AvailabilitySnapshot) -> bool:
    """Whether what a request asked for is among a show's files."""
    if request.scope == SCOPE_TITLE:
        return True
    if not snapshot.episodes:
        return False
    # shortcut: an episode nobody can find keeps its request open, add a way to dismiss one if they pile up
    asked_for = _part_asked_for(request)
    wanted = [e for e in snapshot.episodes if asked_for(e.season, e.number)]
    return all(e.has_file for e in wanted)


def _is_one_of(keys: set[TitleKey]) -> ColumnElement[bool]:
    """The filter for requests about any of these titles."""
    return tuple_(Request.namespace, Request.external_id).in_(keys)
