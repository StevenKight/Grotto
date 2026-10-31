import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { ChevronRight, Search as SearchIcon, X } from 'lucide-react'
import {
  clearSearchesApiMeSearchesDelete as clearSearches,
  forgetSearchApiMeSearchesSearchIdDelete as forgetSearch,
  getPersonApiPeopleTmdbIdGet as getPerson,
  saveSearchApiMeSearchesPost as saveSearch,
  searchApiSearchGet as runSearch,
  searchSuggestionsApiSearchSuggestionsGet as getSuggestions,
} from '@/api'
import type {
  PersonDetail,
  RecentSearchEntry,
  SearchGenre,
  SearchResults,
  SearchSuggestions,
  TitleKind,
  TitleRow,
} from '@/api'
import PosterCard from '@/components/PosterCard'
import PeopleRow from '@/components/search/PeopleRow'
import PersonAvatar from '@/components/search/PersonAvatar'
import SearchStart from '@/components/search/SearchStart'
import TopResult from '@/components/search/TopResult'
import { browseAllPath } from '@/lib/categoryPath'
import { KIND_PAGE_LABEL } from '@/lib/kindLabel'
import { cn } from '@/lib/utils'

/**
 * Search: one box over everything TMDB knows, grouped by what the server has.
 *
 * The state lives in the URL - `/search?q=matrix&type=show&on=1`, and
 * `/search?person=1234` for one person's work - so a search can be linked to,
 * Back steps out of a person rather than off the page, and a reload lands
 * where you were. The only thing held in component state is the text in the
 * box, because that has to keep up with typing; it is written to the URL on a
 * short debounce, which is also what paces the requests.
 *
 * A search is *saved* only when it is finished - Enter, or opening a result -
 * rather than on every keystroke, so the recent list is a list of searches
 * rather than of prefixes.
 */

const TYPES = ['all', 'movie', 'show', 'anime', 'people'] as const
type SearchType = (typeof TYPES)[number]

const TYPE_LABELS: Record<SearchType, string> = {
  all: 'All',
  movie: 'Movies',
  show: 'Shows',
  anime: 'Anime',
  people: 'People',
}

// Long enough that a typed word is one request, short enough that the results
// feel like they are following along.
const DEBOUNCE_MS = 150
// People shown alongside the titles, and under the People chip.
const PEOPLE_IN_ROW = 6
const PEOPLE_ALONE = 24

interface Result {
  key: string
  results?: SearchResults
  person?: PersonDetail
  suggestions?: SearchSuggestions
  error?: string
}

export default function Search() {
  const [params, setParams] = useSearchParams()

  const urlQuery = params.get('q') ?? ''
  const q = urlQuery.trim()
  const personId = Number(params.get('person')) || null
  const type = pick(params.get('type'), TYPES, 'all')
  const onServer = params.get('on') === '1'
  // The API narrows by kind; "all" and "people" are both "don't narrow", and
  // the People chip is the client hiding the titles it already has.
  const kind: TitleKind | undefined =
    type === 'all' || type === 'people' ? undefined : type

  const fieldRef = useRef<HTMLInputElement>(null)
  const [text, setText] = useState(urlQuery)
  // Bumped when the remembered searches change, so the start screen is
  // rebuilt the next time it's shown rather than coming back stale.
  const [revision, setRevision] = useState(0)
  const [result, setResult] = useState<Result | null>(null)

  const requestKey = personId
    ? `person:${personId}`
    : q
      ? `q:${q}:${kind ?? 'all'}:${onServer}`
      : `idle:${revision}`

  useEffect(() => {
    let active = true
    const key = requestKey
    const failed: Result = { key, error: "Search couldn't be loaded right now." }

    async function load(): Promise<Result> {
      if (personId) {
        const { data } = await getPerson({ path: { tmdb_id: personId } })
        return data ? { key, person: data } : failed
      }
      if (q) {
        const { data } = await runSearch({ query: { q, kind, on_server: onServer } })
        return data ? { key, results: data } : failed
      }
      const { data } = await getSuggestions()
      return data ? { key, suggestions: data } : failed
    }

    load()
      .then((loaded) => active && setResult(loaded))
      .catch(() => active && setResult(failed))

    return () => {
      active = false
    }
    // The query parameters are rebuilt from the URL every render; requestKey
    // is what actually changed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestKey])

  // The URL wins over the box: clicking a recent search, opening a person, or
  // pressing Back all put their query in the field.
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
          // Typing is a new search, so it leaves the person view.
          updated.delete('person')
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
  const remember = useCallback((query: string) => {
    const term = query.trim()
    if (!term) return
    saveSearch({ body: { query: term } })
      .then(() => setRevision((n) => n + 1))
      .catch(() => {})
  }, [])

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
      updated.delete('person')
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
    if (!urlQuery && !personId) fieldRef.current?.focus({ preventScroll: true })
    // Only on the way in; refocusing on every query change would fight the
    // person view and the recent-search chips.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const answered = result?.key === requestKey
  const results = answered ? result?.results : undefined
  const person = answered ? result?.person : undefined
  const counts = results?.counts

  /** The search being searched, for the recents - a person's name, or the box. */
  const onAct = useCallback(
    () => remember(person ? person.name : text),
    [person, remember, text],
  )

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
              placeholder="Search titles, people, and genres"
              aria-label="Search"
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

        {/* The chips belong to a query. The person view has its own counts in
            its heading, and the API answers it whole rather than filtered. */}
        {counts && !person && (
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
      ) : person ? (
        <>
          <PersonHead person={person} />
          <Groups groups={person.groups} onOpen={onAct} />
        </>
      ) : results ? (
        <ResultsView
          results={results}
          type={type}
          onServer={onServer}
          onAct={onAct}
          onShowEverything={() => setFilter({ on: null })}
        />
      ) : result?.suggestions ? (
        <SearchStart
          suggestions={result.suggestions}
          onSearch={search}
          onForget={(entry) => forget(entry, result.suggestions!, setResult, requestKey)}
          onClearRecent={() => clearAll(result.suggestions!, setResult, requestKey)}
        />
      ) : null}
    </div>
  )
}

/** Everything a query answered with, in the order the design reads it. */
function ResultsView({
  results,
  type,
  onServer,
  onAct,
  onShowEverything,
}: {
  results: SearchResults
  type: SearchType
  onServer: boolean
  onAct: () => void
  onShowEverything: () => void
}) {
  const peopleOnly = type === 'people'
  const people = peopleOnly || type === 'all' ? results.people : []
  const top = peopleOnly ? null : results.top_result
  const groups = peopleOnly ? [] : results.groups
  const genres = peopleOnly ? [] : results.genres

  const nothing =
    !top && !people.length && !genres.length && !groups.some((g) => g.items.length)

  if (nothing) {
    return (
      <div className="px-[var(--gutter)] py-18 text-center text-muted">
        <h3 className="mb-1.5 font-display text-xl font-semibold text-fg">
          No matches for &ldquo;{results.query}&rdquo;
        </h3>
        <p className="mb-4.5">
          {onServer
            ? 'Nothing on your server matches. Turn off “On my server only” to see what you could request.'
            : 'Check the spelling, or try a title, a person, or a genre.'}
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
      {people.length > 0 && (
        <PeopleRow
          people={people}
          limit={peopleOnly ? PEOPLE_ALONE : PEOPLE_IN_ROW}
          onOpen={onAct}
        />
      )}
      {results.via_person && (
        <h2 className="gutter-x pb-1 pt-2.5 font-display text-[clamp(17px,1.6vw,21px)] font-semibold leading-tight">
          Titles with {results.via_person.name}
        </h2>
      )}
      <Groups groups={groups} onOpen={onAct} />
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
                <PosterCard key={`${item.kind}-${item.tmdb_id}`} item={item} />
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

/** Who you are looking at, and how much of their work is here. */
function PersonHead({ person }: { person: PersonDetail }) {
  return (
    <div className="flex items-center gap-4 px-[var(--gutter)] pb-6 pt-2.5">
      <PersonAvatar
        name={person.name}
        profilePath={person.profile_path}
        className="size-18 text-2xl"
      />
      <div className="min-w-0">
        <h1 className="font-display text-[26px] font-bold leading-tight">
          {person.name}
        </h1>
        <p className="mt-0.5 text-muted">
          {[
            person.role,
            `${person.title_count} ${person.title_count === 1 ? 'title' : 'titles'}`,
            `${person.on_server} on your server`,
          ].join(' · ')}
        </p>
      </div>
      <Link
        to="/search"
        className="ml-auto inline-flex h-9.5 shrink-0 items-center gap-1.5 rounded-card bg-white/12 px-3.5 text-sm font-semibold text-fg transition-colors hover:bg-white/20"
      >
        <X className="size-4" aria-hidden="true" />
        Clear
      </Link>
    </div>
  )
}

/**
 * Forget one remembered search, optimistically.
 *
 * The chip disappears on the press rather than after the round trip, and a
 * failure puts it back - the same bargain every other write in the app makes.
 */
function forget(
  entry: RecentSearchEntry,
  suggestions: SearchSuggestions,
  setResult: (result: Result) => void,
  key: string,
) {
  const kept = suggestions.recent.filter((recent) => recent.id !== entry.id)
  setResult({ key, suggestions: { ...suggestions, recent: kept } })
  forgetSearch({ path: { search_id: entry.id } }).catch(() =>
    setResult({ key, suggestions }),
  )
}

function clearAll(
  suggestions: SearchSuggestions,
  setResult: (result: Result) => void,
  key: string,
) {
  setResult({ key, suggestions: { ...suggestions, recent: [] } })
  clearSearches().catch(() => setResult({ key, suggestions }))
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
