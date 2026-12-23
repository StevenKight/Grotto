"""
known_titles.py

The one place that reads and writes the `known_titles` table.

It is only a cache, so nothing here raises: a database that can't be read or
written is logged, and the caller carries on with what it has in memory.

Example:
    from app.services import known_titles

    await known_titles.save_popular([(title, 500)])
    titles = await known_titles.load_popular()
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import AsyncSessionLocal
from app.db.models import KnownTitle, utcnow
from app.services.library import Title, TitleKey, is_release_of
from app.services.prowlarr import ReleaseName, normal_name
from app.utils.logger import setup_logger

logger = setup_logger(__name__)

# How long a row nobody has updated or seen is kept.
KEPT_FOR = timedelta(days=30)
# The most one search reads.
FIND_LIMIT = 200

# One writer at a time, or two adding the same title would collide.
_writing = asyncio.Lock()


async def save_popular(ranked: list[tuple[Title, int]]) -> None:
    """Make these the popular list, most peers first, in one transaction."""

    async def write(db: AsyncSession) -> None:
        await db.execute(update(KnownTitle).values(popular_rank=None))
        rows = await _rows(db, [title for title, _ in ranked])
        now = utcnow()
        for rank, (title, peers) in enumerate(ranked):
            row = rows[title.key]
            row.popular_rank, row.peers, row.seen_at = rank, peers, now

    await _write(write)


async def load_popular() -> list[Title]:
    """The popular list as last saved, or empty."""
    query = (
        select(KnownTitle)
        .where(KnownTitle.popular_rank.is_not(None))
        .order_by(KnownTitle.popular_rank)
    )
    return await _read(
        lambda db: db.scalars(query), lambda rows: [_title(r) for r in rows], []
    )


async def save(titles: list[Title]) -> None:
    """Remember these titles, leaving what the indexers said about them."""
    if titles:
        await _write(lambda db: _rows(db, titles))


async def find(words: list[str]) -> list[tuple[Title, int]]:
    """
    Titles with all these normalized words somewhere in their names, and their
    peers. Looser than a search wants, so the caller checks each one.
    """
    query = (
        select(KnownTitle)
        .where(*(KnownTitle.names.contains(word) for word in words))
        .order_by(KnownTitle.peers.desc(), KnownTitle.title)
        # shortcut: a short term stops at the best-shared, page them if one is missed
        .limit(FIND_LIMIT)
    )
    return await _read(
        lambda db: db.scalars(query),
        lambda rows: [(_title(r), r.peers) for r in rows],
        [],
    )


async def get(keys: list[TitleKey]) -> dict[TitleKey, Title]:
    query = select(KnownTitle).where(_among(keys))
    return await _read(
        lambda db: db.scalars(query),
        lambda rows: {(r.namespace, r.external_id): _title(r) for r in rows},
        {},
    )


async def dates(keys: list[TitleKey]) -> dict[TitleKey, tuple]:
    """(seen_at, missing_at) for each of these that is known."""
    query = select(
        KnownTitle.namespace,
        KnownTitle.external_id,
        KnownTitle.seen_at,
        KnownTitle.missing_at,
    ).where(_among(keys))
    return await _read(
        lambda db: db.execute(query),
        lambda rows: {(r[0], r[1]): (r[2], r[3]) for r in rows},
        {},
    )


async def mark(key: TitleKey, *, seen: bool, at: datetime) -> None:
    """What a check of one title found."""
    values = {"seen_at": at} if seen else {"missing_at": at}
    change = update(KnownTitle).where(_among([key])).values(**values)
    await _write(lambda db: db.execute(change))


async def note_releases(releases: list[ReleaseName]) -> None:
    """
    Mark every known title that any of these releases is of as seen, and raise
    its peers to the most of those that are of no other title: one that fits
    two shows of a name doesn't say which is shared. Never lowers them, since a
    narrow search sees fewer releases.
    """
    by_name: dict[str, list[ReleaseName]] = {}
    for release in releases:
        by_name.setdefault(normal_name(release.name), []).append(release)
    names = list(by_name)

    async def write(db: AsyncSession) -> None:
        now = utcnow()
        # A few at a time: a database only takes so long an OR.
        for start in range(0, len(names), 200):
            some = names[start : start + 200]
            rows = await db.scalars(
                select(KnownTitle).where(or_(*(KnownTitle.names.contains(n) for n in some)))
            )
            # This has every row of each of these names, whatever other names it has.
            named: dict[str, list[tuple[KnownTitle, Title]]] = {}
            for row in rows:
                for name in {normal_name(n) for n in (row.title, *row.aliases)}:
                    named.setdefault(name, []).append((row, _title(row)))
            for name in some:
                for release in by_name[name]:
                    fits = [
                        row
                        for row, title in named.get(name, ())
                        if is_release_of(title, release)
                    ]
                    for row in fits:
                        row.seen_at = now
                        if len(fits) == 1:
                            row.peers = max(row.peers, release.popularity)

    if names:
        await _write(write)


async def prune() -> None:
    """Drop what has gone unused. The popular list stays however old it is."""
    cutoff = utcnow() - KEPT_FOR
    old = delete(KnownTitle).where(
        KnownTitle.popular_rank.is_(None),
        KnownTitle.updated_at < cutoff,
        or_(KnownTitle.seen_at.is_(None), KnownTitle.seen_at < cutoff),
    )
    await _write(lambda db: db.execute(old))


async def _rows(db: AsyncSession, titles: list[Title]) -> dict[tuple, KnownTitle]:
    """The row for each title, added or brought up to date."""
    found = await db.scalars(
        select(KnownTitle).where(_among([title.key for title in titles]))
    )
    rows = {(row.namespace, row.external_id): row for row in found}
    now = utcnow()
    for title in titles:
        row = rows.get(title.key)
        if row is None:
            row = rows[title.key] = KnownTitle(
                namespace=title.namespace, external_id=title.external_id, peers=0
            )
            db.add(row)
        row.kind, row.title, row.year = title.kind, title.title, title.year
        aliases = list(title.aliases)
        if title.is_series:
            # Sonarr alone doesn't say what Shoko taught us a release calls it.
            aliases = list(dict.fromkeys([*aliases, *(row.aliases or [])]))
        names = [normal_name(n) for n in (title.title, *aliases)]
        row.names = " ".join(dict.fromkeys([*names, str(title.year or "")])).strip()
        row.aliases, row.genres = aliases, list(title.genres)
        row.poster_path, row.backdrop_path = title.poster_path, title.backdrop_path
        row.rating, row.overview = title.rating, title.overview
        row.updated_at = now
    return rows


def _among(keys: list[TitleKey]):
    """The rows of these titles."""
    return tuple_(KnownTitle.namespace, KnownTitle.external_id).in_(keys)


def _title(row: KnownTitle) -> Title:
    return Title(
        namespace=row.namespace,
        external_id=row.external_id,
        kind=row.kind,
        title=row.title,
        year=row.year,
        aliases=row.aliases,
        genres=row.genres,
        poster_path=row.poster_path,
        backdrop_path=row.backdrop_path,
        rating=row.rating,
        overview=row.overview,
    )


async def _read(query: Callable[[AsyncSession], Awaitable], shape: Callable, empty):
    try:
        async with AsyncSessionLocal() as db:
            found = shape(await query(db))
            await db.commit()
            return found
    except Exception as e:
        logger.warning(f"Known titles couldn't be read: {e}")
        return empty


async def _write(change: Callable[[AsyncSession], Awaitable]) -> None:
    try:
        async with _writing, AsyncSessionLocal() as db:
            await change(db)
            await db.commit()
    except Exception as e:
        logger.warning(f"Known titles couldn't be saved: {e}")
