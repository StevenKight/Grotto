import type { Availability, AvailabilityStatus } from '@/api'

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
  unavailable: 'bg-st-missing',
}

/** Statuses whose art is dimmed, because the title isn't on the server. */
export function isOffServer(status: AvailabilityStatus): boolean {
  return status === 'missing' || status === 'unavailable'
}

/** Whether the title has something watchable on disk. */
export function isPlayable(availability: Availability): boolean {
  return availability.status === 'ready' || availability.status === 'partial'
}

/**
 * The short label on a card badge, where there's room for two or three words.
 */
export function badgeLabel(availability: Availability): string {
  const { status, episodes_have, episodes_total, progress_pct } = availability
  switch (status) {
    case 'ready':
      return 'Ready'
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
    case 'unavailable':
      return 'Unavailable'
    default:
      return 'Not on server'
  }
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
        return quality ? `On your server · ${quality}` : 'On your server'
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
      return "Requested · we'll let you know when it's ready"
    case 'searching':
      return 'Requested · searching for a release'
    case 'unavailable':
      return "Not on your server · can't be requested yet"
    default:
      return 'Not on your server'
  }
}
