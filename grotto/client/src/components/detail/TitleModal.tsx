import { useEffect, useRef, useState } from 'react'
import { ArrowLeft, LoaderCircle, UserRound, X } from 'lucide-react'
import {
  getRecommendedTitlesApiTitlesTitleIdRecommendedGet as getRecommended,
  getTitleAnimeApiTitlesTitleIdAnimeGet as getAnime,
  getTitleApiTitlesTitleIdGet as getTitle,
} from '@/api'
import type { AnimeDetail, TitleCard, TitleDetail as TitleDetailPayload } from '@/api'
import AvailabilityLine from '@/components/detail/AvailabilityLine'
import DetailActions from '@/components/detail/DetailActions'
import DetailFacts from '@/components/detail/DetailFacts'
import EpisodeList from '@/components/detail/EpisodeList'
import TrailerEmbed from '@/components/detail/TrailerEmbed'
import PosterCard from '@/components/PosterCard'
import { useTitleModal } from '@/context/TitleModalContext'
import {
  useAvailabilityWatch,
  useIndexerCheck,
  useTitleState,
} from '@/context/TitleStateContext'
import { artUrl, formatDay, formatRuntime, formatScore } from '@/lib/format'

// How long an anime waits for AniDB's details. They usually take about a second,
// but the first download of one can take half a minute.
const ANIME_WAIT_MS = 5000

/**
 * A title's details, over whatever page is underneath.
 *
 * Rendered once by the app shell and shown whenever the modal context has a
 * target, rather than being a route of its own - see TitleModalContext for
 * why. The page behind it stays mounted the whole time, so closing the modal
 * costs nothing and shows no reload.
 */
export default function TitleModal() {
  const { target } = useTitleModal()
  if (!target) return null
  // Keyed by depth as well as title, so each link of a "More like this" chain
  // is its own panel: it rebuilds rather than animating one title's data into
  // another's layout, and it opens scrolled to the top.
  return (
    <Panel
      key={`${target.depth}-${target.titleId}`}
      titleId={target.titleId}
    />
  )
}

function Panel({ titleId }: { titleId: string }) {
  const { close, back, canGoBack } = useTitleModal()

  // The fetch result carries the request it answers, so "is this loading?"
  // is derived rather than toggled. Changing title mid-flight can't leave
  // the old one on screen, and nothing has to reset state on the way in.
  const requestKey = titleId
  const [result, setResult] = useState<{
    key: string
    title?: TitleDetailPayload
    anime?: AnimeDetail | null
    error?: string
  } | null>(null)
  const [trailerOpen, setTrailerOpen] = useState(false)

  const answered = result?.key === requestKey
  const loading = !answered
  const error = (answered && result?.error) || null
  const title = answered ? (result?.title ?? null) : null

  useEffect(() => {
    let active = true
    const key = titleId

    getTitle({ path: { title_id: titleId } })
      .then(async ({ data, response }) => {
        if (!active) return
        if (data?.kind === 'anime') {
          const details = getAnime({ path: { title_id: titleId } })
            .then((answer) => answer.data ?? null)
            // The page is complete without it.
            .catch(() => null)
          const show = (anime: AnimeDetail | null) => {
            if (active) setResult({ key, title: data, anime })
          }
          const timer = setTimeout(() => show(null), ANIME_WAIT_MS)
          show(await details)
          clearTimeout(timer)
          return
        }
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
  }, [titleId])

  // Escape closes the modal, and the body behind it doesn't scroll while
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

  // The spinner takes focus first, then the window that replaces it, so the
  // title is read out once there is one.
  const focusRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    focusRef.current?.focus({ preventScroll: true })
  }, [loading])

  const backdrop = artUrl(title?.backdrop_path, 'w1280')
  // Kind can't answer this: an anime film and an anime series share one.
  const isSeries = titleId.startsWith('tv-')

  return (
    <div
      className="fixed inset-0 z-70 overflow-y-auto overscroll-contain bg-black/84 px-4 pb-16 pt-10 backdrop-blur-[4px] max-nav:p-0"
      onClick={(event) => {
        if (event.target === event.currentTarget) close()
      }}
    >
      {loading ? (
        <div
          ref={focusRef}
          tabIndex={-1}
          role="status"
          className="pointer-events-none fixed inset-0 grid outline-none place-items-center text-fg"
        >
          <LoaderCircle className="size-9 animate-spin" aria-hidden="true" />
          <span className="sr-only">Loading…</span>
        </div>
      ) : (
        <div
          ref={focusRef}
          tabIndex={-1}
          role="dialog"
          aria-modal="true"
          aria-labelledby="detail-title"
          className="relative mx-auto max-w-[940px] overflow-hidden rounded-xl bg-surface outline-none shadow-[0_30px_80px_rgba(0,0,0,0.8),0_0_0_1px_rgba(255,255,255,0.06)] max-nav:min-h-full max-nav:rounded-none"
        >
          <div className="absolute right-3.5 top-3.5 z-10 flex items-center gap-2">
            {/* Only when this title was opened from another one, because that is
                the only time there is anywhere to go back to. Close dismisses
                the whole chain either way. */}
            {canGoBack && (
              <button
                type="button"
                onClick={back}
                aria-label="Back to the previous title"
                title="Back"
                className="grid size-10 place-items-center rounded-full bg-bg/80 text-fg transition-colors hover:bg-bg"
              >
                <ArrowLeft className="size-5" aria-hidden="true" />
              </button>
            )}
            <button
              type="button"
              onClick={close}
              aria-label="Close"
              title="Close"
              className="grid size-10 place-items-center rounded-full bg-bg/80 text-fg transition-colors hover:bg-bg"
            >
              <X className="size-5" aria-hidden="true" />
            </button>
          </div>

          {error && (
            <div className="px-9 py-24 text-center">
              <h2 id="detail-title" className="font-display text-2xl font-semibold">
                {error}
              </h2>
              {/* A title that wouldn't load is worth stepping back from when
                  there is something to step back to, rather than losing the
                  title you were reading to get here. */}
              <button
                type="button"
                onClick={canGoBack ? back : close}
                className="mt-5 rounded-card bg-fg px-5 py-2.5 font-semibold text-bg"
              >
                {canGoBack ? 'Back' : 'Close'}
              </button>
            </div>
          )}

          {title && !error && (
            <Body
              title={title}
              anime={result?.anime ?? null}
              isSeries={isSeries}
              backdrop={backdrop}
              onPlayTrailer={() => setTrailerOpen(true)}
            />
          )}
        </div>
      )}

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

/**
 * The loaded title itself.
 *
 * Split out so the availability hooks only run once there is a title to run
 * them against, rather than being guarded on every line.
 */
function Body({
  title,
  anime,
  isSeries,
  backdrop,
  onPlayTrailer,
}: {
  title: TitleDetailPayload
  anime: AnimeDetail | null
  isSeries: boolean
  backdrop: string | null
  onPlayTrailer: () => void
}) {
  // Requesting the title from here changes its badge and its availability
  // line without a refetch, and a download in progress keeps its percentage
  // current, so both read the shared store rather than the payload.
  const { resolve } = useTitleState()
  const { availability, status, indexer } = resolve(title)
  useAvailabilityWatch(title)
  const requestedOn = formatDay(title.requested_at)
  // Being looked at, so it goes to the front of the queue.
  useIndexerCheck([title], { limit: 1, opened: title.title_id })

  return (
    <>
      <div className="relative flex min-h-[420px] items-end max-nav:h-[58vh] max-nav:min-h-0">
        {backdrop && (
          <img src={backdrop} alt="" className="absolute inset-0 size-full object-cover" />
        )}
        <div className="absolute inset-0 bg-linear-to-t from-surface via-surface/72 to-transparent" />

        <div className="relative z-2 w-full px-9 pb-7 max-nav:px-4 max-nav:pb-4">
          <AvailabilityLine
            availability={availability}
            indexer={indexer}
            isSeries={isSeries}
          />
          {requestedOn && (
            <p className="mb-2.5 flex items-center gap-1.5 text-[13px] font-medium text-fg-2">
              <UserRound className="size-3.5 text-accent" aria-hidden="true" />
              You requested this on {requestedOn}
            </p>
          )}
          <h2
            id="detail-title"
            className="mb-4 font-display text-[clamp(30px,4.4vw,50px)] font-bold leading-none tracking-[-0.01em]"
          >
            {title.title}
          </h2>
          <DetailActions
            title={title}
            isSeries={isSeries}
            hasTrailer={Boolean(title.trailer_key)}
            onPlayTrailer={onPlayTrailer}
          />
        </div>
      </div>

      <div className="grid grid-cols-[minmax(0,1.9fr)_minmax(0,1fr)] gap-9 px-9 pb-7 pt-1 max-nav:grid-cols-1 max-nav:gap-4 max-nav:px-4">
        <div>
          <MetaLine title={title} isSeries={isSeries} />
          {title.overview && (
            <p className="mt-3.5 text-[15.5px] leading-relaxed text-fg-2">{title.overview}</p>
          )}
          {title.odd_length_seasons.length > 0 && (
            <p className="mt-3.5 border-l-2 border-accent pl-2.5 text-[13px] text-muted">
              Season {title.odd_length_seasons.join(', ')} may be from another show with this
              name: the files aren’t the length its episodes should be. Check them in Sonarr.
            </p>
          )}
          {status === 'missing' && (
            <p className="mt-3.5 border-l-2 border-accent pl-2.5 text-[13px] text-muted">
              {isSeries
                ? 'Requesting adds every season to your server and grabs new episodes as they air.'
                : 'Requesting downloads it to your server.'}
            </p>
          )}
        </div>
        <DetailFacts title={title} anime={anime} />
      </div>

      {title.seasons.length > 0 && <EpisodeList title={title} />}

      <Recommended titleId={title.title_id} />
    </>
  )
}

/**
 * "More like this": what TMDB recommends.
 *
 * Last on the page and not waited for, so it can arrive without moving
 * anything. What the indexers have of it is filled in as they are asked.
 */
function Recommended({ titleId }: { titleId: string }) {
  const [items, setItems] = useState<TitleCard[]>([])
  useIndexerCheck(items, { limit: 10 })

  useEffect(() => {
    const controller = new AbortController()
    getRecommended({ path: { title_id: titleId }, signal: controller.signal })
      .then(({ data }) => {
        if (data && !controller.signal.aborted) setItems(data)
      })
      // The page is complete without it.
      .catch(() => {})
    return () => controller.abort()
  }, [titleId])

  if (!items.length) return null

  return (
    <section aria-label="More like this" className="px-9 pb-7 pt-1.5 max-nav:px-4">
      <h3 className="mb-3.5 font-display text-xl font-semibold">More like this</h3>
      <div className="grid grid-cols-[repeat(auto-fill,minmax(128px,1fr))] gap-3.5">
        {items.map((item) => (
          <PosterCard key={item.title_id} item={item} size="compact" />
        ))}
      </div>
    </section>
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
        <span className="text-faint">/ 10</span>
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
