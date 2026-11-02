import type { PlayStart, TitleProgress } from '@/api'

/**
 * The small formatters and lookups the player needs.
 *
 * Kept out of the components because several of them are read in two places
 * at once - the scrub bar and the resume chip both format a timestamp, the
 * episode panel and the end card both describe an episode - and two
 * implementations of the same string is two chances to disagree.
 */

/** "1:23:45" or "4:07" — a clock, shortest form that stays unambiguous. */
export function formatClock(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) seconds = 0
  const whole = Math.floor(seconds)
  const hours = Math.floor(whole / 3600)
  const minutes = Math.floor((whole % 3600) / 60)
  const rest = whole % 60

  const pad = (value: number) => String(value).padStart(2, '0')
  return hours ? `${hours}:${pad(minutes)}:${pad(rest)}` : `${minutes}:${pad(rest)}`
}

/** The caption sizes the settings panel offers, as a CSS font size. */
export const CAPTION_SIZES: Record<string, string> = {
  S: '22px',
  M: '30px',
  L: '40px',
}

export const CAPTION_SIZE_OPTIONS: [string, string][] = [
  ['S', 'Small'],
  ['M', 'Medium'],
  ['L', 'Large'],
]

/** The playback rates the settings panel offers. */
export const SPEED_OPTIONS = [0.75, 1, 1.25, 1.5]

/** How long the end card counts down before the next episode starts. */
export const AUTOPLAY_SECONDS = 10

/**
 * How close to the end the up-next card appears.
 *
 * A file with a credits chapter uses that instead - see `endCardAt` - and this
 * is the fallback for the great majority that have no chapters at all.
 */
export const END_CARD_FALLBACK_SECONDS = 25

/**
 * When the up-next card should appear, in seconds from the start.
 *
 * The credits marker when the file has one, because that is the actual moment
 * the programme ends. Without one, a fixed window before the end - which is a
 * guess, but a cheap one to be wrong about: the card can be dismissed, and it
 * only ever appears during what is almost certainly the credits.
 */
export function endCardAt(payload: PlayStart, duration: number): number {
  const credits = payload.markers.credits_start_s
  if (credits && credits > 0 && credits < duration) return credits
  return Math.max(0, duration - END_CARD_FALLBACK_SECONDS)
}

/**
 * Whether Skip intro should be on screen at this moment.
 *
 * Only inside the intro's own chapter bounds. Most files have no intro marker
 * and never show the button, which is the honest answer - guessing "the first
 * ninety seconds" would put a Skip button over the opening scene of every film
 * on the server.
 */
export function inIntro(payload: PlayStart, position: number): boolean {
  const { intro_start_s: start, intro_end_s: end } = payload.markers
  if (start === null || start === undefined || end === null || end === undefined) {
    return false
  }
  return position >= start && position < end
}

/** "S1 · E4 · Pilot", or the film's "1999 · R". The player's heading. */
export function playerSubheading(payload: PlayStart): string {
  if (payload.season !== null && payload.episode !== null) {
    const parts = [`S${payload.season}`, `E${payload.episode}`]
    if (payload.episode_name) parts.push(payload.episode_name)
    return parts.join(' · ')
  }
  return [payload.year, payload.certification].filter(Boolean).join(' · ')
}

/**
 * Why the next episode can't be played, in words that say what happens next.
 *
 * Returned alongside which action to offer, because the two always agree: a
 * missing episode can be requested, and one that is coming can only be waited
 * for.
 */
export function blockedNextReason(
  next: NonNullable<PlayStart['next_episode']>,
): { reason: string; action: 'request' | 'notify' } {
  switch (next.status) {
    case 'downloading':
      return {
        reason: `It's still downloading (${next.progress_pct ?? 0}%). We'll have it shortly.`,
        action: 'notify',
      }
    case 'upcoming':
      return {
        reason: next.air_date
          ? `It airs ${formatShortDate(next.air_date)}. We'll grab it as soon as it's out.`
          : "It hasn't aired yet. We'll grab it as soon as it's out.",
        action: 'notify',
      }
    default:
      return { reason: "It isn't on your server yet.", action: 'request' }
  }
}

/** "Nov 3" — the same short form the episode rows use. */
export function formatShortDate(date: string): string {
  const parsed = new Date(`${date}T00:00:00`)
  if (Number.isNaN(parsed.getTime())) return date
  return parsed.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

/**
 * What a Play button should say for a title, given where the viewer is.
 *
 * One function because five surfaces ask it - the detail modal, the hero, a
 * card overlay, a still card, and the top search result - and they were
 * disagreeing: a finished film read "Resume" everywhere but the detail modal,
 * which is the one place it read "Watch again".
 *
 * `completed` has to be checked before anything else. A finished title still
 * carries progress (a series needs it to find the next episode), so "has
 * progress" is not the same question as "is partway through".
 */
export function playLabel(
  progress: TitleProgress | null | undefined,
  isSeries: boolean,
): string {
  if (!progress) return 'Play'

  if (!isSeries) {
    // A film you finished: pressing Play means watching it again from the
    // start, and the label should say so rather than promising to resume.
    return progress.completed ? 'Watch again' : 'Resume'
  }

  // A series is never "finished" from a card's point of view - there is
  // either a next episode to play or one to resume.
  if (!progress.episode_label) return progress.up_next ? 'Play next' : 'Resume'
  return progress.up_next
    ? `Play ${progress.episode_label}`
    : `Resume ${progress.episode_label}`
}

/**
 * How much of a card's progress bar to fill, or null for no bar at all.
 *
 * Null in the two cases where a bar would mislead: nothing started, and
 * something finished - a film sitting at 97% looks half-watched when it is
 * done with. Capped at 99 so a bar is never indistinguishable from a full
 * one while there is still something left.
 */
export function watchedFraction(
  progress: TitleProgress | null | undefined,
): number | null {
  if (!progress || progress.completed || progress.up_next) return null
  if (progress.percent <= 0) return null
  return Math.min(progress.percent, 99)
}

/**
 * What a still card's second line says.
 *
 * Three cases, and they are genuinely different things to tell someone: the
 * next episode is waiting, you are partway through this one, or you have
 * barely started.
 */
export function progressSubtitle(progress: TitleProgress): string {
  if (progress.up_next) {
    return progress.episode_name ? `Up next · ${progress.episode_name}` : 'Up next'
  }
  const parts = [progress.episode_name, progress.time_left_label].filter(Boolean)
  return parts.length ? parts.join(' · ') : 'In progress'
}
