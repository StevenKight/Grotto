/**
 * The last few searches, kept in this browser and per user, so two people
 * sharing it don't see each other's.
 */

const LIMIT = 6

const storageKey = (userId: number) => `recent_searches:${userId}`

/** One user's remembered searches, newest first. */
export function recentSearches(userId: number): string[] {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(storageKey(userId)) ?? '[]')
    return Array.isArray(saved) ? saved.filter((q) => typeof q === 'string') : []
  } catch {
    return []
  }
}

function store(userId: number, queries: string[]): string[] {
  try {
    localStorage.setItem(storageKey(userId), JSON.stringify(queries))
  } catch {
    // Storage is full or blocked: the search still ran, it just isn't kept.
  }
  return queries
}

/** Put a search at the top. "the matrix" and "The Matrix" are the same one. */
export function rememberSearch(userId: number, query: string): string[] {
  const term = query.trim()
  if (!term) return recentSearches(userId)
  return store(userId, [term, ...without(userId, term)].slice(0, LIMIT))
}

export function forgetSearch(userId: number, query: string): string[] {
  return store(userId, without(userId, query))
}

export function clearSearches(userId: number): string[] {
  return store(userId, [])
}

function without(userId: number, query: string): string[] {
  return recentSearches(userId).filter((q) => q.toLowerCase() !== query.toLowerCase())
}
