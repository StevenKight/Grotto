import { Check, Download, Info, Play, Plus } from 'lucide-react'
import type { SearchTopResult } from '@/api'
import AvailabilityLine from '@/components/detail/AvailabilityLine'
import { usePlayer } from '@/context/PlayerContext'
import { useTitleModal } from '@/context/TitleModalContext'
import { useAvailabilityWatch, useTitleState } from '@/context/TitleStateContext'
import { isPlayable } from '@/lib/availability'
import { KIND_LABEL } from '@/lib/kindLabel'
import { playLabel } from '@/lib/playback'
import { formatScore, tmdbImage } from '@/lib/tmdb'

/**
 * The card that leads a search: the one title the query probably meant.
 *
 * Given the room a poster tile doesn't have, so it can answer the question
 * outright - what this is, whether you can watch it, and what to press -
 * without anybody having to open the title to find out.
 *
 * Request and the list toggle are the same shared store every other surface
 * writes to, so pressing them here changes the same title's cards below.
 */
export default function TopResult({
  item,
  onAct,
}: {
  item: SearchTopResult
  /** Called when a result is acted on, which commits the search to recents. */
  onAct: () => void
}) {
  const { resolve, toggleList, request } = useTitleState()
  const { open } = useTitleModal()
  const { play } = usePlayer()
  const state = resolve(item)
  useAvailabilityWatch(item)

  const availability = state.availability
  const art = tmdbImage(item.backdrop_path, 'w780') ?? tmdbImage(item.poster_path, 'w500')
  const score = formatScore(item.rating)

  // Opening the title from a search result also commits the query to recents:
  // a search you acted on is one worth remembering.
  const openDetail = () => {
    onAct()
    open(item.tmdb_id, item.kind)
  }

  return (
    <section
      aria-label="Top result"
      className="mx-[var(--gutter)] mb-7.5 mt-1.5 grid max-w-[1100px] grid-cols-[minmax(0,420px)_minmax(0,1fr)] items-center gap-7 rounded-xl border border-line bg-surface p-4 max-nav:grid-cols-1 max-nav:gap-4"
    >
      <button
        type="button"
        onClick={openDetail}
        aria-label={`More about ${item.title}`}
        className="relative flex aspect-video items-end overflow-hidden rounded-lg bg-card p-4 text-left"
      >
        {art && (
          <img src={art} alt="" className="absolute inset-0 size-full object-cover" />
        )}
        <div className="absolute inset-0 bg-linear-to-t from-black/60 to-transparent to-50%" />
        <span className="relative font-display text-[22px] font-extrabold uppercase leading-none tracking-wide text-white drop-shadow-[0_2px_10px_rgba(0,0,0,0.55)]">
          {item.title}
        </span>
      </button>

      <div className="min-w-0">
        <div className="text-[13px] font-semibold tracking-wide text-accent">
          Top result
        </div>

        <h2 className="mb-1 mt-1.5 font-display text-[clamp(24px,2.6vw,34px)] font-bold leading-tight">
          {item.title}
        </h2>

        <div className="text-sm text-fg-2">
          {[item.year, KIND_LABEL[item.kind], item.genres.slice(0, 2).join(', ')]
            .filter(Boolean)
            .join(' · ')}
          {score && <span className="font-semibold text-accent"> · ★ {score}</span>}
        </div>

        <div className="mt-2.5">
          <AvailabilityLine
            availability={availability}
            isSeries={item.kind !== 'movie'}
          />
        </div>

        {item.overview && (
          <p className="mb-4 line-clamp-2 leading-relaxed text-fg-2">{item.overview}</p>
        )}

        <div className="flex flex-wrap items-center gap-2.5">
          {isPlayable(availability) ? (
            <button
              type="button"
              onClick={() => {
                onAct()
                play({
                  tmdbId: item.tmdb_id,
                  kind: item.kind,
                  season: item.kind === 'movie' ? null : (item.progress?.season ?? 1),
                  episode: item.kind === 'movie' ? null : (item.progress?.episode ?? 1),
                  title: item.title,
                  backdropPath: item.backdrop_path,
                })
              }}
              className="inline-flex h-10.5 items-center gap-2 rounded-card bg-accent px-4.5 text-sm font-semibold text-on-accent transition-colors hover:bg-accent-hover"
            >
              <Play className="size-4.5 fill-current" aria-hidden="true" />
              {playLabel(item.progress, item.kind !== 'movie')}
            </button>
          ) : (
            state.status === 'missing' && (
              <button
                type="button"
                onClick={() => {
                  onAct()
                  request({ ...item, status: state.status })
                }}
                className="inline-flex h-10.5 items-center gap-2 rounded-card bg-accent px-4.5 text-sm font-semibold text-on-accent transition-colors hover:bg-accent-hover"
              >
                <Download className="size-4.5" aria-hidden="true" />
                Request
              </button>
            )
          )}

          <button
            type="button"
            onClick={openDetail}
            className="inline-flex h-10.5 items-center gap-2 rounded-card bg-white/12 px-4.5 text-sm font-semibold text-fg transition-colors hover:bg-white/20"
          >
            <Info className="size-4.5" aria-hidden="true" />
            More info
          </button>

          <button
            type="button"
            aria-label={state.in_my_list ? 'Remove from my list' : 'Add to my list'}
            onClick={() => {
              onAct()
              toggleList({ ...item, in_my_list: state.in_my_list })
            }}
            className="grid h-10.5 w-12 place-items-center rounded-card bg-white/12 text-fg transition-colors hover:bg-white/20"
          >
            {state.in_my_list ? (
              <Check className="size-4.5" aria-hidden="true" />
            ) : (
              <Plus className="size-4.5" aria-hidden="true" />
            )}
          </button>
        </div>
      </div>
    </section>
  )
}
