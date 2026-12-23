"""
popular.py

What people are sharing on the indexers right now.

An indexer has no "most popular" list to ask for: an empty search returns its
newest uploads, whoever wants them. What it does do is put the best-shared
releases first for a term, so a few terms broad enough to match nearly
everything stand in for one.

It takes a while to build, mostly in looking the titles up, so a background
job keeps one list ready for every page, and saves it for the next start.

Example:
    from app.services.popular import popular_titles

    titles = await popular_titles(ServerLibrary())
    print([title.title for title in titles[:10]])
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from app.services import known_titles
from app.services.library import (
    LibraryUnavailableError,
    ServerLibrary,
    Title,
    is_release_of,
    search_cache,
)
from app.services.prowlarr import (
    CATEGORY_MOVIES,
    CATEGORY_TV,
    PROWLARR_ERRORS,
    ReleaseName,
    ReleaseNames,
    normal_name,
)
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How often the background job rebuilds the list.
REFRESH_INTERVAL_SECONDS = 3600
# How long a list lasts if that stops working, and an empty one after a failure.
LIST_TTL_SECONDS = 4 * REFRESH_INTERVAL_SECONDS
RETRY_SECONDS = 60
# How many titles each search adds at most.
TITLES_PER_SEARCH = 75

# search.py keeps its lookups in the same cache, under keys that start "lookup".
_KEY = ("popular titles",)
# Building it twice at once would double the lookups.
_lock = asyncio.Lock()


def _searches() -> list[tuple[str, int]]:
    """
    Terms nearly every release has, and the category to search each in.

    Films are found by year. Shows rarely name one, so they are found by
    season, and by a resolution for whichever season is on now. Anime has
    fewer peers than other television, so it gets terms of its own: Crunchyroll's
    tag, the languages it is often released in, and a group that subtitles it.
    """
    year = datetime.now(UTC).year
    return [
        (str(year), CATEGORY_MOVIES),
        (str(year - 1), CATEGORY_MOVIES),
        ("1080p", CATEGORY_TV),
        ("S01", CATEGORY_TV),
        ("S02", CATEGORY_TV),
        ("CR WEB-DL", CATEGORY_TV),
        ("Dual Audio", CATEGORY_TV),
        ("Multiple Subtitle", CATEGORY_TV),
        ("Erai-raws", CATEGORY_TV),
    ]


async def popular_titles(library: ServerLibrary) -> list[Title]:
    """Films and shows on the indexers, the most peers first. Empty on failure."""
    titles = search_cache.get(_KEY)
    if titles is None:
        async with _lock:
            titles = search_cache.get(_KEY)
            if titles is None:
                titles = await load_saved_popular() or await _build(library)
    return titles


async def load_saved_popular() -> list[Title]:
    """Put the list saved before a restart into memory, if there is one."""
    titles = await known_titles.load_popular()
    if titles:
        search_cache.set(_KEY, titles, LIST_TTL_SECONDS)
    return titles


def popular_so_far() -> list[Title]:
    """The list if there is one, without waiting for it to be built."""
    return search_cache.get(_KEY) or []


async def refresh_popular() -> None:
    """Rebuild the list, while pages go on using the old one."""
    async with _lock:
        await _build(ServerLibrary())
    await known_titles.prune()


def _still_shared(
    known: list[Title], unread: list[ReleaseName]
) -> list[tuple[Title, int]]:
    """Titles on the last list that releases which couldn't be read are of."""
    by_name: dict[str, list[Title]] = {}
    for title in known:
        for name in {normal_name(n) for n in (title.title, *title.aliases)}:
            by_name.setdefault(name, []).append(title)
    return [
        (title, release.popularity)
        for release in unread
        for title in by_name.get(normal_name(release.name), ())
        if is_release_of(title, release)
    ]


async def _build(library: ServerLibrary) -> list[Title]:
    names: list[ReleaseName] = []
    complete = True
    try:
        for term, category in _searches():
            search = ReleaseNames(term, categories=[category])
            names += await search.first(TITLES_PER_SEARCH)
    except PROWLARR_ERRORS as e:
        logger.warning(f"Prowlarr couldn't say what's popular: {e}")
        complete = False

    names.sort(key=lambda r: -r.popularity)
    await known_titles.note_releases(names)
    named: list[tuple[Title, int]] = []
    unread: list[ReleaseName] = []
    try:
        named, unread = await library.titles_for_releases(names)
        # With one of the two down, its half of the list is missing.
        read = await library.snapshot()
        complete = complete and read.radarr_read and read.sonarr_read
    except LibraryUnavailableError as e:
        logger.warning(f"Popular titles couldn't be looked up: {e}")
        complete = False

    known = search_cache.get(_KEY) or await known_titles.load_popular()
    # Every lookup of one kind may have failed, so judged by what was read.
    lost = {title.namespace for title in known} - {title.namespace for title, _ in named}
    if known and (lost or not complete):
        logger.info("Keeping the last popular list, because this one is incomplete")
        search_cache.set(_KEY, known, LIST_TTL_SECONDS)
        return known
    named = sorted(named + _still_shared(known, unread), key=lambda pair: -pair[1])
    by_key: dict = {}
    for title, _ in named:
        kept = by_key.setdefault(title.key, title)
        # Another release's match may have learned a name this one didn't.
        kept.aliases += [name for name in title.aliases if name not in kept.aliases]
    titles = list(by_key.values())
    search_cache.set(_KEY, titles, LIST_TTL_SECONDS if titles else RETRY_SECONDS)
    if complete and titles:
        peers = {title.key: count for title, count in reversed(named)}
        await known_titles.save_popular([(t, peers[t.key]) for t in titles])
    logger.info(f"{len(titles)} popular titles from {len(names)} release names")
    return titles
