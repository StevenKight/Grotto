import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router'
import {
  browseTitlesApiBrowseKindGet as browseTitles,
  getFeaturedApiBrowseKindFeaturedGet as getFeatured,
} from '@/api'
import type {
  BrowseAvailability,
  BrowseSort,
  RowsPage,
  TitleCard,
  TitleKind,
} from '@/api'
import BrowseFilters, { type BrowseFilterState } from '@/components/BrowseFilters'
import BrowseGrid from '@/components/BrowseGrid'
import CategoryBar, { type CategoryView } from '@/components/CategoryBar'
import HeroCarousel from '@/components/HeroCarousel'
import RowsStatus from '@/components/RowsStatus'
import TitleRow from '@/components/TitleRow'
import { usePlayer } from '@/context/PlayerContext'
import { loadServerFirst } from '@/lib/serverFirst'
import { cn } from '@/lib/utils'

/**
 * Movies, Shows, and Anime - one page, three kinds.
 *
 * All of the state lives in the URL: `/movies?view=browse&genre=Drama&
 * availability=on`. That's what makes a filtered grid something you can link
 * to, Back a way out of Browse all rather than off the page, and a reload
 * land where you were. Nothing here is held in component state that someone
 * might expect to survive a refresh.
 */

const SORTS: BrowseSort[] = ['added', 'rating', 'year', 'az']
const AVAILABILITIES: BrowseAvailability[] = ['all', 'on', 'coming', 'not']

export default function CategoryPage({
  kind,
  title,
}: {
  kind: TitleKind
  title: string
}) {
  const [params, setParams] = useSearchParams()

  // Upcoming is in the view switch but disabled until the calendar slice, so
  // a URL asking for it falls back rather than rendering a blank page.
  const requested = params.get('view')
  const view: CategoryView = requested === 'browse' ? 'browse' : 'featured'

  const filters: BrowseFilterState = {
    availability: pick(params.get('availability'), AVAILABILITIES, 'all'),
    genre: params.get('genre'),
    sort: pick(params.get('sort'), SORTS, 'added'),
    audio: params.get('audio') === 'dub' ? 'dub' : 'any',
  }

  const setView = useCallback(
    (next: CategoryView) => {
      if (next === 'upcoming') return
      const updated = new URLSearchParams(params)
      if (next === 'featured') {
        // Featured has no filters, so leaving them in the URL would make
        // Back land on a grid filtered by something invisible.
        updated.delete('view')
        for (const key of ['genre', 'availability', 'sort', 'audio']) {
          updated.delete(key)
        }
      } else {
        updated.set('view', 'browse')
      }
      setParams(updated)
    },
    [params, setParams],
  )

  const setFilters = useCallback(
    (next: Partial<BrowseFilterState>) => {
      const updated = new URLSearchParams(params)
      updated.set('view', 'browse')
      for (const [key, value] of Object.entries(next)) {
        if (!value || value === 'all' || value === 'any' || value === 'added') {
          updated.delete(key)
        } else {
          updated.set(key, String(value))
        }
      }
      setParams(updated)
    },
    [params, setParams],
  )

  return (
    <>
      <CategoryBar
        title={title}
        view={view}
        onViewChange={setView}
        alwaysSolid={view === 'browse'}
      />

      {view === 'featured' ? (
        <FeaturedView kind={kind} />
      ) : (
        <BrowseView
          kind={kind}
          filters={filters}
          onFiltersChange={setFilters}
          onClearFilters={() =>
            setFilters({ availability: 'all', genre: null, audio: 'any' })
          }
        />
      )}
    </>
  )
}

/** The hero plus the rows, each row linking into the grid it's a slice of. */
function FeaturedView({ kind }: { kind: TitleKind }) {
  // The result carries the request it answers, so "is this loading?" is
  // derived rather than toggled. Switching category mid-flight can't leave
  // the old page on screen, and nothing has to reset state on the way in.
  const [result, setResult] = useState<{
    key: TitleKind
    page?: RowsPage
    partial?: boolean
    error?: string
  } | null>(null)
  const { watchedVersion } = usePlayer()

  useEffect(() => {
    return loadServerFirst<RowsPage>(
      (indexers) => getFeatured({ path: { kind }, query: { indexers } }),
      (page, partial) =>
        setResult((current) =>
          partial && current?.key === kind && current.page
            ? current
            : { key: kind, page, partial },
        ),
      () =>
        setResult((current) =>
          current?.key === kind && current.page
            ? { ...current, partial: false }
            : { key: kind, error: "This page couldn't be loaded right now." },
        ),
    )
    // Re-read after the player closes: this page has its own Continue
    // watching row. The key stays the same across that refetch, so the
    // current rows stay on screen until the new ones land rather than
    // flashing back to "Loading…".
  }, [kind, watchedVersion])

  const answered = result?.key === kind
  if (!answered) return <Notice>Loading…</Notice>
  if (result?.error) return <Notice>{result.error}</Notice>

  const page = result.page!
  const rows = page.rows.filter((row) => row.items.length > 0)

  return (
    <>
      <HeroCarousel slides={page.hero} underCategoryBar />
      <div className={cn('relative z-2 pb-12', page.hero.length > 0 ? '-mt-16' : 'pt-[var(--cat-bar-h)]')}>
        {rows.map((row) => (
          <TitleRow key={row.id} row={row} seeAllTo={seeAllTo(row.genre, row.availability)} />
        ))}
        <RowsStatus loading={result.partial ?? false} empty={!rows.length} />
      </div>
    </>
  )
}

/** The sticky filter bar over the grid, paged with Load more. */
function BrowseView({
  kind,
  filters,
  onFiltersChange,
  onClearFilters,
}: {
  kind: TitleKind
  filters: BrowseFilterState
  onFiltersChange: (next: Partial<BrowseFilterState>) => void
  onClearFilters: () => void
}) {
  // Any filter change is a different grid, not more of this one, so the key
  // the result is tagged with includes every filter: a stale response can't
  // be appended to the wrong grid, and the pages reset without an effect
  // having to clear them.
  const filterKey = `${kind}:${filters.availability}:${filters.genre}:${filters.sort}:${filters.audio}`

  const [result, setResult] = useState<{
    key: string
    items: TitleCard[]
    genres: string[]
    hasMore: boolean
    page: number
    error?: string
  } | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)

  useEffect(() => {
    let active = true
    const key = filterKey

    load(kind, filters, 1).then((data) => {
      if (!active) return
      setResult(
        data
          ? {
              key,
              items: data.items,
              genres: data.genres,
              hasMore: data.has_more,
              page: 1,
            }
          : {
              key,
              items: [],
              genres: [],
              hasMore: false,
              page: 1,
              error: "Those titles couldn't be loaded right now.",
            },
      )
    })

    return () => {
      active = false
    }
    // `filters` is rebuilt from the URL on every render, so it is never
    // referentially equal; filterKey is what actually changed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey, kind])

  const answered = result?.key === filterKey

  async function loadMore() {
    if (!answered || !result) return
    setLoadingMore(true)
    const next = result.page + 1
    const data = await load(kind, filters, next)
    if (data) {
      setResult((current) => {
        // The grid may have been refiltered while this was in flight.
        if (!current || current.key !== filterKey) return current
        const seen = new Set(current.items.map((item) => item.title_id))
        return {
          ...current,
          items: [
            ...current.items,
            ...data.items.filter((item) => !seen.has(item.title_id)),
          ],
          hasMore: data.has_more,
          page: next,
        }
      })
    }
    setLoadingMore(false)
  }

  return (
    <div className="pt-[var(--cat-bar-h)]">
      <BrowseFilters
        state={filters}
        genres={answered ? result.genres : []}
        showAudio={kind === 'anime'}
        onChange={onFiltersChange}
      />

      {!answered ? (
        <Notice>Loading…</Notice>
      ) : result.error ? (
        <Notice>{result.error}</Notice>
      ) : (
        <BrowseGrid
          items={result.items}
          hasMore={result.hasMore}
          loadingMore={loadingMore}
          onLoadMore={loadMore}
          onClearFilters={onClearFilters}
        />
      )}
    </div>
  )
}

async function load(kind: TitleKind, filters: BrowseFilterState, page: number) {
  try {
    const { data } = await browseTitles({
      path: { kind },
      query: {
        availability: filters.availability,
        genre: filters.genre ?? undefined,
        sort: filters.sort,
        audio: filters.audio,
        page,
      },
    })
    return data ?? null
  } catch {
    return null
  }
}

/** Where a Featured row's "See all" link points. */
function seeAllTo(
  genre: string | null | undefined,
  availability: BrowseAvailability | null | undefined,
): string {
  const params = new URLSearchParams({ view: 'browse' })
  if (genre) params.set('genre', genre)
  if (availability && availability !== 'all') params.set('availability', availability)
  return `?${params}`
}

function Notice({ children }: { children: React.ReactNode }) {
  return <p className="gutter-x py-24 text-center text-muted">{children}</p>
}

/** Keep an unknown URL value from reaching the API as a 422. */
function pick<T extends string>(value: string | null, allowed: T[], fallback: T): T {
  return allowed.includes(value as T) ? (value as T) : fallback
}
