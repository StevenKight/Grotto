import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { ChevronRight, Search as SearchIcon, X } from 'lucide-react'
import {
  searchApiSearchGet as runSearch,
  searchSuggestionsApiSearchSuggestionsGet as getSuggestions,
} from '@/api'
import type {
  SearchGenre,
  SearchResults,
  SearchSuggestions,
  TitleKind,
  TitleRow,
} from '@/api'
import LoadMore from '@/components/LoadMore'
import PosterCard from '@/components/PosterCard'
import SearchStart from '@/components/search/SearchStart'
import TopResult from '@/components/search/TopResult'
import { useAuth } from '@/context/AuthContext'
import { useToast } from '@/context/ToastContext'
import { browseAllPath } from '@/lib/categoryPath'
import { KIND_PAGE_LABEL } from '@/lib/kindLabel'
import {
  clearSearches,
  forgetSearch,
  recentSearches,
  rememberSearch,
} from '@/lib/recentSearches'
import { cn } from '@/lib/utils'

/**
 * Search: one box, grouped by what the server has.
 *
 * The state lives in the URL - `/search?q=matrix&type=show&on=1` - so a search
 * can be linked to and a reload lands where you were. The only thing held in
 * component state is the text in the box, because that has to keep up with
 * typing; it is written to the URL on a short debounce, which is also what
 * paces the requests.
 *
 * A search is *saved* only when it is finished - Enter, or opening a result -
 * rather than on every keystroke, so the recent list is a list of searches
 * rather than of prefixes.
 */

const TYPES = ['all', 'movie', 'show', 'anime'] as const
type SearchType = (typeof TYPES)[number]

const TYPE_LABELS: Record<SearchType, string> = {
  all: 'All',
  movie: 'Movies',
  show: 'Shows',
  anime: 'Anime',
}

// Every request searches the indexers, so wait for a pause in typing.
const DEBOUNCE_MS = 500

interface Result {
  key: string
  pages: number
  results?: SearchResults
  suggestions?: SearchSuggestions
  /** Only the server has answered; the indexers are still being searched. */
  partial?: boolean
  error?: string
}

export default function Search() {
  const [params, setParams] = useSearchParams()
  // AppLayout only renders this page for a signed-in user.
  const userId = useAuth().user!.id
  const { showToast } = useToast()

  const urlQuery = params.get('q') ?? ''
  const q = urlQuery.trim()
  const type = pick(params.get('type'), TYPES, 'all')
  const onServer = params.get('on') === '1'
  const kind: TitleKind | undefined = type === 'all' ? undefined : type

  const fieldRef = useRef<HTMLInputElement>(null)
  const [text, setText] = useState(urlQuery)
  const [recent, setRecent] = useState(() => recentSearches(userId))
  const [result, setResult] = useState<Result | null>(null)

  const requestKey = q ? `q:${q}:${kind ?? 'all'}:${onServer}` : 'idle'
  // How far Load more has gone, which a different search starts over.
  const [paged, setPaged] = useState({ key: requestKey, pages: 1 })
  const pages = paged.key === requestKey ? paged.pages : 1

  useEffect(() => {
    let active = true
    // Leaving a search tells the server to drop it, or it would hold up the next.
    const controller = new AbortController()
    const { signal } = controller
    const key = requestKey
    const failed: Result = { key, pages, error: "Search couldn't be loaded right now." }

    // The server answers at once, so show that while the indexers are
    // searched. The full answer includes it, and replaces it.
    let early: Result | undefined
    let done = false
    if (q && !onServer && pages === 1) {
      runSearch({ query: { q, kind, indexers: false }, signal })
        .then(({ data }) => {
          if (!data || done || !active) return
          early = { key, pages, results: data, partial: true }
          setResult(early)
        })
        .catch(() => {})
    }

    async function load(): Promise<Result> {
      if (q) {
        const { data } = await runSearch({
          query: { q, kind, on_server: onServer, pages },
          signal,
        })
        return data ? { key, pages, results: data } : failed
      }
      const { data } = await getSuggestions()
      return data ? { key, pages, suggestions: data } : failed
    }

    load()
      .catch(() => failed)
      .then((loaded) => {
        done = true
        if (!active) return
        if (loaded.error && pages > 1) {
          showToast("More results couldn't be loaded. Try again in a moment.")
          setResult((current) =>
            current?.key === key && current.results ? { ...current, pages } : loaded,
          )
          return
        }
        // What the server had is still worth showing if the rest failed.
        setResult(
          loaded.error && early?.results
            ? { ...early, partial: false, results: { ...early.results, indexers_searched: false } }
            : loaded,
        )
      })

    return () => {
      active = false
      controller.abort()
    }
    // The query parameters are rebuilt from the URL every render; requestKey
    // is what actually changed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestKey, pages])

  // The URL wins over the box: clicking a recent search or pressing Back
  // puts its query in the field.
  useEffect(() => {
    setText(urlQuery)
  }, [urlQuery])

  /** Write the box into the URL, which is what runs the search. */
  const commitText = useCallback(
    (value: string, options?: { replace?: boolean }) => {
      setParams(
        (current) => {
          const updated = new URLSearchParams(current)
          if (value.trim()) updated.set('q', value)
          else updated.delete('q')
          return updated
        },
        { replace: options?.replace ?? true },
      )
    },
    [setParams],
  )

  useEffect(() => {
    if (text === urlQuery) return
    const timer = setTimeout(() => commitText(text), DEBOUNCE_MS)
    return () => clearTimeout(timer)
  }, [text, urlQuery, commitText])

  const setFilter = useCallback(
    (next: Record<string, string | null>) => {
      setParams((current) => {
        const updated = new URLSearchParams(current)
        for (const [key, value] of Object.entries(next)) {
          if (value === null) updated.delete(key)
          else updated.set(key, value)
        }
        return updated
      })
    },
    [setParams],
  )

  /** Remember a finished search: Enter, or opening one of its results. */
  const remember = useCallback(
    (query: string) => setRecent(rememberSearch(userId, query)),
    [userId],
  )

  const search = useCallback(
    (query: string) => {
      setText(query)
      commitText(query, { replace: false })
      remember(query)
    },
    [commitText, remember],
  )

  const clearField = useCallback(() => {
    setText('')
    setParams((current) => {
      const updated = new URLSearchParams(current)
      updated.delete('q')
      return updated
    })
    fieldRef.current?.focus()
  }, [setParams])

  // "/" focuses the box from anywhere on this page. The shell handles it from
  // the other pages by bringing you here.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== '/') return
      const target = event.target as HTMLElement | null
      if (target?.closest('input, textarea, select, [contenteditable]')) return
      event.preventDefault()
      fieldRef.current?.focus()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [])

  // Opening the page with nothing in it: the box is where you were headed.
  useEffect(() => {
    if (!urlQuery) fieldRef.current?.focus({ preventScroll: true })
    // Only on the way in; refocusing on every query change would fight the
    // recent-search chips.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const answered = result?.key === requestKey
  const results = answered ? result?.results : undefined
  const counts = results?.counts

  const onAct = useCallback(() => remember(text), [remember, text])

  return (
    <div className="pb-12">
      <div className="sticky top-[var(--nav-h)] z-40 bg-bg px-[var(--gutter)] pb-3.5 pt-4.5 max-nav:static">
        <form
          role="search"
          onSubmit={(event) => {
            event.preventDefault()
            commitText(text, { replace: false })
            remember(text)
          }}
        >
          <label className="flex h-14 max-w-[920px] items-center gap-3 rounded-[10px] border border-line bg-surface pl-4.5 pr-2 transition-[border-color,box-shadow] focus-within:border-accent focus-within:shadow-[0_0_0_3px_rgba(31,181,165,0.15)] max-nav:h-12.5 max-nav:pl-3.5">
            <SearchIcon className="size-5.5 shrink-0 text-muted" aria-hidden="true" />
            <input
              ref={fieldRef}
              type="search"
              value={text}
              onChange={(event) => setText(event.target.value)}
              onKeyDown={(event) => {
                if (event.key !== 'Escape') return
                event.stopPropagation()
                if (text) clearField()
                else fieldRef.current?.blur()
              }}
              placeholder="Search titles and genres"
              aria-label="Search"
              maxLength={100}
              autoComplete="off"
              spellCheck={false}
              className="h-full min-w-0 flex-1 bg-transparent text-lg font-medium text-fg outline-none placeholder:text-faint [&::-webkit-search-cancel-button]:hidden max-nav:text-base"
            />
            {text && (
              <button
                type="button"
                onClick={clearField}
                aria-label="Clear search"
                className="grid size-10 shrink-0 place-items-center rounded-full text-muted transition-colors hover:bg-white/8 hover:text-fg"
              >
                <X className="size-4.5" aria-hidden="true" />
              </button>
            )}
          </label>
        </form>

        {/* The chips belong to a query. */}
        {counts && (
          <div className="mt-3.5 flex max-w-[920px] flex-wrap items-center gap-x-4 gap-y-2.5">
            <div role="group" aria-label="Type" className="flex flex-wrap gap-1.5">
              {TYPES.map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={type === value}
                  onClick={() => setFilter({ type: value === 'all' ? null : value })}
                  className={cn(
                    'inline-flex h-9 items-center gap-[7px] rounded-full border px-3.5 text-[13px] font-medium transition-colors',
                    type === value
                      ? 'border-fg bg-fg text-bg'
                      : 'border-line bg-surface text-fg-2 hover:border-white/25 hover:text-fg',
                  )}
                >
                  {TYPE_LABELS[value]}
                  <span
                    className={cn(
                      'text-[11.5px] font-semibold tabular-nums',
                      type === value ? 'text-bg/65' : 'text-faint',
                    )}
                  >
                    {counts[value]}
                  </span>
                </button>
              ))}
            </div>

            <button
              type="button"
              role="switch"
              aria-checked={onServer}
              onClick={() => setFilter({ on: onServer ? null : '1' })}
              className="inline-flex items-center gap-2.5 text-[13px] font-medium text-fg-2"
            >
              <span
                aria-hidden="true"
                className={cn(
                  'relative h-5 w-8.5 rounded-full transition-colors',
                  onServer ? 'bg-accent' : 'bg-white/15',
                )}
              >
                <span
                  className={cn(
                    'absolute left-0.75 top-0.75 size-3.5 rounded-full transition-transform',
                    onServer ? 'translate-x-3.5 bg-on-accent' : 'bg-fg',
                  )}
                />
              </span>
              On my server only
            </button>
          </div>
        )}
      </div>

      {!answered ? (
        <Notice>Loading…</Notice>
      ) : result?.error ? (
        <Notice>{result.error}</Notice>
      ) : results ? (
        <ResultsView
          results={results}
          onServer={onServer}
          partial={result?.partial ?? false}
          onAct={onAct}
          onShowEverything={() => setFilter({ on: null })}
          loadingMore={result?.pages !== pages}
          onLoadMore={() => setPaged({ key: requestKey, pages: pages + 1 })}
        />
      ) : result?.suggestions ? (
        <SearchStart
          suggestions={result.suggestions}
          onSearch={search}
          recent={recent}
          onForget={(query) => setRecent(forgetSearch(userId, query))}
          onClearRecent={() => setRecent(clearSearches(userId))}
        />
      ) : null}
    </div>
  )
}

/** Everything a query answered with, in the order the design reads it. */
function ResultsView({
  results,
  onServer,
  partial,
  onAct,
  onShowEverything,
  loadingMore,
  onLoadMore,
}: {
  results: SearchResults
  onServer: boolean
  partial: boolean
  onAct: () => void
  onShowEverything: () => void
  loadingMore: boolean
  onLoadMore: () => void
}) {
  const { top_result: top, groups, genres } = results

  const nothing =
    !top && !genres.length && !groups.some((g) => g.items.length)

  if (nothing && !partial && !results.has_more) {
    return (
      <div className="px-[var(--gutter)] py-18 text-center text-muted">
        <h3 className="mb-1.5 font-display text-xl font-semibold text-fg">
          No matches for &ldquo;{results.query}&rdquo;
        </h3>
        <p className="mb-4.5">
          {onServer
            ? 'Nothing on your server matches. Turn off “On my server only” to see what you could request.'
            : results.indexers_searched
              ? 'Check the spelling, or try a title or a genre.'
              : 'Your indexers couldn’t be searched, so this only checked your server.'}
        </p>
        {onServer && (
          <button
            type="button"
            onClick={onShowEverything}
            className="inline-flex h-11.5 items-center rounded-card bg-white/15 px-6 font-semibold text-fg transition-colors hover:bg-white/22"
          >
            Show everything
          </button>
        )}
      </div>
    )
  }

  return (
    <>
      {genres.length > 0 && <GenreLinks genres={genres} />}
      {top && <TopResult item={top} onAct={onAct} />}
      <Groups groups={groups} onOpen={onAct} />
      <p role="status" className="gutter-x text-center text-muted">
        {partial && <span className="block py-12">Searching your indexers…</span>}
      </p>
      {!results.indexers_searched && (
        <Notice>
          Your indexers couldn&rsquo;t be searched, so this only shows your server.
        </Notice>
      )}
      {results.has_more && <LoadMore loading={loadingMore} onClick={onLoadMore} />}
    </>
  )
}

/**
 * The three grouped grids: on your server, on the way, and not on it yet.
 *
 * A grid rather than a rail, because a search result set has no reason to be
 * scrolled sideways - you are looking for one thing, and seeing all of the
 * candidates at once is the point.
 */
function Groups({ groups, onOpen }: { groups: TitleRow[]; onOpen: () => void }) {
  return (
    <>
      {groups
        .filter((group) => group.items.length > 0)
        .map((group) => (
          <section key={group.id} aria-labelledby={`${group.id}-heading`} className="mb-2">
            <div className="mb-3 flex items-baseline gap-3 px-[var(--gutter)]">
              <h2
                id={`${group.id}-heading`}
                className="font-display text-[clamp(17px,1.6vw,21px)] font-semibold leading-tight"
              >
                {group.title}
              </h2>
              {group.subtitle && (
                <span className="text-[13px] text-muted">{group.subtitle}</span>
              )}
            </div>

            {/* Opening or acting on a result is what finishes a search, so the
                click is caught here rather than wired through every card. */}
            <div
              onClick={onOpen}
              className="grid grid-cols-[repeat(auto-fill,minmax(var(--poster-w),1fr))] gap-x-3 gap-y-5.5 px-[var(--gutter)] pb-6"
            >
              {group.items.map((item) => (
                <PosterCard key={item.title_id} item={item} />
              ))}
            </div>
          </section>
        ))}
    </>
  )
}

/** "Browse all horror movies" — the genre pages a query named. */
function GenreLinks({ genres }: { genres: SearchGenre[] }) {
  return (
    <div className="flex flex-wrap gap-2 px-[var(--gutter)] pb-4.5 pt-1">
      {genres.map((genre) => (
        <Link
          key={`${genre.kind}-${genre.genre}`}
          to={browseAllPath(genre.kind, { genre: genre.genre })}
          className="inline-flex h-8.5 items-center gap-1 rounded-full bg-accent/12 pl-3.5 pr-2 text-[13px] font-semibold text-accent transition-colors hover:bg-accent/20"
        >
          Browse all {genre.genre.toLowerCase()}{' '}
          {KIND_PAGE_LABEL[genre.kind].toLowerCase()}
          <ChevronRight className="size-4" aria-hidden="true" />
        </Link>
      ))}
    </div>
  )
}

function Notice({ children }: { children: React.ReactNode }) {
  return <p className="gutter-x py-24 text-center text-muted">{children}</p>
}

/** Keep an unknown URL value from reaching the API as a 422. */
function pick<T extends string>(
  value: string | null,
  allowed: readonly T[],
  fallback: T,
): T {
  return allowed.includes(value as T) ? (value as T) : fallback
}
