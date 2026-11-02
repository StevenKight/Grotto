import { useEffect, useRef, useState } from 'react'
import { Check, Clock, Download, Film, Play, Plus, ThumbsUp } from 'lucide-react'
import type { TitleDetail } from '@/api'
import Thumbs from '@/components/Thumbs'
import { usePlayer } from '@/context/PlayerContext'
import { RATINGS, useTitleState } from '@/context/TitleStateContext'
import { isPlayable } from '@/lib/availability'
import { playLabel } from '@/lib/playback'
import { cn } from '@/lib/utils'

/**
 * The row of buttons under the title.
 *
 * Which primary button appears is the title's availability: there is nothing
 * to press while something is downloading, so that state is a label rather
 * than a button.
 *
 * Play says "Resume" once the viewer is partway through, and for a series it
 * names the episode it would start - because "Play" on a show you are four
 * episodes into is a question, not an instruction.
 */

function CircleButton({
  label,
  onClick,
  active,
  children,
  ...rest
}: {
  label: string
  onClick: () => void
  active?: boolean
  children: React.ReactNode
} & React.ComponentPropsWithoutRef<'button'>) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      title={label}
      className={cn(
        'grid size-11.5 place-items-center rounded-full border text-fg transition-colors hover:border-white/60 hover:bg-white/8',
        active ? 'border-fg bg-white/10' : 'border-white/25',
      )}
      {...rest}
    >
      {children}
    </button>
  )
}

export default function DetailActions({
  title,
  onPlayTrailer,
  hasTrailer,
  isSeries,
}: {
  title: TitleDetail
  onPlayTrailer: () => void
  hasTrailer: boolean
  /** Decides whether playing needs an episode picked for it. */
  isSeries: boolean
}) {
  const { resolve, toggleList, request } = useTitleState()
  const { play } = usePlayer()
  const state = resolve(title)

  const playable = isPlayable(state.availability)
  const progress = title.progress

  // A series needs an episode. The viewer's progress says which: the one they
  // are partway through, or the one after the one they finished. With no
  // progress at all it is the first episode of the first season - which is
  // what Play means on a show you have never watched.
  const season = isSeries ? (progress?.season ?? title.seasons[0]?.season_number ?? 1) : null
  const episode = isSeries ? (progress?.episode ?? 1) : null

  const label = playLabel(progress, isSeries)

  return (
    <div className="flex flex-wrap items-center gap-2.5">
      {playable ? (
        <button
          type="button"
          onClick={() =>
            play({
              tmdbId: title.tmdb_id,
              kind: title.kind,
              season,
              episode,
              title: title.title,
              backdropPath: title.backdrop_path,
            })
          }
          className="inline-flex h-11.5 items-center gap-2 rounded-card bg-fg px-6 font-semibold text-bg transition-colors hover:bg-white/85"
        >
          <Play className="size-5 fill-current" aria-hidden="true" />
          {label}
        </button>
      ) : state.status === 'missing' ? (
        <button
          type="button"
          onClick={() => request({ ...title, status: state.status })}
          className="inline-flex h-11.5 items-center gap-2 rounded-card bg-fg px-6 font-semibold text-bg transition-colors hover:bg-white/85"
        >
          <Download className="size-5" aria-hidden="true" />
          Request
        </button>
      ) : (
        // Downloading, requested, searching, unavailable: there is nothing
        // to press, so this is a label rather than a button.
        <span className="inline-flex h-11.5 items-center gap-2 rounded-card bg-white/12 px-6 font-semibold text-fg-2">
          {state.status === 'downloading' && (
            <>
              <Download className="size-5" aria-hidden="true" />
              Downloading {state.availability.progress_pct ?? 0}%
            </>
          )}
          {(state.status === 'requested' || state.status === 'searching') && (
            <>
              <Clock className="size-5" aria-hidden="true" />
              Requested
            </>
          )}
          {state.status === 'unavailable' && 'Unavailable'}
        </span>
      )}

      <CircleButton
        label={state.in_my_list ? 'Remove from my list' : 'Add to my list'}
        active={state.in_my_list}
        onClick={() => toggleList({ ...title, in_my_list: state.in_my_list })}
      >
        {state.in_my_list ? (
          <Check className="size-5" aria-hidden="true" />
        ) : (
          <Plus className="size-5" aria-hidden="true" />
        )}
      </CircleButton>

      <RateControl title={title} value={state.my_rating} />

      {hasTrailer && (
        <CircleButton label="Watch trailer" onClick={onPlayTrailer}>
          <Film className="size-5" aria-hidden="true" />
        </CircleButton>
      )}
    </div>
  )
}

/**
 * The thumbs control: one button that opens the four levels.
 *
 * Collapsed rather than four buttons in a row, because rating is the rarest
 * thing on this row and four of them would crowd out Play. The trigger shows
 * the current rating, so the row still says what you thought without being
 * opened.
 *
 * Pressing the level you already chose clears it, which is how the control
 * says "actually, no opinion" without needing a fifth button.
 */
function RateControl({
  title,
  value,
}: {
  title: TitleDetail
  value: number | null
}) {
  const { rate } = useTitleState()
  const [open, setOpen] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)

  // Close on an outside click or Escape. Escape is stopped from bubbling so
  // it closes the popover rather than the whole detail page behind it.
  useEffect(() => {
    if (!open) return

    const onPointerDown = (event: MouseEvent) => {
      if (!wrapRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.stopPropagation()
      setOpen(false)
    }

    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown, true)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown, true)
    }
  }, [open])

  const current = RATINGS.find((rating) => rating.value === value)
  const label = current ? `Your rating: ${current.label}` : 'Rate'

  return (
    <div className="relative" ref={wrapRef}>
      <CircleButton
        label={label}
        active={Boolean(current)}
        aria-haspopup="true"
        aria-expanded={open}
        onClick={() => setOpen((isOpen) => !isOpen)}
      >
        {current ? (
          <Thumbs
            count={current.thumbs}
            down={current.down}
            className="size-5 text-accent"
          />
        ) : (
          <ThumbsUp className="size-5" aria-hidden="true" />
        )}
      </CircleButton>

      {open && (
        <div
          role="group"
          aria-label={`Rate ${title.title}`}
          className="absolute bottom-[calc(100%+8px)] left-1/2 z-10 flex -translate-x-1/2 gap-1 rounded-full border border-line bg-surface p-1.5 shadow-[0_14px_34px_rgba(0,0,0,0.67)]"
        >
          {RATINGS.map((rating) => (
            <button
              key={rating.value}
              type="button"
              aria-pressed={value === rating.value}
              title={rating.label}
              onClick={() => {
                rate({ ...title, my_rating: value }, rating.value)
                setOpen(false)
              }}
              className={cn(
                'grid size-10 place-items-center rounded-full transition-colors',
                value === rating.value
                  ? 'bg-accent text-on-accent'
                  : 'text-fg-2 hover:bg-white/10 hover:text-fg',
              )}
            >
              <Thumbs count={rating.thumbs} down={rating.down} />
              <span className="sr-only">{rating.label}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
