import type { Availability, IndexerState } from '@/api'
import StatusBadge from '@/components/StatusBadge'
import { availabilityLine, indexerBadge, STATUS_DOT } from '@/lib/availability'
import { cn } from '@/lib/utils'

/**
 * The one line above the title that says whether you can watch this.
 *
 * It's the first thing on the page because it's the question Grotto exists
 * to answer. A download in progress also gets a bar, since a percentage on
 * its own doesn't read as movement.
 */
export default function AvailabilityLine({
  availability,
  indexer,
  isSeries,
}: {
  availability: Availability
  indexer?: IndexerState | null
  isSeries: boolean
}) {
  // What the indexers say takes over, as the same pill a card carries.
  if (indexerBadge(availability.status, indexer)) {
    return (
      <div className="mb-2.5">
        <StatusBadge availability={availability} indexer={indexer} />
      </div>
    )
  }

  const showBar =
    availability.status === 'downloading' &&
    availability.progress_pct !== null &&
    availability.progress_pct !== undefined &&
    availability.episodes_total === null

  return (
    <div className="mb-2.5 flex items-center gap-2.5 text-[13px] font-medium text-fg-2">
      <i
        aria-hidden="true"
        className={cn('size-[7px] shrink-0 rounded-full', STATUS_DOT[availability.status])}
      />
      {availabilityLine(availability, isSeries)}
      {showBar && (
        <span className="h-[3px] w-30 overflow-hidden rounded-sm bg-white/18">
          <span
            className="block h-full bg-st-downloading"
            style={{ width: `${availability.progress_pct}%` }}
          />
        </span>
      )}
    </div>
  )
}
