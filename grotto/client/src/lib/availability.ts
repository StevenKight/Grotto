import type { Availability, AvailabilityStatus, IndexerState } from '@/api'

/**
 * How each availability status reads on screen.
 *
 * One table, because the status means the same thing on a card badge, a
 * filter chip, and the detail page's availability line. The three differ in
 * how much room they have, not in what they say.
 */

/** The dot colour for a status, as a Tailwind class from the theme tokens. */
export const STATUS_DOT: Record<AvailabilityStatus, string> = {
  ready: 'bg-st-ready',
  partial: 'bg-st-ready',
  downloading: 'bg-st-downloading',
  requested: 'bg-st-requested',
  searching: 'bg-st-requested',
  missing: 'bg-st-missing',
}

/** Statuses whose art is dimmed, because the title isn't on the server. */
export function isOffServer(status: AvailabilityStatus): boolean {
  return status === 'missing'
}

/**
 * Whether the title has something watchable on disk. A show can, while another
 * of its episodes downloads.
 */
export function isPlayable({ status, episodes_have }: Availability): boolean {
  return (
    status === 'ready' ||
    status === 'partial' ||
    (status === 'downloading' && (episodes_have ?? 0) > 0)
  )
}

/**
 * Whether what is on disk is being replaced by a better copy. Only a film is
 * ever ready and part way through a download at once.
 */
export function isUpgrading({ status, progress_pct }: Availability): boolean {
  return status === 'ready' && progress_pct !== null && progress_pct !== undefined
}

/**
 * The short label on a card badge, where there's room for two or three words.
 */
export function badgeLabel(availability: Availability): string {
  const { status, episodes_have, episodes_total, progress_pct } = availability
  switch (status) {
    case 'ready':
      return isUpgrading(availability) ? `Ready · ${progress_pct}%` : 'Ready'
    case 'partial':
      return `${episodes_have ?? 0} / ${episodes_total ?? 0} eps`
    case 'downloading':
      return episodes_total !== null && episodes_total !== undefined
        ? `${episodes_have ?? 0} / ${episodes_total} eps`
        : `${progress_pct ?? 0}%`
    case 'requested':
      return 'Requested'
    case 'searching':
      return 'Searching'
    default:
      return 'Not on server'
  }
}

/**
 * What the indexers say about a title the server hasn't got, or null when
 * there is nothing to add to its server status.
 */
export function indexerBadge(
  status: AvailabilityStatus,
  indexer: IndexerState | null | undefined,
): { label: string; dot: string } | null {
  if (status !== 'missing') return null
  switch (indexer) {
    case 'checking':
      return { label: 'Checking…', dot: 'bg-st-requested motion-safe:animate-pulse' }
    case 'available':
      return { label: 'Available', dot: 'bg-fg' }
    case 'not_found':
      return { label: 'Not found yet', dot: 'bg-st-missing' }
    default:
      return null
  }
}

/**
 * What to say the indexers have, from a card's own state and the one stored
 * since. A card with an answer may be newer than the stored one, so it wins.
 */
export function indexerState(
  card: IndexerState | null | undefined,
  stored: IndexerState | undefined,
): IndexerState | null {
  if (card === 'available' || card === 'not_found') return card
  // A card that arrived "checking" is only said to be while something here is
  // asking, or the pill would pulse for ever.
  return stored ?? (card === 'checking' ? null : (card ?? null))
}

/** Whether a card still needs the indexers asked about it. */
export function needsCheck(item: {
  availability: Availability
  indexer_state?: IndexerState | null
}): boolean {
  return (
    item.availability.status === 'missing' &&
    item.indexer_state !== 'available' &&
    item.indexer_state !== 'not_found'
  )
}

/**
 * The full sentence on the detail page, where the whole point is to say
 * plainly whether you can watch this right now.
 */
export function availabilityLine(
  availability: Availability,
  isSeries: boolean,
): string {
  const { status, episodes_have, episodes_total, progress_pct, quality } = availability

  switch (status) {
    case 'ready':
    case 'partial': {
      if (!isSeries) {
        const line = quality ? `On your server · ${quality}` : 'On your server'
        return isUpgrading(availability) ? `${line} · upgrading ${progress_pct}%` : line
      }
      const have = episodes_have ?? 0
      const total = episodes_total ?? 0
      return have === total && total > 0
        ? `All ${total} episodes on your server`
        : `${have} of ${total} episodes on your server`
    }
    case 'downloading':
      return episodes_total !== null && episodes_total !== undefined
        ? `Downloading · ${episodes_have ?? 0} of ${episodes_total} episodes ready`
        : `Downloading · ${progress_pct ?? 0}%`
    case 'requested':
      return 'Requested'
    case 'searching':
      return 'Requested · searching for a release'
    default:
      return 'Not on your server'
  }
}
