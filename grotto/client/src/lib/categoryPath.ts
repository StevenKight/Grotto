import type { BrowseAvailability, TitleKind } from '@/api'

/**
 * Where a kind lives, and how to open its grid with filters already applied.
 *
 * Search leans on this: a genre match is only useful as a link, and the page
 * it links to is the one that already browses a genre properly. The mapping
 * is here rather than in the search page because the row's "See all" links
 * and the genre tiles need the same answer.
 */

export const KIND_PATH: Record<TitleKind, string> = {
  movie: '/movies',
  show: '/shows',
  anime: '/anime',
}

/** Browse all for one kind, with a genre and availability chip pre-selected. */
export function browseAllPath(
  kind: TitleKind,
  filters: { genre?: string | null; availability?: BrowseAvailability | null } = {},
): string {
  const params = new URLSearchParams({ view: 'browse' })
  if (filters.genre) params.set('genre', filters.genre)
  if (filters.availability && filters.availability !== 'all') {
    params.set('availability', filters.availability)
  }
  return `${KIND_PATH[kind]}?${params}`
}
