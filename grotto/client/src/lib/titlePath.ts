import type { TitleKind } from '@/api'

/**
 * The URL for a title's detail page.
 *
 * `kind` rides along as a query parameter because a TMDB id alone doesn't
 * identify a title - TMDB numbers movies and TV separately - and the API
 * refuses to guess. Every card already knows its kind, so every link can
 * carry it.
 */
export function titlePath(tmdbId: number, kind: TitleKind): string {
  return `/title/${tmdbId}?kind=${kind}`
}
