import type { TitleKind } from '@/api'

/**
 * How each kind is named on screen.
 *
 * Singular for a sentence about one title ("Movie · Added 3 days ago"), plural
 * for the page it belongs to ("Browse all horror movies"). Two maps rather
 * than one plus string surgery, because "Anime" is both.
 */

export const KIND_LABEL: Record<TitleKind, string> = {
  movie: 'Movie',
  show: 'Show',
  anime: 'Anime',
}

export const KIND_PAGE_LABEL: Record<TitleKind, string> = {
  movie: 'Movies',
  show: 'Shows',
  anime: 'Anime',
}
