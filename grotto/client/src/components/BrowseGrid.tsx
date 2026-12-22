import type { TitleCard } from '@/api'
import PosterCard from '@/components/PosterCard'

/**
 * Browse all's grid of cards, with Load more under it.
 *
 * A button rather than infinite scroll: it can be reached with a keyboard, it
 * doesn't move the footer out of reach, and it doesn't fetch pages nobody
 * asked for. `hasMore` comes from the API, because the client can't know
 * whether there is another page.
 */
export default function BrowseGrid({
  items,
  hasMore,
  loadingMore,
  onLoadMore,
  onClearFilters,
}: {
  items: TitleCard[]
  hasMore: boolean
  loadingMore: boolean
  onLoadMore: () => void
  onClearFilters: () => void
}) {
  if (!items.length) {
    return (
      <div className="px-[var(--gutter)] py-18 text-center text-muted">
        <h3 className="mb-1.5 font-display text-xl font-semibold text-fg">
          Nothing matches these filters
        </h3>
        <p className="mb-4.5">
          Try a different genre, or include titles that aren&rsquo;t on your server yet.
        </p>
        <button
          type="button"
          onClick={onClearFilters}
          className="inline-flex h-11.5 items-center rounded-card bg-white/15 px-6 font-semibold text-fg transition-colors hover:bg-white/22"
        >
          Clear filters
        </button>
      </div>
    )
  }

  return (
    <>
      <div className="grid grid-cols-[repeat(auto-fill,minmax(var(--poster-w),1fr))] gap-x-3 gap-y-5.5 px-[var(--gutter)] pb-10 pt-1">
        {items.map((item) => (
          <PosterCard key={`${item.kind}-${item.tmdb_id}`} item={item} />
        ))}
      </div>

      {hasMore && (
        <div className="pb-16 text-center">
          <button
            type="button"
            onClick={onLoadMore}
            disabled={loadingMore}
            className="inline-flex h-11.5 items-center rounded-card bg-white/15 px-6 font-semibold text-fg transition-colors hover:bg-white/22 disabled:text-muted"
          >
            {loadingMore ? 'Loading…' : 'Load more'}
          </button>
        </div>
      )}
    </>
  )
}
