import type { TitleRow as TitleRowPayload } from '@/api'
import TitleRow from '@/components/TitleRow'

/**
 * A page's rows, top to bottom, with Coming soon beside New on Grotto.
 *
 * Each gets half the page. On a phone the two stack.
 */
export default function TitleRows({
  rows,
  seeAllTo,
}: {
  /** The rows with something in them. */
  rows: TitleRowPayload[]
  /** Where a row's "See all" goes. Omitted, no row has one. */
  seeAllTo?: (row: TitleRowPayload) => string | undefined
}) {
  const paired = rows[0]?.availability === 'on' && rows[1]?.availability === 'coming'
  const draw = (row: TitleRowPayload) => (
    <TitleRow key={row.id} row={row} seeAllTo={seeAllTo?.(row)} />
  )

  return (
    <>
      {paired && (
        <div className="nav:grid nav:grid-cols-2">
          {draw(rows[0])}
          {draw(rows[1])}
        </div>
      )}
      {(paired ? rows.slice(2) : rows).map(draw)}
    </>
  )
}
