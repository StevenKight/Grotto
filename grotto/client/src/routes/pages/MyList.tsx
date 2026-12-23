import { useCallback, useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { Bookmark, Download, Plus } from 'lucide-react'
import {
  createRequestsApiRequestsBatchPost as requestBatch,
  getMyListApiMeListGet as getMyList,
  removeFromMyListApiMeListTitleIdDelete as removeFromList,
  addToMyListApiMeListTitleIdPut as addToList,
} from '@/api'
import type {
  BrowseAvailability,
  BrowseSort,
  MyListEntry,
  MyListPage,
  TitleKind,
} from '@/api'
import Notice from '@/components/Notice'
import PosterCard from '@/components/PosterCard'
import Rail from '@/components/Rail'
import { usePlayer } from '@/context/PlayerContext'
import { useToast } from '@/context/ToastContext'
import { useTitleState } from '@/context/TitleStateContext'
import { artUrl } from '@/lib/format'
import { cn, pick } from '@/lib/utils'

/**
 * My list: everything saved, with where each title stands on the server.
 *
 * It doubles as a to-request list, which is what the banner at the top is
 * for - a list of things you want to watch is also a list of things the
 * server should probably have. The rail under it answers the question the
 * page is actually opened to ask: did anything turn up?
 *
 * The filters live in the URL, like the browse grid's, so a filtered list can
 * be linked to and survives a reload.
 */

const AVAILABILITIES: BrowseAvailability[] = ['all', 'on', 'coming', 'not']
const SORTS: BrowseSort[] = ['added', 'az', 'rating']
/** The most titles the server takes in one batch. */
const MAX_BATCH = 100
const KINDS: TitleKind[] = ['movie', 'show', 'anime']

const CHIPS: { value: BrowseAvailability; label: string; dot?: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'on', label: 'Ready to watch', dot: 'bg-st-ready' },
  { value: 'coming', label: 'On the way', dot: 'bg-st-downloading' },
  { value: 'not', label: 'Not on server', dot: 'bg-st-missing' },
]

const SORT_LABELS: Record<BrowseSort, string> = {
  added: 'Recently added',
  az: 'A to Z',
  rating: 'Highest rated',
  year: 'Newest release',
}

export default function MyList() {
  const [params, setParams] = useSearchParams()
  const { showToast } = useToast()
  const { apply } = useTitleState()
  const { watchedVersion } = usePlayer()

  const availability = pick(params.get('availability'), AVAILABILITIES, 'all')
  const sort = pick(params.get('sort'), SORTS, 'added')
  const kind = params.get('kind')
  const kindFilter = KINDS.includes(kind as TitleKind) ? (kind as TitleKind) : null

  // Bumped to refetch after something is removed, requested, or undone, so
  // the counts and the banner stay true rather than drifting from the grid.
  const [revision, setRevision] = useState(0)
  const refresh = useCallback(() => setRevision((n) => n + 1), [])

  // `watchedVersion` is in the key so the page re-reads after the player
  // closes: a card here carries a progress bar, and watching something moves
  // it.
  const requestKey = `${availability}:${kindFilter}:${sort}:${revision}:${watchedVersion}`
  const [result, setResult] = useState<{
    key: string
    page?: MyListPage
    error?: string
  } | null>(null)

  useEffect(() => {
    let active = true
    const key = requestKey

    getMyList({
      query: { availability, kind: kindFilter ?? undefined, sort },
    })
      .then(({ data }) => {
        if (!active) return
        setResult(
          data
            ? { key, page: data }
            : { key, error: "Your list couldn't be loaded right now." },
        )
      })
      .catch(
        () =>
          active &&
          setResult({ key, error: "Your list couldn't be loaded right now." }),
      )

    return () => {
      active = false
    }
    // The filters are rebuilt from the URL every render, so they are never
    // referentially equal; requestKey is what actually changed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestKey])

  const setFilter = useCallback(
    (next: Record<string, string | null>) => {
      const updated = new URLSearchParams(params)
      for (const [key, value] of Object.entries(next)) {
        if (!value || value === 'all' || value === 'added') updated.delete(key)
        else updated.set(key, value)
      }
      setParams(updated)
    },
    [params, setParams],
  )

  /**
   * Removing from this page is not the same gesture as removing from a card
   * elsewhere: the title leaves the page, so it needs an Undo that puts it
   * back where it was rather than at the top.
   */
  const remove = useCallback(
    async (entry: MyListEntry) => {
      apply(entry.title_id, { in_my_list: false })
      try {
        await removeFromList({
          path: { title_id: entry.title_id },
          throwOnError: true,
        })
      } catch {
        apply(entry.title_id, { in_my_list: true })
        showToast("That couldn't be removed from your list. Try again in a moment.")
        return
      }
      refresh()
      showToast(
        <>
          Removed <strong>{entry.title}</strong> from your list.
        </>,
        {
          undo: async () => {
            apply(entry.title_id, { in_my_list: true })
            try {
              await addToList({
                path: { title_id: entry.title_id },
                // The original save date, so an undone removal doesn't
                // reorder a list sorted by when things were saved.
                query: { added_at: entry.added_at },
                throwOnError: true,
              })
            } catch {
              apply(entry.title_id, { in_my_list: false })
              showToast("That couldn't be put back. Try again in a moment.")
              return
            }
            refresh()
          },
        },
      )
    },
    [apply, refresh, showToast],
  )

  const answered = result?.key === requestKey
  if (!answered) return <Notice>Loading…</Notice>
  if (result?.error) return <Notice>{result.error}</Notice>

  const page = result.page!

  if (!page.counts.all && !kindFilter && availability === 'all') {
    return <EmptyList />
  }

  // The rail is news about the list as a whole, so it only makes sense with
  // nothing filtered - under a chip it would sit above a grid it contradicts.
  const showArrivals =
    page.arrivals.length > 0 && availability === 'all' && !kindFilter

  return (
    <div className="pb-12 pt-6">
      {page.requestable.length > 0 && (
        <RequestAllBanner
          page={page}
          onRequested={refresh}
        />
      )}

      {showArrivals && (
        <section aria-labelledby="arrivals-heading" className="mb-[clamp(18px,3vw,34px)]">
          <div className="flex items-baseline gap-3 px-[var(--gutter)]">
            <h2
              id="arrivals-heading"
              className="font-display text-[clamp(17px,1.6vw,21px)] font-semibold leading-tight"
            >
              Now on your server
            </h2>
            <span className="text-[13px] text-muted">Arrived since you saved them</span>
          </div>
          <Rail label="Now on your server">
            {page.arrivals.map((entry) => (
              <PosterCard
                key={entry.title_id}
                item={entry}
                size="rail"
                onRemoveFromList={() => remove(entry)}
              />
            ))}
          </Rail>
        </section>
      )}

      <div className="sticky top-[var(--nav-h)] z-40 mb-1 flex flex-wrap items-center gap-x-3 gap-y-2.5 bg-bg px-[var(--gutter)] pb-4 pt-2.5 max-nav:static">
        <div role="group" aria-label="Availability" className="flex flex-wrap gap-1.5">
          {CHIPS.map((chip) => (
            <button
              key={chip.value}
              type="button"
              aria-pressed={availability === chip.value}
              onClick={() => setFilter({ availability: chip.value })}
              className={cn(
                'inline-flex h-9 items-center gap-[7px] rounded-full border px-3.5 text-[13px] font-medium transition-colors',
                availability === chip.value
                  ? 'border-fg bg-fg text-bg'
                  : 'border-line bg-surface text-fg-2 hover:border-white/25 hover:text-fg',
              )}
            >
              {chip.dot && (
                <i aria-hidden="true" className={cn('size-[7px] rounded-full', chip.dot)} />
              )}
              {chip.label}
              <span
                className={cn(
                  'text-[11.5px] font-semibold',
                  availability === chip.value ? 'text-bg/65' : 'text-faint',
                )}
              >
                {countFor(page, chip.value)}
              </span>
            </button>
          ))}
        </div>

        <Select
          label="Type"
          value={kindFilter ?? 'all'}
          options={[
            { value: 'all', label: 'All types' },
            { value: 'movie', label: `Movies (${page.kind_counts.movie})` },
            { value: 'show', label: `Shows (${page.kind_counts.show})` },
            { value: 'anime', label: `Anime (${page.kind_counts.anime})` },
          ]}
          onChange={(value) => setFilter({ kind: value === 'all' ? null : value })}
        />

        <Select
          label="Sort by"
          value={sort}
          options={SORTS.map((value) => ({ value, label: SORT_LABELS[value] }))}
          onChange={(value) => setFilter({ sort: value })}
        />

        <span className="ml-auto text-[13px] text-muted max-nav:ml-0">
          {page.items.length} {page.items.length === 1 ? 'title' : 'titles'}
        </span>
      </div>

      {page.items.length ? (
        <div className="grid grid-cols-[repeat(auto-fill,minmax(var(--poster-w),1fr))] gap-x-3 gap-y-5.5 px-[var(--gutter)] pt-1">
          {page.items.map((entry) => (
            <PosterCard
              key={entry.title_id}
              item={entry}
              onRemoveFromList={() => remove(entry)}
            />
          ))}
        </div>
      ) : (
        <div className="px-[var(--gutter)] py-18 text-center text-muted">
          <h3 className="mb-1.5 font-display text-xl font-semibold text-fg">
            Nothing here with these filters
          </h3>
          <p className="mb-4.5">Try another type, or show everything on your list.</p>
          <button
            type="button"
            onClick={() => setFilter({ availability: null, kind: null })}
            className="inline-flex h-11.5 items-center rounded-card bg-white/15 px-6 font-semibold text-fg transition-colors hover:bg-white/22"
          >
            Show everything
          </button>
        </div>
      )}
    </div>
  )
}

/**
 * "4 titles on your list aren't on your server. Request them now."
 *
 * The reason My list is worth opening when nothing has arrived. It counts and
 * requests the whole list rather than what's on screen, because it is a
 * statement about the list - the number must not change when a chip is
 * pressed.
 */
function RequestAllBanner({
  page,
  onRequested,
}: {
  page: MyListPage
  onRequested: () => void
}) {
  const { showToast } = useToast()
  const { apply, confirmUnavailable, indexerOf } = useTitleState()
  const [sending, setSending] = useState(false)

  const count = page.requestable.length
  const one = count === 1

  async function requestAll() {
    const unfound = page.requestable.filter((r) => indexerOf(r) === 'not_found').length
    const single = unfound === 1
    if (
      unfound &&
      !(await confirmUnavailable(
        <>
          {unfound} of these {count} {single ? "isn't" : "aren't"} available right now.
          You can still request {single ? 'it' : 'them'}, and{' '}
          {single ? 'it will download if a copy turns up' : 'they will download if copies turn up'}
          , but that could take a while.
        </>,
      ))
    ) {
      return
    }
    setSending(true)
    const titles = page.requestable.map(({ title_id }) => ({ title_id }))
    let requested = 0
    let skipped = 0
    let failed = 0
    try {
      for (let i = 0; i < titles.length && !skipped; i += MAX_BATCH) {
        const { data } = await requestBatch({
          body: { titles: titles.slice(i, i + MAX_BATCH) },
          throwOnError: true,
        })
        for (const request of data.requested) {
          apply(request.title_id, {
            availability: { status: request.availability },
          })
        }
        requested += data.requested.length
        skipped += data.skipped
        failed += data.failed
      }
      // Out of requests, so the batches after that one weren't sent.
      if (skipped) skipped = titles.length - requested - failed
      showToast(summarise(requested, skipped, failed))
      onRequested()
    } catch {
      if (requested) onRequested()
      showToast(
        requested
          ? `${requested} requested, but the rest couldn't be right now. Try again in a moment.`
          : "Those couldn't be requested right now. Try again in a moment.",
      )
    } finally {
      setSending(false)
    }
  }

  return (
    <div className="mx-[var(--gutter)] mb-6 flex items-center gap-4 rounded-xl border border-line bg-surface p-4 max-nav:flex-col max-nav:items-start">
      <div className="flex shrink-0 -space-x-3" aria-hidden="true">
        {page.requestable.slice(0, 3).map((ref) => {
          const poster = artUrl(ref.poster_path)
          return (
            <span
              key={ref.title_id}
              className="size-14 overflow-hidden rounded-[6px] border-2 border-surface bg-card"
            >
              {poster && <img src={poster} alt="" className="size-full object-cover" />}
            </span>
          )
        })}
      </div>

      <p className="min-w-0 flex-1 text-sm leading-relaxed text-fg-2">
        <strong className="font-semibold text-fg">
          {count} {one ? 'title' : 'titles'} on your list {one ? "isn't" : "aren't"} on
          your server.
        </strong>{' '}
        <span>
          Request {one ? 'it' : 'them'} now and {one ? "it'll" : "they'll"} be ready when
          you are.
        </span>
      </p>

      <button
        type="button"
        onClick={requestAll}
        disabled={sending}
        className="inline-flex h-11.5 shrink-0 items-center gap-2 rounded-card bg-accent px-5 font-semibold text-on-accent transition-colors hover:bg-accent-hover disabled:opacity-60"
      >
        <Download className="size-5" aria-hidden="true" />
        {sending ? 'Requesting…' : `Request ${one ? '' : 'all '}${count}`}
      </button>
    </div>
  )
}

/**
 * What a Request all actually did.
 *
 * A list can be longer than a daily quota, so claiming everything went
 * through when some of it didn't would leave somebody waiting for titles
 * nobody asked Sonarr for.
 */
function summarise(requested: number, skipped: number, failed: number): string {
  if (!requested) {
    return skipped
      ? "You've used all your requests for today. Try again tomorrow."
      : "Those titles can't be requested."
  }

  const parts = [
    `Requested ${requested} ${requested === 1 ? 'title' : 'titles'}.`,
    skipped && `${skipped} left for tomorrow — you've used today's requests.`,
    failed && `${failed} couldn't be requested.`,
  ].filter(Boolean)

  return parts.join(' ')
}

function EmptyList() {
  return (
    <div className="mx-auto max-w-[480px] px-[var(--gutter)] py-24 text-center">
      <div className="mx-auto mb-5 grid size-16 place-items-center rounded-full bg-surface text-muted">
        <Bookmark className="size-7" aria-hidden="true" />
      </div>
      <h2 className="mb-2 font-display text-2xl font-semibold">Your list is empty</h2>
      <p className="mb-6 leading-relaxed text-muted">
        Save movies and shows with{' '}
        <Plus className="inline size-4 align-[-2px]" aria-hidden="true" /> to keep track
        of what you want to watch. If something isn&rsquo;t on your server yet, you can
        request it from here.
      </p>
      <Link
        to="/movies"
        className="inline-flex h-11.5 items-center rounded-card bg-accent px-6 font-semibold text-on-accent transition-colors hover:bg-accent-hover"
      >
        Browse movies
      </Link>
    </div>
  )
}

function Select({
  label,
  value,
  options,
  onChange,
}: {
  label: string
  value: string
  options: { value: string; label: string }[]
  onChange: (value: string) => void
}) {
  return (
    <select
      aria-label={label}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      className="h-9 rounded-full border border-line bg-surface px-3 text-[13px] font-medium text-fg-2 transition-colors hover:border-white/25 hover:text-fg"
    >
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </select>
  )
}

function countFor(page: MyListPage, chip: BrowseAvailability): number {
  if (chip === 'not') return page.counts.not_on_server
  return page.counts[chip as 'all' | 'on' | 'coming']
}
