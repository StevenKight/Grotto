import { Link } from 'react-router'
import { Clock, X } from 'lucide-react'
import type { RecentSearchEntry, SearchSuggestions, TitleCard } from '@/api'
import { useTitleModal } from '@/context/TitleModalContext'
import { useAvailabilityWatch, useTitleState } from '@/context/TitleStateContext'
import { availabilityLine, STATUS_DOT } from '@/lib/availability'
import { browseAllPath } from '@/lib/categoryPath'
import { KIND_LABEL, KIND_PAGE_LABEL } from '@/lib/kindLabel'
import { tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'

/**
 * What the search page shows before anything is typed.
 *
 * Three ways in, in the order they're likely to be useful: what you searched
 * for before, what everyone is watching this week, and - if neither helps -
 * a genre to browse. The popular list carries availability for the same
 * reason every other surface does: the answer to "do we have this" is the
 * point, even in a list you haven't asked for yet.
 */
export default function SearchStart({
  suggestions,
  onSearch,
  onForget,
  onClearRecent,
}: {
  suggestions: SearchSuggestions
  /** Running a remembered search, which counts as searching it again. */
  onSearch: (query: string) => void
  onForget: (entry: RecentSearchEntry) => void
  onClearRecent: () => void
}) {
  return (
    <>
      {suggestions.recent.length > 0 && (
        <section aria-labelledby="recent-heading" className="gutter-x pb-6.5 pt-2.5">
          <div className="mb-3.5 flex items-baseline gap-3">
            <Heading id="recent-heading">Recent searches</Heading>
            <button
              type="button"
              onClick={onClearRecent}
              className="ml-auto text-[13px] text-muted transition-colors hover:text-fg"
            >
              Clear
            </button>
          </div>

          <div className="flex flex-wrap gap-2">
            {suggestions.recent.map((entry) => (
              <span
                key={entry.id}
                className="inline-flex items-center rounded-full border border-line bg-surface transition-colors hover:border-white/25"
              >
                <button
                  type="button"
                  onClick={() => onSearch(entry.query)}
                  className="inline-flex h-9 items-center gap-2 pl-3.5 pr-1.5 text-sm text-fg-2 transition-colors hover:text-fg"
                >
                  <Clock className="size-[15px] text-faint" aria-hidden="true" />
                  {entry.query}
                </button>
                <button
                  type="button"
                  onClick={() => onForget(entry)}
                  aria-label={`Remove ${entry.query} from recent searches`}
                  className="mr-0.75 grid size-7.5 place-items-center rounded-full text-faint transition-colors hover:bg-white/8 hover:text-fg"
                >
                  <X className="size-3.5" aria-hidden="true" />
                </button>
              </span>
            ))}
          </div>
        </section>
      )}

      <div className="grid grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)] items-start max-[1000px]:grid-cols-1">
        <section aria-labelledby="popular-heading" className="gutter-x pb-6.5 pt-2.5">
          <div className="mb-3.5 flex items-baseline gap-3">
            <Heading id="popular-heading">Popular searches</Heading>
            <span className="text-[13px] text-muted">This week on TMDB</span>
          </div>

          <ol className="grid grid-cols-2 gap-x-5 gap-y-1 max-[1400px]:grid-cols-1">
            {suggestions.popular.map((item, index) => (
              <li key={`${item.kind}-${item.tmdb_id}`}>
                <PopularItem item={item} rank={index + 1} />
              </li>
            ))}
          </ol>
        </section>

        <section aria-labelledby="genres-heading" className="gutter-x pb-6.5 pt-2.5">
          <div className="mb-3.5 flex items-baseline gap-3">
            <Heading id="genres-heading">Browse by genre</Heading>
          </div>

          <div className="grid grid-cols-2 gap-2.5">
            {suggestions.genres.map((tile, index) => (
              <Link
                key={`${tile.kind}-${tile.genre}`}
                to={browseAllPath(tile.kind, { genre: tile.genre })}
                // Spread around the wheel so the tiles read as a set rather
                // than as eight shades of the same colour.
                style={{ background: tileGradient((index * 47 + 170) % 360) }}
                className="flex h-21 flex-col justify-end rounded-lg p-4 transition-[transform,box-shadow] hover:-translate-y-0.5 hover:shadow-[0_8px_20px_rgba(0,0,0,0.45)]"
              >
                <b className="font-display text-lg font-bold">{tile.genre}</b>
                <span className="text-[12.5px] text-white/70">
                  {KIND_PAGE_LABEL[tile.kind]}
                </span>
              </Link>
            ))}
          </div>
        </section>
      </div>
    </>
  )
}

/**
 * One ranked popular title: its place in the list, a still, and where it
 * stands on the server.
 */
function PopularItem({ item, rank }: { item: TitleCard; rank: number }) {
  const { resolve } = useTitleState()
  const { availability, status } = resolve(item)
  useAvailabilityWatch(item)
  const { open } = useTitleModal()
  const art = tmdbImage(item.backdrop_path, 'w300') ?? tmdbImage(item.poster_path, 'w185')

  return (
    <button
      type="button"
      onClick={() => open(item.tmdb_id, item.kind)}
      className="-ml-2 flex w-full items-center gap-3 rounded-lg p-2 text-left transition-colors hover:bg-white/4"
    >
      <span className="w-6.5 shrink-0 text-center font-display text-[22px] font-bold text-faint tabular-nums">
        {rank}
      </span>

      <span className="aspect-video w-23 shrink-0 overflow-hidden rounded-[5px] bg-card">
        {art && <img src={art} alt="" loading="lazy" className="size-full object-cover" />}
      </span>

      <span className="grid min-w-0 gap-px">
        <b className="truncate font-semibold">{item.title}</b>
        <span className="truncate text-[12.5px] text-muted">
          {[KIND_LABEL[item.kind], item.genres[0]].filter(Boolean).join(' · ')}
        </span>
        <span className="flex min-w-0 items-center gap-1.5 text-[12.5px] text-muted">
          <i
            aria-hidden="true"
            className={cn('size-1.5 shrink-0 rounded-full', STATUS_DOT[status])}
          />
          <span className="truncate">
            {availabilityLine(availability, item.kind !== 'movie')}
          </span>
        </span>
      </span>
    </button>
  )
}

/** A genre tile's background, from one hue. */
function tileGradient(hue: number): string {
  return [
    `radial-gradient(120% 120% at 100% 0, hsl(${hue} 38% 38%), transparent 60%)`,
    `linear-gradient(160deg, hsl(${hue} 22% 24%), hsl(${hue} 26% 14%))`,
  ].join(', ')
}

function Heading({ id, children }: { id: string; children: React.ReactNode }) {
  return (
    <h2
      id={id}
      className="font-display text-[clamp(17px,1.6vw,21px)] font-semibold leading-tight"
    >
      {children}
    </h2>
  )
}
