import { Link } from 'react-router'
import type { TitleCard } from '@/api'
import StatusBadge from '@/components/StatusBadge'
import { isOffServer } from '@/lib/availability'
import { formatScore, tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'
import { titlePath } from '@/lib/titlePath'

/**
 * One title as a poster tile.
 *
 * The shape every surface in the app reuses: rows on Home, the browse grids,
 * search results, My list, and "More like this". It renders a TitleCard
 * straight from the API, so none of those places invents its own idea of
 * what a title looks like.
 *
 * Titles that aren't on the server are dimmed rather than hidden - the point
 * of Grotto is that you can see them and ask for them.
 */
export default function PosterCard({
  item,
  size = 'default',
}: {
  item: TitleCard
  /** `compact` is the smaller tile used inside the detail page. */
  size?: 'default' | 'compact'
}) {
  const poster = tmdbImage(item.poster_path, size === 'compact' ? 'w185' : 'w342')
  const score = formatScore(item.rating)
  const dimmed = isOffServer(item.availability.status)

  return (
    <Link
      to={titlePath(item.tmdb_id, item.kind)}
      className="group block focus-visible:outline-none"
      aria-label={item.title}
    >
      <div
        className={cn(
          'relative aspect-[2/3] overflow-hidden rounded-card bg-card transition-[transform,box-shadow] duration-200',
          'group-hover:scale-[1.04] group-focus-visible:scale-[1.04]',
          'group-hover:shadow-[0_10px_24px_rgba(0,0,0,0.67),0_0_0_1px_rgba(255,255,255,0.25)]',
          'group-focus-visible:shadow-[0_0_0_2px_var(--color-focus)]',
        )}
      >
        {poster ? (
          <img
            src={poster}
            alt=""
            loading="lazy"
            className={cn(
              'size-full object-cover transition-[filter] duration-200',
              dimmed && 'saturate-[0.55] brightness-[0.72]',
            )}
          />
        ) : (
          // No poster on TMDB: the title itself stands in, rather than a
          // broken image or an empty rectangle.
          <div className="grid size-full place-items-center bg-card p-3 text-center font-display text-sm font-semibold text-faint">
            {item.title}
          </div>
        )}
        <StatusBadge availability={item.availability} className="absolute left-1.5 top-1.5" />
      </div>

      <div className="mt-2 truncate text-[13.5px] font-medium text-fg">{item.title}</div>
      <div className="truncate text-xs text-muted">
        {[item.year, score && `★ ${score}`].filter(Boolean).join(' · ')}
      </div>
    </Link>
  )
}
