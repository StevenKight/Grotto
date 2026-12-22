import { useEffect, useState } from 'react'
import { getHomeApiHomeGet as getHome } from '@/api'
import type { RowsPage } from '@/api'
import HeroCarousel from '@/components/HeroCarousel'
import RowsStatus from '@/components/RowsStatus'
import TitleRow from '@/components/TitleRow'
import { usePlayer } from '@/context/PlayerContext'
import { loadServerFirst } from '@/lib/serverFirst'
import { cn } from '@/lib/utils'

/**
 * Home: the hero carousel over the rows.
 *
 * Empty rows are dropped rather than rendered as headings with nothing under
 * them. Continue watching comes back empty for someone who hasn't watched
 * anything, so this is what keeps the page looking finished either way.
 *
 * The page re-reads after the player closes. Watching something changes what
 * Home *is* - a title joins or leaves Continue watching, its bar moves - and
 * none of that is derivable on the client.
 */
export default function Home() {
  const [page, setPage] = useState<RowsPage | null>(null)
  const [loading, setLoading] = useState(true)
  const { watchedVersion } = usePlayer()

  useEffect(() => {
    return loadServerFirst<RowsPage>(
      (indexers) => getHome({ query: { indexers } }),
      (data, partial) => {
        // A re-read keeps the whole page up until the whole page is back.
        setPage((current) => (partial && current ? current : data))
        if (!partial) setLoading(false)
      },
      () => setLoading(false),
    )
  }, [watchedVersion])

  if (!page) {
    return (
      <p className="gutter-x py-24 text-center text-muted">
        {loading ? 'Loading…' : "Home couldn't be loaded right now."}
      </p>
    )
  }

  const rows = page.rows.filter((row) => row.items.length > 0)

  return (
    <>
      <HeroCarousel slides={page.hero} />
      {/* Pulled up under the hero's scrim, so the first row's artwork starts
          where the gradient ends rather than after a band of empty page. */}
      <div className={cn('relative z-2 pb-12', page.hero.length > 0 && '-mt-16')}>
        {rows.map((row) => (
          <TitleRow key={row.id} row={row} />
        ))}
        <RowsStatus loading={loading} empty={!rows.length} />
      </div>
    </>
  )
}
