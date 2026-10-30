/**
 * TMDB image URLs and the small formatters that go with them.
 *
 * The API returns TMDB *paths* ("/abc.jpg") rather than URLs, so each slot
 * asks the CDN for the size it actually needs. A poster rail requesting
 * original-size art is the difference between a page that loads and one that
 * doesn't.
 */

const IMAGE_BASE = 'https://image.tmdb.org/t/p'

/** The sizes TMDB serves, per image kind. */
export const POSTER_SIZES = ['w154', 'w185', 'w342', 'w500', 'original'] as const
export const BACKDROP_SIZES = ['w300', 'w780', 'w1280', 'original'] as const
export const STILL_SIZES = ['w92', 'w185', 'w300', 'original'] as const
export const PROFILE_SIZES = ['w45', 'w185', 'h632', 'original'] as const

type ImageSize =
  | (typeof POSTER_SIZES)[number]
  | (typeof BACKDROP_SIZES)[number]
  | (typeof STILL_SIZES)[number]
  | (typeof PROFILE_SIZES)[number]

/**
 * Build a TMDB CDN URL, or null when there's no art.
 *
 * Null rather than a placeholder URL: the caller knows what an empty poster
 * slot should look like, and it isn't a broken image.
 */
export function tmdbImage(path: string | null | undefined, size: ImageSize): string | null {
  if (!path) return null
  return `${IMAGE_BASE}/${size}${path}`
}

/** A youtube-nocookie embed URL for a trailer key. */
export function youtubeEmbed(key: string): string {
  return `https://www.youtube-nocookie.com/embed/${key}?rel=0&modestbranding=1`
}

/** "2h 6m", "47m", or null when the runtime is unknown. */
export function formatRuntime(minutes: number | null | undefined): string | null {
  if (!minutes || minutes <= 0) return null
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  if (!hours) return `${rest}m`
  return rest ? `${hours}h ${rest}m` : `${hours}h`
}

/** "Nov 3", for an episode that hasn't aired yet. */
export function formatAirDate(date: string | null | undefined): string | null {
  if (!date) return null
  const parsed = new Date(`${date}T00:00:00`)
  if (Number.isNaN(parsed.getTime())) return null
  return parsed.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

/** "Mar 2025", for the "Added" fact on the detail page. */
export function formatMonthYear(timestamp: string | null | undefined): string | null {
  if (!timestamp) return null
  const parsed = new Date(timestamp)
  if (Number.isNaN(parsed.getTime())) return null
  return parsed.toLocaleDateString(undefined, { month: 'short', year: 'numeric' })
}

/** "7.4" — TMDB scores are shown to one decimal place everywhere. */
export function formatScore(rating: number | null | undefined): string | null {
  if (rating === null || rating === undefined || rating <= 0) return null
  return rating.toFixed(1)
}

/**
 * "today", "yesterday", "3 days ago", "2 weeks ago", then a date.
 *
 * My list is read in terms of how long ago things happened - you saved this a
 * while back, that turned up yesterday - so it gets relative time up to a
 * month and an actual date after, where "5 weeks ago" stops meaning anything.
 */
export function formatAgo(timestamp: string | null | undefined): string | null {
  if (!timestamp) return null
  const parsed = new Date(timestamp)
  if (Number.isNaN(parsed.getTime())) return null

  // Whole days apart by calendar date, not by elapsed hours: something from
  // 11pm last night is "yesterday" at 9am, not "today".
  const startOfDay = (date: Date) =>
    new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
  const days = Math.round((startOfDay(new Date()) - startOfDay(parsed)) / 86_400_000)

  if (days <= 0) return 'today'
  if (days === 1) return 'yesterday'
  if (days < 7) return `${days} days ago`
  if (days < 28) {
    const weeks = Math.round(days / 7)
    return weeks === 1 ? 'a week ago' : `${weeks} weeks ago`
  }
  return parsed.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}
