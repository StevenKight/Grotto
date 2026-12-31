"""
test_availability.py

The status rules, which are the riskiest logic in the backend: every badge,
filter, chip, and button in the UI is driven by the single value they
produce, so a wrong answer here is wrong everywhere at once.

These tests work on raw Sonarr/Radarr records rather than through the API, so
each rule can be pinned on its own and in the order the plan sets out.
"""

from datetime import date, datetime, timedelta

import pytest

from app.services.availability import (
    AvailabilityStatus,
    EpisodeStatus,
    download_percent,
    resolve_movie,
    resolve_series,
)
from app.services.library import with_request
from app.services.radarr import RadarrClient
from app.services.sonarr import SonarrClient
from tests.conftest import sonarr_episode, sonarr_queue_entry

YESTERDAY = (date.today() - timedelta(days=1)).isoformat()
NEXT_WEEK = (date.today() + timedelta(days=7)).isoformat()


def movie_result(**overrides):
    """A Radarr library record, through the client's own parser."""
    raw = {
        "id": 7,
        "tmdbId": 603,
        "title": "The Matrix",
        "year": 1999,
        "monitored": True,
        "hasFile": True,
        "genres": [],
        "ratings": {},
        "movieFile": {
            "quality": {"quality": {"name": "Bluray-1080p"}},
            "mediaInfo": {"audioLanguages": "English / Spanish", "subtitles": "English"},
        },
    }
    raw.update(overrides)
    return RadarrClient._to_movie_result(raw, None)


def series_result(**overrides):
    """A Sonarr library record, through the client's own parser."""
    raw = {
        "id": 12,
        "tvdbId": 81189,
        "title": "Breaking Bad",
        "year": 2008,
        "monitored": True,
        "genres": [],
        "ratings": {},
        "statistics": {"episodeFileCount": 2, "episodeCount": 2},
    }
    raw.update(overrides)
    return SonarrClient._to_series_result(raw, None)


def download_status(size: float = 1000.0, left: float = 400.0, state: str | None = None):
    record = {"status": "downloading", "size": size, "sizeleft": left}
    if state is not None:
        record["trackedDownloadState"] = state
    return RadarrClient._to_download_status(record)


# ---------------------------------------------------------------------------
# Movies
# ---------------------------------------------------------------------------


class TestMovieRules:
    def test_not_in_radarr_is_missing(self):
        """A movie Radarr has never heard of can still be requested."""
        snapshot = resolve_movie(None)
        assert snapshot.status is AvailabilityStatus.MISSING
        assert snapshot.source is None

    def test_has_file_is_ready(self):
        snapshot = resolve_movie(movie_result())
        assert snapshot.status is AvailabilityStatus.READY
        assert snapshot.source == "radarr"
        assert snapshot.quality == "Bluray-1080p"

    def test_ready_carries_media_languages(self):
        """The detail page's "1080p · English" line comes from mediaInfo."""
        snapshot = resolve_movie(movie_result())
        assert snapshot.audio_languages == ["English", "Spanish"]
        assert snapshot.subtitle_languages == ["English"]

    def test_upgrade_over_a_file_is_ready_and_shows_progress(self):
        """The old file still plays, so it is ready; the progress says one is coming."""
        movie = movie_result()
        movie.download_status = download_status(size=1000, left=250)
        snapshot = resolve_movie(movie)
        assert snapshot.status is AvailabilityStatus.READY
        assert snapshot.progress_pct == 75

    def test_importing_entry_over_a_file_is_ready(self):
        """
        A download Radarr is importing, with the file already there, is done.

        Radarr keeps the queue entry while it moves the file into the library
        and for a while after. Reading it as progress is what used to hold a
        watchable movie at "Downloading 100%" minutes after it arrived.
        """
        movie = movie_result()
        movie.download_status = download_status(size=1000, left=0, state="importing")
        snapshot = resolve_movie(movie)
        assert snapshot.status is AvailabilityStatus.READY
        assert snapshot.progress_pct is None

    def test_finished_entry_over_a_file_is_ready(self):
        """A zero remainder says the transfer is over a moment before the state does."""
        movie = movie_result()
        movie.download_status = download_status(size=1000, left=0)
        assert resolve_movie(movie).status is AvailabilityStatus.READY

    def test_importing_entry_without_a_file_is_still_downloading(self):
        """
        Importing, with nothing on disk yet, is still something to wait for.

        "Downloading 100%" is the honest answer here: the bytes are in, the
        file isn't, and there is nothing to play.
        """
        movie = movie_result(hasFile=False, movieFile=None)
        movie.download_status = download_status(size=1000, left=0, state="importing")
        snapshot = resolve_movie(movie)
        assert snapshot.status is AvailabilityStatus.DOWNLOADING
        assert snapshot.progress_pct == 100

    def test_monitored_without_file_is_searching(self):
        snapshot = resolve_movie(movie_result(hasFile=False, monitored=True, movieFile=None))
        assert snapshot.status is AvailabilityStatus.SEARCHING

    def test_unmonitored_without_file_is_missing(self):
        """In Radarr but nobody is looking for it: not on the server."""
        snapshot = resolve_movie(movie_result(hasFile=False, monitored=False, movieFile=None))
        assert snapshot.status is AvailabilityStatus.MISSING


# ---------------------------------------------------------------------------
# Shows
# ---------------------------------------------------------------------------


class TestSeriesRules:

    def test_not_in_sonarr_is_missing(self):
        snapshot = resolve_series(None)
        assert snapshot.status is AvailabilityStatus.MISSING

    def test_every_episode_present_is_ready(self):
        episodes = [sonarr_episode(1), sonarr_episode(2)]
        snapshot = resolve_series(series_result(), episodes, {})
        assert snapshot.status is AvailabilityStatus.READY
        assert (snapshot.episodes_have, snapshot.episodes_total) == (2, 2)

    def test_some_episodes_present_is_partial(self):
        """The "3 / 8 eps" badge: some files, nothing downloading."""
        series = series_result(statistics={"episodeFileCount": 3, "episodeCount": 8})
        episodes = [sonarr_episode(n, has_file=n <= 3) for n in range(1, 9)]
        snapshot = resolve_series(series, episodes, {})
        assert snapshot.status is AvailabilityStatus.PARTIAL
        assert (snapshot.episodes_have, snapshot.episodes_total) == (3, 8)

    def test_aired_unmonitored_episodes_without_a_file_are_missing(self):
        """Sonarr's counts leave them out, so they read 3 of 3."""
        series = series_result(statistics={"episodeFileCount": 3, "episodeCount": 3})
        episodes = [
            sonarr_episode(n, has_file=n <= 3, monitored=n <= 3) for n in range(1, 11)
        ]
        episodes += [
            sonarr_episode(1, season=0, has_file=False),
            sonarr_episode(11, has_file=False, air_date=NEXT_WEEK),
        ]
        snapshot = resolve_series(series, episodes, {})
        assert snapshot.status is AvailabilityStatus.PARTIAL
        assert (snapshot.episodes_have, snapshot.episodes_total) == (3, 10)

    def test_a_card_counts_all_of_an_unmonitored_season(self):
        def season(number, monitored, files, counted, total):
            return {
                "seasonNumber": number,
                "monitored": monitored,
                "statistics": {
                    "episodeFileCount": files,
                    "episodeCount": counted,
                    "totalEpisodeCount": total,
                },
            }

        series = series_result(
            # The show's own totals include its specials: one here, one not.
            statistics={"episodeFileCount": 4, "episodeCount": 5},
            seasons=[
                season(0, True, 1, 2, 4),
                season(1, True, 3, 3, 5),
                season(2, False, 0, 0, 7),
            ],
        )
        snapshot = resolve_series(series)
        assert snapshot.status is AvailabilityStatus.PARTIAL
        assert (snapshot.episodes_have, snapshot.episodes_total) == (3, 10)

    def test_downloading_reports_the_furthest_along_episode(self):
        series = series_result(statistics={"episodeFileCount": 1, "episodeCount": 3})
        episodes = [
            sonarr_episode(1, has_file=True),
            sonarr_episode(2, has_file=False, episode_id=1002),
            sonarr_episode(3, has_file=False, episode_id=1003),
        ]
        queue = SonarrClient._to_download_status
        snapshot = resolve_series(
            series,
            episodes,
            {
                1002: queue(sonarr_queue_entry(1002, size=1000, left=800)),  # 20%
                1003: queue(sonarr_queue_entry(1003, size=1000, left=100)),  # 90%
            },
        )
        assert snapshot.status is AvailabilityStatus.DOWNLOADING
        assert snapshot.progress_pct == 90

    def test_each_downloading_episode_keeps_its_own_progress(self):
        """
        Two episodes downloading at once must not collapse into one.

        The queue used to be keyed by series id, so a second entry overwrote
        the first and the detail page showed one episode's percentage against
        another's row.
        """
        series = series_result(statistics={"episodeFileCount": 0, "episodeCount": 2})
        episodes = [
            sonarr_episode(1, has_file=False, episode_id=1001),
            sonarr_episode(2, has_file=False, episode_id=1002),
        ]
        queue = SonarrClient._to_download_status
        snapshot = resolve_series(
            series,
            episodes,
            {
                1001: queue(sonarr_queue_entry(1001, size=1000, left=750)),  # 25%
                1002: queue(sonarr_queue_entry(1002, size=1000, left=350)),  # 65%
            },
        )
        by_number = {e.number: e for e in snapshot.episodes}
        assert by_number[1].status is EpisodeStatus.DOWNLOADING
        assert by_number[1].progress_pct == 25
        assert by_number[2].progress_pct == 65

    def test_monitored_with_nothing_on_disk_is_searching(self):
        series = series_result(statistics={"episodeFileCount": 0, "episodeCount": 2})
        episodes = [sonarr_episode(1, has_file=False), sonarr_episode(2, has_file=False)]
        snapshot = resolve_series(series, episodes, {})
        assert snapshot.status is AvailabilityStatus.SEARCHING

    def test_unmonitored_with_nothing_on_disk_is_missing(self):
        series = series_result(
            monitored=False, statistics={"episodeFileCount": 0, "episodeCount": 2}
        )
        episodes = [sonarr_episode(1, has_file=False), sonarr_episode(2, has_file=False)]
        snapshot = resolve_series(series, episodes, {})
        assert snapshot.status is AvailabilityStatus.MISSING

    def test_unaired_episode_is_upcoming_not_missing(self):
        """
        An episode that hasn't aired doesn't get "Request".
        Counting it as missing would also drag a current show down to
        partial forever.
        """
        series = series_result(statistics=None)
        episodes = [
            sonarr_episode(1, has_file=True, air_date=YESTERDAY),
            sonarr_episode(2, has_file=False, air_date=NEXT_WEEK),
        ]
        snapshot = resolve_series(series, episodes, {})
        by_number = {e.number: e for e in snapshot.episodes}
        assert by_number[2].status is EpisodeStatus.UPCOMING
        assert snapshot.status is AvailabilityStatus.READY
        assert (snapshot.episodes_have, snapshot.episodes_total) == (1, 1)

    def test_an_episode_without_a_date_is_upcoming(self):
        """It has only been announced, so there is nothing to request yet."""
        episode = {**sonarr_episode(2, has_file=False), "airDate": None}
        snapshot = resolve_series(series_result(statistics=None), [episode], {})
        assert snapshot.episodes[0].status is EpisodeStatus.UPCOMING

    def test_episodes_come_back_in_season_order(self):
        series = series_result(statistics=None)
        episodes = [
            sonarr_episode(2, season=2, episode_id=2002),
            sonarr_episode(1, season=2, episode_id=2001),
            sonarr_episode(3, season=1, episode_id=1003),
        ]
        snapshot = resolve_series(series, episodes, {})
        assert [(e.season, e.number) for e in snapshot.episodes] == [(1, 3), (2, 1), (2, 2)]

    def test_series_level_queue_entry_counts_as_downloading(self):
        """
        Cards are built from the library read alone, with no per-episode
        call. The series' own queue entry is all there is to go on, and it
        still has to read as downloading.
        """
        series = SonarrClient._to_series_result(
            {
                "id": 12,
                "tvdbId": 81189,
                "title": "Breaking Bad",
                "monitored": True,
                "genres": [],
                "ratings": {},
                "statistics": {"episodeFileCount": 0, "episodeCount": 2},
            },
            download_status(size=1000, left=500),
        )
        snapshot = resolve_series(series, [], {})
        assert snapshot.status is AvailabilityStatus.DOWNLOADING
        assert snapshot.progress_pct == 50

    def test_series_level_entry_that_already_landed_is_ready(self):
        """
        The same entry, once Sonarr has every episode, is history not progress.

        Sonarr leaves a finished download in the queue while it imports, so
        without this a complete show would read as downloading from a card
        until the entry aged out. The movie rule is the same; see
        has_handed_over.
        """
        series = SonarrClient._to_series_result(
            {
                "id": 12,
                "tvdbId": 81189,
                "title": "Breaking Bad",
                "monitored": True,
                "genres": [],
                "ratings": {},
                "statistics": {"episodeFileCount": 2, "episodeCount": 2},
            },
            download_status(size=1000, left=0, state="importing"),
        )
        snapshot = resolve_series(series, [], {})
        assert snapshot.status is AvailabilityStatus.READY


# ---------------------------------------------------------------------------
# Progress and arrival
# ---------------------------------------------------------------------------


class TestDownloadPercent:
    @pytest.mark.parametrize(
        "size,left,expected",
        [
            (1000, 0, 100),
            (1000, 1000, 0),
            (1000, 250, 75),
            (0, None, 0),  # Grabbed, no size reported yet.
            (1000, None, 0),
            (1000, 1200, 0),  # Nonsense from the client; clamped, not negative.
        ],
    )
    def test_percentages(self, size, left, expected):
        assert download_percent(download_status(size=size, left=left)) == expected

    def test_no_queue_entry_has_no_percentage(self):
        assert download_percent(None) is None


class TestArrivalDate:
    def test_a_film_arrived_when_radarr_got_the_file(self):
        movie = movie_result(movieFile={"dateAdded": "2026-02-03T04:05:06Z"})
        assert resolve_movie(movie).available_at == datetime(2026, 2, 3, 4, 5, 6)

    def test_a_show_arrived_with_its_first_episode(self):
        episodes = [
            {**sonarr_episode(1), "episodeFile": {"dateAdded": "2026-03-01T00:00:00Z"}},
            {**sonarr_episode(2), "episodeFile": {"dateAdded": "2026-02-01T00:00:00Z"}},
        ]
        snapshot = resolve_series(series_result(), episodes, {})
        assert snapshot.available_at == datetime(2026, 2, 1)

    def test_nothing_on_disk_has_no_date(self):
        assert resolve_movie(None).available_at is None


class TestRequestOverlay:
    @pytest.mark.parametrize(
        "request_status,expected",
        [(None, "missing"), ("pending", "requested"), ("sent", "searching")],
    )
    def test_a_missing_title_shows_its_request(self, request_status, expected):
        assert with_request(resolve_movie(None), request_status).status == expected

    def test_a_title_that_is_here_does_not(self):
        assert with_request(resolve_movie(movie_result()), "sent").status == "ready"
