/** The button under a grid that has another page. */
export default function LoadMore({
  loading,
  onClick,
}: {
  loading: boolean
  onClick: () => void
}) {
  return (
    <div className="pb-16 text-center">
      <button
        type="button"
        onClick={onClick}
        disabled={loading}
        className="inline-flex h-11.5 items-center rounded-card bg-white/15 px-6 font-semibold text-fg transition-colors hover:bg-white/22 disabled:text-muted"
      >
        {loading ? 'Loading…' : 'Load more'}
      </button>
    </div>
  )
}
