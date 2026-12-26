import type { TitleRow as TitleRowPayload } from '@/api'
import TitleRow from '@/components/TitleRow'

/**
 * A page's rows, top to bottom, with Coming soon beside New on Grotto.
 *
 * Coming soon is usually a few titles, so it takes only the width its posters
 * need and New on Grotto gets the rest. On a phone the two stack.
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
        <div className="nav:flex">
          <div className="min-w-0 flex-1">{draw(rows[0])}</div>
          <div className="nav:max-w-[40%] nav:shrink-0">{draw(rows[1])}</div>
        </div>
      )}
      {(paired ? rows.slice(2) : rows).map(draw)}
    </>
  )
}
