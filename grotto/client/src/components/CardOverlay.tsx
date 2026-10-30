import { Link } from 'react-router'
import { Check, ChevronDown, Download, Play, Plus, ThumbsUp } from 'lucide-react'
import type { TitleCard } from '@/api'
import { useToast } from '@/context/ToastContext'
import { isPlayable } from '@/lib/availability'
import { formatScore } from '@/lib/tmdb'
import { titlePath } from '@/lib/titlePath'
import { cn } from '@/lib/utils'

/**
 * What a card shows on hover: what you can do with the title, and enough
 * about it to decide.
 *
 * Which actions appear is the title's availability, not a style choice. You
 * can play what's here, request what isn't, and when neither applies - it's
 * downloading, or it can't be requested at all - the overlay says so instead
 * of offering a button that would lie.
 *
 * Play, list, and rate are inert until the slices that implement them: they
 * toast rather than doing nothing, because a button that visibly does nothing
 * reads as broken.
 */

const COMING_SOON = 'Coming soon.'

export default function CardOverlay({ item }: { item: TitleCard }) {
  const { showToast } = useToast()
  const soon = () => showToast(COMING_SOON)

  const playable = isPlayable(item.availability)
  const status = item.availability.status
  const note = overlayNote(item)

  return (
    <>
      <div className="pointer-events-auto flex items-center gap-1.5">
        {playable && (
          <CircleButton
            label={`Play ${item.title}`}
            onClick={soon}
            className="border-accent bg-accent text-on-accent hover:border-accent-hover hover:bg-accent-hover"
          >
            <Play className="size-4 fill-current" aria-hidden="true" />
          </CircleButton>
        )}

        {status === 'missing' && (
          <button
            type="button"
            onClick={soon}
            className="inline-flex h-8 min-w-0 flex-1 items-center justify-center gap-1.5 overflow-hidden rounded-full bg-accent px-2.5 text-[12.5px] font-semibold whitespace-nowrap text-on-accent transition-colors hover:bg-accent-hover"
          >
            <Download className="size-[15px]" aria-hidden="true" />
            Request
          </button>
        )}

        <CircleButton label="Add to my list" onClick={soon}>
          {item.in_my_list ? (
            <Check className="size-4" aria-hidden="true" />
          ) : (
            <Plus className="size-4" aria-hidden="true" />
          )}
        </CircleButton>

        {playable && (
          <CircleButton label={`Rate ${item.title}`} onClick={soon}>
            <ThumbsUp className="size-4" aria-hidden="true" />
          </CircleButton>
        )}

        {/* Request is wide, so it takes the row and the card itself is the
            way into the details. */}
        {status !== 'missing' && (
          <Link
            to={titlePath(item.tmdb_id, item.kind)}
            aria-label={`More about ${item.title}`}
            className="ml-auto grid size-8 place-items-center rounded-full border-[1.5px] border-white/42 bg-bg/60 text-fg transition-colors hover:border-fg hover:bg-white/10"
          >
            <ChevronDown className="size-4" aria-hidden="true" />
          </Link>
        )}
      </div>

      <div className="pointer-events-none">
        <div className="text-[13px] font-semibold leading-tight">{item.title}</div>
        <div className="truncate text-[11.5px] leading-snug text-muted">
          {metaLine(item)}
        </div>
        {note && <div className="truncate text-[11.5px] leading-snug text-muted">{note}</div>}
      </div>
    </>
  )
}

function CircleButton({
  label,
  onClick,
  className,
  children,
}: {
  label: string
  onClick: () => void
  className?: string
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      className={cn(
        'grid size-8 shrink-0 place-items-center rounded-full border-[1.5px] border-white/42 bg-bg/60 text-fg transition-[border-color,background] hover:border-fg hover:bg-white/10 active:scale-95',
        className,
      )}
    >
      {children}
    </button>
  )
}

/** "2025 · Drama · 7.4" — the card's one line of context. */
function metaLine(item: TitleCard): string {
  const score = formatScore(item.rating)
  return [item.year, item.genres[0], score].filter(Boolean).join(' · ')
}

/** The sentence under the meta line, when the status needs explaining. */
function overlayNote(item: TitleCard): string | null {
  const { status, episodes_have, episodes_total, progress_pct } = item.availability
  switch (status) {
    case 'downloading':
      return episodes_total !== null && episodes_total !== undefined
        ? `Downloading · ${episodes_have ?? 0} of ${episodes_total} episodes`
        : `Downloading · ${progress_pct ?? 0}%`
    case 'requested':
    case 'searching':
      return "Requested · we'll let you know"
    case 'unavailable':
      return "Can't be requested yet"
    default:
      return null
  }
}
