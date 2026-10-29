import { useEffect, useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router'
import { listLibraryApiMediaLibraryGet as listLibrary } from '@/api'
import type { MediaResultResponse, TitleKind } from '@/api'
import { titlePath } from '@/lib/titlePath'

/**
 * A way into the detail page before there is a real one.
 *
 * Home, the category pages, and search all open titles, and all three are
 * later slices. Until then this is how the detail page gets opened against
 * real data. It's deliberately plain and deliberately not in the nav: the
 * browse slice deletes it.
 *
 * Everything is linked by TMDB id, which is the only id the detail page
 * takes. Radarr stores one; Sonarr stores a TVDB id and, on recent
 * versions, a TMDB id alongside it. A series on an older Sonarr has no TMDB
 * id to link to and says so rather than offering a link that 404s.
 */
export default function Dev() {
  const [items, setItems] = useState<MediaResultResponse[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let active = true

    listLibrary()
      .then(({ data, error: failure }) => {
        if (!active) return
        if (failure || !data) {
          setError('Sonarr and Radarr could not be reached.')
          return
        }
        setItems(data)
      })
      .catch(() => active && setError('Sonarr and Radarr could not be reached.'))
      .finally(() => active && setLoading(false))

    return () => {
      active = false
    }
  }, [])

  const movies = items.filter((item) => item.media_type === 'movie')
  const series = items.filter((item) => item.media_type !== 'movie')

  return (
    <section className="gutter-x pb-16 pt-10">
      <h1 className="font-display text-[clamp(28px,4vw,44px)] font-bold leading-tight tracking-[-0.01em]">
        Library
      </h1>
      <p className="mt-3 max-w-2xl text-base text-muted">
        What Sonarr and Radarr have. Open one to see its detail page.
      </p>

      <OpenByIdForm />

      {loading && <p className="mt-8 text-muted">Loading…</p>}
      {error && <p className="mt-8 text-muted">{error}</p>}

      {!loading && !error && (
        <>
          <LibrarySection title="Movies" items={movies} kind="movie" />
          <LibrarySection title="Shows" items={series} kind="show" />
        </>
      )}
    </section>
  )
}

function LibrarySection({
  title,
  items,
  kind,
}: {
  title: string
  items: MediaResultResponse[]
  kind: TitleKind
}) {
  return (
    <>
      <h2 className="mt-10 font-display text-lg font-semibold">
        {title} <span className="font-normal text-faint">({items.length})</span>
      </h2>
      <ul className="mt-3 grid gap-1">
        {items.map((item) =>
          item.tmdb_id ? (
            <li key={item.id}>
              <Link
                to={titlePath(item.tmdb_id, kind)}
                className="flex items-baseline gap-3 rounded-card px-3 py-2 hover:bg-white/5"
              >
                <span className="font-medium">{item.title}</span>
                <span className="text-sm text-muted">{item.year}</span>
                <span className="ml-auto text-xs text-faint">tmdb {item.tmdb_id}</span>
              </Link>
            </li>
          ) : (
            <li key={item.id} className="flex items-baseline gap-3 px-3 py-2">
              <span className="font-medium text-fg-2">{item.title}</span>
              <span className="text-sm text-muted">{item.year}</span>
              <span className="ml-auto text-xs text-faint">
                no tmdb id · tvdb {item.external_id}
              </span>
            </li>
          ),
        )}
        {!items.length && <li className="px-3 text-muted">None.</li>}
      </ul>
    </>
  )
}

function OpenByIdForm() {
  const navigate = useNavigate()
  const [tmdbId, setTmdbId] = useState('')
  const [kind, setKind] = useState<TitleKind>('show')

  function onSubmit(event: FormEvent) {
    event.preventDefault()
    const id = Number(tmdbId.trim())
    if (Number.isFinite(id) && id > 0) navigate(titlePath(id, kind))
  }

  return (
    <form onSubmit={onSubmit} className="mt-6 flex flex-wrap items-center gap-2">
      <input
        value={tmdbId}
        onChange={(event) => setTmdbId(event.target.value)}
        inputMode="numeric"
        placeholder="TMDB id"
        aria-label="TMDB id"
        className="h-10 w-36 rounded-card border border-line bg-card px-3 text-fg placeholder:text-faint"
      />
      <select
        value={kind}
        onChange={(event) => setKind(event.target.value as TitleKind)}
        aria-label="Kind"
        className="h-10 rounded-card border border-line bg-card px-3 text-fg"
      >
        <option value="movie">Movie</option>
        <option value="show">Show</option>
        <option value="anime">Anime</option>
      </select>
      <button
        type="submit"
        className="h-10 rounded-card bg-fg px-4 font-semibold text-bg hover:bg-white/85"
      >
        Open
      </button>
    </form>
  )
}
