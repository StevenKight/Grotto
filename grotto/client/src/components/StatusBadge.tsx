import type { Availability } from '@/api'
import { badgeLabel, STATUS_DOT } from '@/lib/availability'
import { cn } from '@/lib/utils'

/**
 * The availability pill that sits on a card's artwork.
 *
 * Colour alone never carries the meaning: the dot is paired with a word, so
 * the badge still reads for anyone who can't tell teal from blue.
 */
export default function StatusBadge({
  availability,
  className,
}: {
  availability: Availability
  className?: string
}) {
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full bg-bg/80 px-2 py-1 text-[11px] font-medium text-fg-2 backdrop-blur-sm',
        className,
      )}
    >
      <i
        aria-hidden="true"
        className={cn('size-1.5 shrink-0 rounded-full', STATUS_DOT[availability.status])}
      />
      {badgeLabel(availability)}
    </span>
  )
}
