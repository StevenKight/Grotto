/** What goes under a page's rows: still looking, or nothing to show at all. */
export default function RowsStatus({
  loading,
  empty,
}: {
  loading: boolean
  empty: boolean
}) {
  return (
    <p role="status" className="gutter-x text-center text-muted">
      {(loading || empty) && (
        <span className="block py-12">
          {loading
            ? 'Finding what’s popular on your indexers…'
            : 'Nothing here yet. Search for something to request.'}
        </span>
      )}
    </p>
  )
}
