import { UserRound } from 'lucide-react'
import type { Availability, IndexerState } from '@/api'
import { badgeLabel, indexerBadge, STATUS_DOT } from '@/lib/availability'
import { cn } from '@/lib/utils'

/**
 * The availability pill that sits on a card's artwork.
 *
 * Colour alone never carries the meaning: the dot is paired with a word, so
 * the badge still reads for anyone who can't tell teal from blue.
 */
export default function StatusBadge({
  availability,
  indexer,
  requestedByMe,
  className,
}: {
  availability: Availability
  /** What the indexers say, for a title the server hasn't got. */
  indexer?: IndexerState | null
  /** Adds a person icon: this one is on its way because you asked. */
  requestedByMe?: boolean
  className?: string
}) {
  const found = indexerBadge(availability.status, indexer)
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full bg-bg/80 px-2 py-1 text-[11px] font-medium text-fg-2 backdrop-blur-sm',
        className,
      )}
    >
      <i
        aria-hidden="true"
        className={cn(
          'size-1.5 shrink-0 rounded-full',
          found?.dot ?? STATUS_DOT[availability.status],
        )}
      />
      {found?.label ?? badgeLabel(availability)}
      {requestedByMe && (
        <span title="You requested this" className="text-accent">
          <UserRound className="size-3" strokeWidth={2.5} aria-hidden="true" />
          <span className="sr-only">You requested this</span>
        </span>
      )}
    </span>
  )
}
