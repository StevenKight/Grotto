import { Link } from 'react-router'
import { ChevronRight } from 'lucide-react'
import type { TitleRow as TitleRowPayload } from '@/api'
import PosterCard from '@/components/PosterCard'
import Rail from '@/components/Rail'
import StillCard from '@/components/StillCard'

/**
 * One row of the page: a heading, and a rail of cards under it.
 *
 * "See all" goes to Browse all with the row's own filters already applied -
 * a genre row opens that genre, Coming soon opens its chip - so the row is a
 * way into the grid rather than a dead end. Rows with no `seeAllTo` (Home's,
 * which aren't a slice of any one category) just don't show the link.
 *
 * `row.still` picks the card shape. Continue watching sets it: its cards are
 * about an episode you are partway through, which wants a 16:9 still, a
 * progress bar, and how much is left - none of which fits on a poster.
 */
export default function TitleRow({
  row,
  seeAllTo,
}: {
  row: TitleRowPayload
  /** Where "See all" goes, or omitted to hide it. */
  seeAllTo?: string
}) {
  const headingId = `row-${row.id}`

  return (
    <section aria-labelledby={headingId} className="mb-[clamp(18px,3vw,34px)]">
      <div className="flex items-baseline gap-3 px-[var(--gutter)]">
        <h2
          id={headingId}
          className="font-display text-[clamp(17px,1.6vw,21px)] font-semibold leading-tight"
        >
          {row.title}
        </h2>
        {row.subtitle && <span className="text-[13px] text-muted">{row.subtitle}</span>}
        {seeAllTo && (
          <Link
            to={seeAllTo}
            className="group/see ml-auto inline-flex items-center gap-0.5 text-[13px] font-medium whitespace-nowrap text-muted transition-colors hover:text-accent"
          >
            {row.link_label ?? 'See all'}
            <ChevronRight
              className="size-4 transition-transform group-hover/see:translate-x-0.5"
              aria-hidden="true"
            />
          </Link>
        )}
      </div>

      <Rail label={row.title}>
        {row.items.map((item) =>
          row.still ? (
            <StillCard key={`${item.kind}-${item.tmdb_id}`} item={item} />
          ) : (
            <PosterCard key={`${item.kind}-${item.tmdb_id}`} item={item} size="rail" />
          ),
        )}
      </Rail>
    </section>
  )
}
