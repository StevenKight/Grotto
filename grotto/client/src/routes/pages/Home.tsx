import { useEffect, useState } from 'react'
import { getHomeApiHomeGet as getHome } from '@/api'
import type { RowsPage } from '@/api'
import HeroCarousel from '@/components/HeroCarousel'
import TitleRow from '@/components/TitleRow'
import { usePlayer } from '@/context/PlayerContext'

/**
 * Home: the hero carousel over the rows.
 *
 * Empty rows are dropped rather than rendered as headings with nothing under
 * them. "Because you loved" comes back empty for someone who hasn't rated
 * anything and Continue watching for someone who hasn't watched, so this is
 * what keeps the page looking finished either way.
 *
 * The page re-reads after the player closes. Watching something changes what
 * Home *is* - a title joins or leaves Continue watching, its bar moves - and
 * none of that is derivable on the client.
 */
export default function Home() {
  const [page, setPage] = useState<RowsPage | null>(null)
  const [error, setError] = useState<string | null>(null)
  const { watchedVersion } = usePlayer()

  useEffect(() => {
    let active = true

    getHome()
      .then(({ data }) => {
        if (!active) return
        if (!data) {
          setError("Home couldn't be loaded right now.")
          return
        }
        setPage(data)
      })
      .catch(() => active && setError("Home couldn't be loaded right now."))

    return () => {
      active = false
    }
  }, [watchedVersion])

  if (error) {
    return <p className="gutter-x py-24 text-center text-muted">{error}</p>
  }

  if (!page) {
    return <p className="gutter-x py-24 text-center text-muted">Loading…</p>
  }

  const rows = page.rows.filter((row) => row.items.length > 0)

  return (
    <>
      <HeroCarousel slides={page.hero} />
      {/* Pulled up under the hero's scrim, so the first row's artwork starts
          where the gradient ends rather than after a band of empty page. */}
      <div className="relative z-2 -mt-16 pb-12">
        {rows.map((row) => (
          <TitleRow key={row.id} row={row} />
        ))}
      </div>
    </>
  )
}
