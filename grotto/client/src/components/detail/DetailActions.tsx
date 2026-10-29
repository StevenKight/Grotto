import { Clock, Download, Film, Play, Plus, ThumbsUp } from 'lucide-react'
import type { TitleDetail } from '@/api'
import { useToast } from '@/context/ToastContext'
import { isPlayable } from '@/lib/availability'
import { cn } from '@/lib/utils'

/**
 * The row of buttons under the title.
 *
 * Every one of these is inert for now: playback is the streaming slice,
 * requests and ratings are the requests slice. They render anyway, in the
 * states the design gives them, because the point of the detail page is that
 * it tells you what you *could* do with a title — and because a page that
 * grows buttons later looks unfinished now.
 *
 * Inert means a toast, not a dead click: a button that visibly does nothing
 * reads as broken.
 */

const COMING_SOON = 'Coming soon.'

function CircleButton({
  label,
  onClick,
  children,
}: {
  label: string
  onClick: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      title={label}
      className="grid size-11.5 place-items-center rounded-full border border-white/25 text-fg transition-colors hover:border-white/60 hover:bg-white/8"
    >
      {children}
    </button>
  )
}

export default function DetailActions({
  title,
  onPlayTrailer,
  hasTrailer,
}: {
  title: TitleDetail
  onPlayTrailer: () => void
  hasTrailer: boolean
}) {
  const { showToast } = useToast()
  const soon = () => showToast(COMING_SOON)

  const playable = isPlayable(title.availability)
  const status = title.availability.status

  return (
    <div className="flex flex-wrap items-center gap-2.5">
      {playable ? (
        <button
          type="button"
          onClick={soon}
          className="inline-flex h-11.5 items-center gap-2 rounded-card bg-fg px-6 font-semibold text-bg transition-colors hover:bg-white/85"
        >
          <Play className="size-5 fill-current" aria-hidden="true" />
          Play
        </button>
      ) : status === 'missing' ? (
        <button
          type="button"
          onClick={soon}
          className="inline-flex h-11.5 items-center gap-2 rounded-card bg-fg px-6 font-semibold text-bg transition-colors hover:bg-white/85"
        >
          <Download className="size-5" aria-hidden="true" />
          Request
        </button>
      ) : (
        // Downloading, requested, searching, unavailable: there is nothing
        // to press, so this is a label rather than a button.
        <span
          className={cn(
            'inline-flex h-11.5 items-center gap-2 rounded-card bg-white/12 px-6 font-semibold text-fg-2',
          )}
        >
          {status === 'downloading' && (
            <>
              <Download className="size-5" aria-hidden="true" />
              Downloading {title.availability.progress_pct ?? 0}%
            </>
          )}
          {(status === 'requested' || status === 'searching') && (
            <>
              <Clock className="size-5" aria-hidden="true" />
              Requested
            </>
          )}
          {status === 'unavailable' && 'Unavailable'}
        </span>
      )}

      <CircleButton label="Add to my list" onClick={soon}>
        <Plus className="size-5" aria-hidden="true" />
      </CircleButton>

      <CircleButton label={`Rate ${title.title}`} onClick={soon}>
        <ThumbsUp className="size-5" aria-hidden="true" />
      </CircleButton>

      {hasTrailer && (
        <CircleButton label="Watch trailer" onClick={onPlayTrailer}>
          <Film className="size-5" aria-hidden="true" />
        </CircleButton>
      )}
    </div>
  )
}
