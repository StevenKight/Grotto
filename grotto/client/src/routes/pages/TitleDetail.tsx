import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router'
import { X } from 'lucide-react'
import { getTitleApiTitlesTmdbIdGet as getTitle } from '@/api'
import type { TitleDetail as TitleDetailPayload, TitleKind } from '@/api'
import AvailabilityLine from '@/components/detail/AvailabilityLine'
import DetailActions from '@/components/detail/DetailActions'
import DetailFacts from '@/components/detail/DetailFacts'
import EpisodeList from '@/components/detail/EpisodeList'
import TrailerEmbed from '@/components/detail/TrailerEmbed'
import PosterCard from '@/components/PosterCard'
import { useTitleState } from '@/context/TitleStateContext'
import { formatRuntime, formatScore, tmdbImage } from '@/lib/tmdb'

/**
 * The title detail page, shown as a modal over the app.
 *
 * It lives at its own URL (/title/:tmdbId?kind=) rather than in component
 * state, which is what makes Back close it, makes a title linkable, and
 * means a reload lands you where you were.
 *
 * `kind` is required by the API: a TMDB id alone doesn't say whether it
 * means a movie or a series. Arriving without one is a bad link, and the
 * page says so rather than guessing.
 */

const VALID_KINDS: TitleKind[] = ['movie', 'show', 'anime']

export default function TitleDetail() {
  const { tmdbId } = useParams<{ tmdbId: string }>()
  const [searchParams] = useSearchParams()
  const navigate = useNavigate()

  const kindParam = searchParams.get('kind')
  const kind = VALID_KINDS.includes(kindParam as TitleKind)
    ? (kindParam as TitleKind)
    : null
  const id = Number(tmdbId)

  // The fetch result carries the request it answers, so "is this loading?"
  // is derived rather than toggled. Changing title mid-flight can't leave
  // the old one on screen, and nothing has to reset state on the way in.
  const requestKey = `${id}:${kind}`
  const [result, setResult] = useState<{
    key: string
    title?: TitleDetailPayload
    error?: string
  } | null>(null)
  const [trailerOpen, setTrailerOpen] = useState(false)

  const badLink = !kind || !Number.isFinite(id)
  const answered = result?.key === requestKey
  const loading = !badLink && !answered
  const error = badLink
    ? 'That link is missing which kind of title it points at.'
    : (answered && result?.error) || null
  const title = answered ? (result?.title ?? null) : null

  const close = useCallback(() => {
    // Back when there's somewhere to go back to, so the modal behaves like
    // one. A directly opened link has nothing behind it, so it falls out to
    // the app instead of leaving the site.
    if (window.history.state?.idx > 0) navigate(-1)
    else navigate('/', { replace: true })
  }, [navigate])

  useEffect(() => {
    if (!kind || !Number.isFinite(id)) return

    let active = true
    const key = `${id}:${kind}`

    getTitle({ path: { tmdb_id: id }, query: { kind } })
      .then(({ data, response }) => {
        if (!active) return
        setResult(
          data
            ? { key, title: data }
            : {
                key,
                error:
                  response?.status === 404
                    ? "We couldn't find that title."
                    : "That title couldn't be loaded right now.",
              },
        )
      })
      .catch(() => {
        if (active) setResult({ key, error: "That title couldn't be loaded right now." })
      })

    // A response for a title the user has already navigated past is dropped
    // rather than rendered over the one they asked for.
    return () => {
      active = false
    }
  }, [id, kind])

  // Escape closes the page, and the body behind it doesn't scroll while
  // it's open.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') close()
    }
    document.addEventListener('keydown', onKeyDown)
    document.documentElement.style.overflow = 'hidden'
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.documentElement.style.overflow = ''
    }
  }, [close])

  const backdrop = tmdbImage(title?.backdrop_path, 'w1280')
  // Kind alone can't answer this: an anime film and an anime series share a
  // kind. Having seasons, or episode counts from Sonarr, can.
  const isSeries = Boolean(
    title && (title.seasons.length > 0 || title.availability.episodes_total !== null),
  )
  // Requesting the title from this page changes its badge and its
  // availability line without a refetch, so both read the shared store.
  const { resolve } = useTitleState()
  const status = title ? resolve(title).status : 'missing'

  return (
    <div
      className="fixed inset-0 z-70 overflow-y-auto overscroll-contain bg-black/84 px-4 pb-16 pt-10 backdrop-blur-[4px] max-nav:p-0"
      onClick={(event) => {
        if (event.target === event.currentTarget) close()
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="detail-title"
        className="relative mx-auto max-w-[940px] overflow-hidden rounded-xl bg-surface shadow-[0_30px_80px_rgba(0,0,0,0.8),0_0_0_1px_rgba(255,255,255,0.06)] max-nav:min-h-full max-nav:rounded-none"
      >
        <button
          type="button"
          onClick={close}
          aria-label="Close"
          className="absolute right-3.5 top-3.5 z-10 grid size-10 place-items-center rounded-full bg-bg/80 text-fg transition-colors hover:bg-bg"
        >
          <X className="size-5" aria-hidden="true" />
        </button>

        {loading && (
          <p className="px-9 py-24 text-center text-muted" id="detail-title">
            Loading…
          </p>
        )}

        {error && !loading && (
          <div className="px-9 py-24 text-center">
            <h2 id="detail-title" className="font-display text-2xl font-semibold">
              {error}
            </h2>
            <button
              type="button"
              onClick={close}
              className="mt-5 rounded-card bg-fg px-5 py-2.5 font-semibold text-bg"
            >
              Go back
            </button>
          </div>
        )}

        {title && !loading && !error && (
          <>
            <div className="relative flex min-h-[420px] items-end max-nav:h-[58vh] max-nav:min-h-0">
              {backdrop && (
                <img src={backdrop} alt="" className="absolute inset-0 size-full object-cover" />
              )}
              <div className="absolute inset-0 bg-linear-to-t from-surface via-surface/72 to-transparent" />

              <div className="relative z-2 w-full px-9 pb-7 max-nav:px-4 max-nav:pb-4">
                <AvailabilityLine
                  availability={{ ...title.availability, status }}
                  isSeries={isSeries}
                />
                <h2
                  id="detail-title"
                  className="mb-4 font-display text-[clamp(30px,4.4vw,50px)] font-bold leading-none tracking-[-0.01em]"
                >
                  {title.title}
                </h2>
                <DetailActions
                  title={title}
                  hasTrailer={Boolean(title.trailer_key)}
                  onPlayTrailer={() => setTrailerOpen(true)}
                />
              </div>
            </div>

            <div className="grid grid-cols-[minmax(0,1.9fr)_minmax(0,1fr)] gap-9 px-9 pb-7 pt-1 max-nav:grid-cols-1 max-nav:gap-4 max-nav:px-4">
              <div>
                <MetaLine title={title} isSeries={isSeries} />
                {title.overview && (
                  <p className="mt-3.5 text-[15.5px] leading-relaxed text-fg-2">
                    {title.overview}
                  </p>
                )}
                {status === 'missing' && (
                  <p className="mt-3.5 border-l-2 border-accent pl-2.5 text-[13px] text-muted">
                    {isSeries
                      ? 'Requesting adds every season to your server and grabs new episodes as they air.'
                      : "Requesting downloads it to your server. You'll get a notification when it's ready."}
                  </p>
                )}
              </div>
              <DetailFacts title={title} />
            </div>

            {title.seasons.length > 0 && <EpisodeList title={title} />}

            {title.similar.length > 0 && (
              <section aria-labelledby="similar-heading" className="px-9 pb-7 pt-1.5 max-nav:px-4">
                <h3
                  id="similar-heading"
                  className="mb-3.5 font-display text-xl font-semibold"
                >
                  More like this
                </h3>
                <div className="grid grid-cols-[repeat(auto-fill,minmax(128px,1fr))] gap-3.5">
                  {title.similar.map((item) => (
                    <PosterCard key={`${item.kind}-${item.tmdb_id}`} item={item} size="compact" />
                  ))}
                </div>
              </section>
            )}
          </>
        )}
      </div>

      {trailerOpen && title?.trailer_key && (
        <TrailerEmbed
          trailerKey={title.trailer_key}
          title={title.title}
          onClose={() => setTrailerOpen(false)}
        />
      )}
    </div>
  )
}

/** Year · certification · runtime or seasons · score. */
function MetaLine({
  title,
  isSeries,
}: {
  title: TitleDetailPayload
  isSeries: boolean
}) {
  const score = formatScore(title.rating)
  const length = isSeries
    ? title.seasons.length
      ? `${title.seasons.length} season${title.seasons.length > 1 ? 's' : ''}`
      : null
    : formatRuntime(title.runtime)

  const parts: React.ReactNode[] = []
  if (title.year) parts.push(<span key="year">{title.year}</span>)
  if (title.certification) {
    parts.push(
      <span key="cert" className="rounded-xs border border-white/25 px-1.5 py-px text-xs">
        {title.certification}
      </span>,
    )
  }
  if (length) parts.push(<span key="length">{length}</span>)
  if (score) {
    parts.push(
      <span key="score">
        <span className="font-semibold text-accent">{score}</span>{' '}
        <span className="text-faint">TMDB</span>
      </span>,
    )
  }

  return (
    <div className="flex flex-wrap items-center gap-2 text-sm text-fg-2">
      {parts.map((part, index) => (
        <span key={index} className="flex items-center gap-2">
          {index > 0 && <span className="text-faint">·</span>}
          {part}
        </span>
      ))}
    </div>
  )
}
