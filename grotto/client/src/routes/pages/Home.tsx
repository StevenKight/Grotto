import { useEffect, useState } from 'react'
import { getHomeApiHomeGet as getHome } from '@/api'
import type { RowsPage } from '@/api'
import HeroCarousel from '@/components/HeroCarousel'
import TitleRow from '@/components/TitleRow'

/**
 * Home: the hero carousel over the rows.
 *
 * Empty rows are dropped rather than rendered as headings with nothing under
 * them. Continue watching, Your requests, and "Because you loved" all come
 * back empty until the slices that fill them, so this is what keeps the page
 * looking finished in the meantime - and what means those slices only have to
 * return data.
 */
export default function Home() {
  const [page, setPage] = useState<RowsPage | null>(null)
  const [error, setError] = useState<string | null>(null)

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
  }, [])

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
