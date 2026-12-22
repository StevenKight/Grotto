/** Artwork URLs and the small formatters the pages share. */

/**
 * An artwork URL, or null when there's no art.
 *
 * Null rather than a placeholder URL: the caller knows what an empty poster
 * slot should look like, and it isn't a broken image.
 */
export function artUrl(
  path: string | null | undefined,
  size: 'w780' | 'w1280' = 'w780',
): string | null {
  // Radarr links TMDB's full-size originals, which are megabytes each.
  return path?.startsWith('http') ? path.replace('/t/p/original/', `/t/p/${size}/`) : null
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

/** "Mar 2024" from "2024-03" or "2024-03-09", and "2024" when that is all there is. */
export function formatPartialDate(date: string | null | undefined): string | null {
  if (!date) return null
  const [year, month] = date.split('-').map(Number)
  if (!month) return String(year)
  return new Date(year, month - 1).toLocaleDateString(undefined, {
    month: 'short',
    year: 'numeric',
  })
}

/** "7.4" — scores are shown to one decimal place everywhere. */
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
