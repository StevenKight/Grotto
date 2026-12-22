import { Link } from 'react-router'
import { Clock, X } from 'lucide-react'
import type { RecentSearchEntry, SearchSuggestions } from '@/api'
import { browseAllPath } from '@/lib/categoryPath'
import { KIND_PAGE_LABEL } from '@/lib/kindLabel'

/**
 * What the search page shows before anything is typed.
 *
 * Two ways in: what you searched for before, and a genre to browse.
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

      {/* shortcut: no popular list (it was TMDB trending), add it back when Prowlarr popularity is wired up */}
      {suggestions.genres.length > 0 && (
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
      )}
    </>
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
