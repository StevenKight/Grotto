"""
requests.py

Turns "I want this" into an add on Sonarr or Radarr.

Requests are the differentiator: anything TMDB knows about can be asked for in
one click, whether or not the server has ever heard of it. That makes this the
one place in Grotto that *writes* to Sonarr and Radarr on a normal user's
behalf, so it is also where the quota lives.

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
    result = await service.create(db, user, tmdb_id=603, kind=TitleKind.MOVIE)
    print(result.request.status, result.availability.status)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    KIND_ANIME,
    REQUEST_AVAILABLE,
    REQUEST_CANCELLED,
    REQUEST_FAILED,
    REQUEST_MAX_ATTEMPTS,
    REQUEST_OPEN_STATUSES,
    REQUEST_PENDING,
    REQUEST_SENT,
    SCOPE_EPISODES,
    SCOPE_SEASON,
    SCOPE_TITLE,
    Request,
    Title,
    TitleAvailability,
    User,
    utcnow,
)
from app.schemas.titles import TitleKind
from app.services.availability import AvailabilitySnapshot, AvailabilityStatus
from app.services.library import BACKEND_ERRORS
from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient
from app.services.titles import TitleNotFoundError, TitleService, get_or_create
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long to wait before retrying a failed dispatch, by attempt number.
# Doubling, starting at a minute: long enough for a restarting Sonarr to come
# back, short enough that nobody is left wondering.
RETRY_BACKOFF_MINUTES = (1, 5, 15)

# What remaining_quota returns for an account the limit doesn't apply to.
# Negative rather than a large number, so "unlimited" can't be mistaken for a
# count by arithmetic that forgot to check.
UNLIMITED = -1


class RequestError(Exception):
    """Raised when a request can't be made at all."""


class RequestQuotaError(RequestError):
    """Raised when the user has no requests left today."""


class NotRequestableError(RequestError):
    """
    Raised when the title itself can't be requested.

    A show TMDB has no TVDB id for is the real case: Sonarr is reached by TVDB
    id, so there is nothing to add. That is what the `unavailable` status and
    "Can't be requested yet" on a card mean.
    """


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
        titles: TitleService | None = None,
        sonarr: SonarrClient | None = None,
        radarr: RadarrClient | None = None,
    ) -> None:
        self._titles = titles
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
    def titles(self) -> TitleService:
        if self._titles is None:
            self._titles = TitleService()
        return self._titles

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
        tmdb_id: int,
        kind: TitleKind,
        *,
        scope: str = SCOPE_TITLE,
        seasons: list[int] | None = None,
        episodes: list[tuple[int, int]] | None = None,
    ) -> RequestResult:
        """
        Ask the server for a title, a season, or a set of episodes.

        Raises:
            TitleNotFoundError: TMDB has no such title.
            NotRequestableError: The title can't be sent anywhere.
            RequestQuotaError: The user is out of requests for today.
        """
        title = await self.titles.resolve_title(db, tmdb_id, kind)
        self._assert_requestable(title)

        if not await self.has_quota(db, user):
            raise RequestQuotaError(
                f"You've used your {self.daily_limit} requests for today. "
                "Try again tomorrow."
            )

        request = Request(
            user_id=user.id,
            title_id=title.id,
            scope=scope,
            seasons=list(seasons or []),
            episodes=[[s, n] for s, n in (episodes or [])],
            status=REQUEST_PENDING,
            attempts=0,
        )
        db.add(request)
        await db.flush()

        await self.dispatch(db, request, title)
        status = await self._current_status(db, title, request)
        return RequestResult(request=request, title=title, availability=status)

    async def create_batch(
        self,
        db: AsyncSession,
        user: User,
        wanted: list[tuple[int, TitleKind]],
    ) -> BatchResult:
        """
        Request several titles at once, which is the My list banner.

        Stops at the quota rather than failing the whole batch, and skips
        anything that can't be requested at all instead of taking the batch
        down with it.
        """
        created: list[RequestResult] = []
        failed = 0

        for position, (tmdb_id, kind) in enumerate(wanted):
            try:
                created.append(await self.create(db, user, tmdb_id, kind))
            except RequestQuotaError:
                # Out of quota, so every title from here on would say the
                # same. Stop asking and report the rest as skipped.
                return BatchResult(
                    created=created, skipped=len(wanted) - position, failed=failed
                )
            except (NotRequestableError, TitleNotFoundError):
                failed += 1

        return BatchResult(created=created, skipped=0, failed=failed)

    def _assert_requestable(self, title: Title) -> None:
        if title.is_series and not title.tvdb_id:
            raise NotRequestableError(
                f"'{title.title}' has no TVDB id, so it can't be requested yet."
            )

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

    async def dispatch(
        self, db: AsyncSession, request: Request, title: Title | None = None
    ) -> bool:
        """
        Try to send one request to Sonarr or Radarr.

        Returns whether it went through. A failure is recorded on the row with
        a backoff time rather than raised: the user's request still stands, and
        the dispatch loop will come back to it.
        """
        if title is None:
            title = await db.get(Title, request.title_id)
        if title is None:
            return False

        request.attempts += 1
        now = utcnow()

        try:
            await asyncio.to_thread(self._send, request, title)
        except BACKEND_ERRORS as error:
            request.last_error = str(error)[:1000]
            if request.attempts >= REQUEST_MAX_ATTEMPTS:
                request.status = REQUEST_FAILED
                request.next_attempt_at = None
                logger.warning(
                    f"Request {request.id} for '{title.title}' failed after "
                    f"{request.attempts} attempts: {error}"
                )
            else:
                request.status = REQUEST_PENDING
                delay = RETRY_BACKOFF_MINUTES[
                    min(request.attempts - 1, len(RETRY_BACKOFF_MINUTES) - 1)
                ]
                request.next_attempt_at = now + timedelta(minutes=delay)
            await db.flush()
            return False

        request.status = REQUEST_SENT
        request.dispatched_at = now
        request.next_attempt_at = None
        request.last_error = None
        await db.flush()
        return True

    def _send(self, request: Request, title: Title) -> None:
        """
        The actual Sonarr/Radarr write. Synchronous: the clients are.

        Three shapes, which is the whole of what a request can mean:

        - A film is one add on Radarr.
        - A whole show is one add on Sonarr, monitoring everything.
        - A season or a set of episodes monitors exactly those episodes and
          searches for them. The show is added first if it isn't there, with
          monitoring off, so requesting one season doesn't quietly pull nine.
        """
        if not title.is_series:
            self.radarr.add_movie_by_tmdb_id(
                title.tmdb_id,
                quality_profile_id=self.radarr_profile_id,
                root_folder_path=self.radarr_root_folder,
            )
            return

        whole_show = request.scope == SCOPE_TITLE
        series = self.sonarr.add_series_by_tvdb_id(
            title.tvdb_id,
            quality_profile_id=self.sonarr_profile_id,
            root_folder_path=self._sonarr_root_for(title),
            monitored=True,
            search_now=whole_show,
            monitor=None if whole_show else "none",
        )

        if whole_show:
            return

        episode_ids = self._episode_ids_for(request, series.id)
        if not episode_ids:
            # Nothing to monitor means the request asked for episodes Sonarr
            # doesn't know about. The add above still stands, so the show is
            # on the server; there is nothing further to do and nothing to
            # retry, so this counts as sent rather than failed.
            return
        self.sonarr.monitor_episodes(episode_ids)
        self.sonarr.search_episodes(episode_ids)

    def _sonarr_root_for(self, title: Title) -> str:
        """Anime gets its own root folder when one is configured."""
        if title.kind == KIND_ANIME and self.sonarr_anime_root_folder:
            return self.sonarr_anime_root_folder
        return self.sonarr_root_folder

    def _episode_ids_for(self, request: Request, series_id: int) -> list[int]:
        """
        Sonarr's episode ids for what the request asked for.

        Read from Sonarr rather than from Grotto's `episodes` table: the ids
        have to be ones Sonarr will accept right now, and a show that was only
        just added has no stored rows at all.

        Episodes that already have a file are left out. "Request missing
        episodes" means the missing ones, and re-searching what is already
        there would have Sonarr hunting for upgrades nobody asked for.
        """
        records = self.sonarr.get_episodes(series_id, include_episode_file=False)
        wanted_seasons = {int(s) for s in request.seasons or []}
        wanted_episodes = {(int(s), int(n)) for s, n in request.episodes or []}

        ids: list[int] = []
        for record in records:
            episode_id = record.get("id")
            if episode_id is None or record.get("hasFile"):
                continue
            season = record.get("seasonNumber")
            number = record.get("episodeNumber")
            if request.scope == SCOPE_SEASON and season in wanted_seasons:
                ids.append(episode_id)
            elif request.scope == SCOPE_EPISODES and (season, number) in wanted_episodes:
                ids.append(episode_id)
        return ids

    async def _current_status(
        self, db: AsyncSession, title: Title, request: Request
    ) -> AvailabilityStatus:
        """
        What the title's badge should say now that the request exists.

        A request that went through reads as `searching` (Sonarr/Radarr is
        looking for it) and one that hasn't as `requested`, which is rules 7
        and 3 of the status order.

        The row is written rather than just returned, and written *stale*: a
        requested title has to have a snapshot for the rest of the app to
        render it at all - Home's "Your requests" row joins on one - but this
        status is an informed guess about what Sonarr is doing, so the next
        read of the title goes back and asks instead of trusting it for the
        rest of the TTL.
        """
        row = await db.scalar(
            select(TitleAvailability).where(TitleAvailability.title_id == title.id)
        )
        if row is not None and row.status not in (
            AvailabilityStatus.MISSING.value,
            AvailabilityStatus.UNAVAILABLE.value,
        ):
            # Already downloading or partly here; the request doesn't change it.
            return AvailabilityStatus(row.status)

        status = (
            AvailabilityStatus.SEARCHING
            if request.status == REQUEST_SENT
            else AvailabilityStatus.REQUESTED
        )
        row, _ = await get_or_create(
            db,
            TitleAvailability,
            defaults={"status": status.value, "monitored": True},
            title_id=title.id,
        )
        row.status = status.value
        row.synced_at = utcnow() - timedelta(days=1)
        await db.flush()
        return status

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

        sent = 0
        for request in due:
            if await self.dispatch(db, request):
                sent += 1
        await db.commit()
        return sent

    # ------------------------------------------------------------------
    # Reading, for availability and the Home row
    # ------------------------------------------------------------------

    @staticmethod
    async def pending_title_ids(db: AsyncSession) -> set[int]:
        """
        Titles with a request that hasn't reached Sonarr/Radarr yet.

        This is what rule 3 of the status order reads. Deliberately not
        per-user: availability is a fact about the server, so a title one
        person has requested shows as requested to everybody, which is the
        point of a shared library.
        """
        result = await db.scalars(
            select(Request.title_id).where(Request.status == REQUEST_PENDING)
        )
        return set(result)

    @staticmethod
    async def open_title_ids(db: AsyncSession) -> set[int]:
        """
        Titles somebody is still waiting on, sent or not.

        Wider than ``pending_title_ids``, which is only the ones that haven't
        reached Sonarr/Radarr. This is what the browse surfaces read to know
        which titles they must not quietly write off as missing - see
        TitleService.cards_for_entries.
        """
        result = await db.scalars(
            select(Request.title_id).where(Request.status.in_(REQUEST_OPEN_STATUSES))
        )
        return set(result)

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
    async def mark_available(db: AsyncSession, title_ids: set[int]) -> None:
        """
        Close out requests for titles that have arrived.

        Called when a snapshot shows a requested title is now on the server.
        The notification that goes with it is a later slice's; this is the
        state change it will read.
        """
        if not title_ids:
            return
        requests = await db.scalars(
            select(Request).where(
                Request.title_id.in_(title_ids),
                Request.status.in_(REQUEST_OPEN_STATUSES),
            )
        )
        now = utcnow()
        for request in requests:
            request.status = REQUEST_AVAILABLE
            request.fulfilled_at = now
        await db.flush()

    @staticmethod
    async def mark_cancelled(
        db: AsyncSession, title_ids: set[int], evidence_age_seconds: float = 0.0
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
        if not title_ids:
            return
        grace = get_settings().REQUEST_CANCELLED_AFTER_SECONDS
        cutoff = utcnow() - timedelta(seconds=max(grace, evidence_age_seconds))
        requests = await db.scalars(
            select(Request).where(
                Request.title_id.in_(title_ids),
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
        snapshots: dict[int, AvailabilitySnapshot],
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
            snapshots: Availability keyed by title id.
            evidence_age_seconds: How old that availability is. Zero for a read
                taken now; ``LibrarySnapshot.age_seconds`` for a shared
                snapshot, which is what lets one be passed here safely at all.
        """
        arrived = {
            title_id for title_id, snapshot in snapshots.items() if snapshot.is_on_server
        }
        gone = {
            title_id for title_id, snapshot in snapshots.items() if snapshot.is_off_server
        }
        await RequestService.mark_available(db, arrived)
        await RequestService.mark_cancelled(db, gone, evidence_age_seconds)
