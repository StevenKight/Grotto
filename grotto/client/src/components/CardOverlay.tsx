import { Check, ChevronDown, Download, Play, Plus } from 'lucide-react'
import type { Availability, TitleCard } from '@/api'
import { usePlayer } from '@/context/PlayerContext'
import { useTitleModal } from '@/context/TitleModalContext'
import { useTitleState } from '@/context/TitleStateContext'
import { isPlayable } from '@/lib/availability'
import { playLabel } from '@/lib/playback'
import { formatScore } from '@/lib/format'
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
 * Request, the list toggle, and Play are all live, and read their state from
 * the shared store rather than the card's own props: the same title can be on
 * screen three times, and pressing + once has to change all three.
 */
export default function CardOverlay({
  item,
  onRemoveFromList,
}: {
  item: TitleCard
  /**
   * Overrides the list button's behaviour. My list uses it: there, the button
   * means "take this off the page", which needs a toast with Undo and a
   * re-sort rather than a quiet toggle.
   */
  onRemoveFromList?: () => void
}) {
  const { resolve, toggleList, request } = useTitleState()
  const { open } = useTitleModal()
  const { play } = usePlayer()
  const state = resolve(item)

  const playable = isPlayable(state.availability)
  const note = overlayNote(state.availability)
  const isSeries = item.kind !== 'movie'

  return (
    <>
      <div className="pointer-events-auto flex items-center gap-1.5">
        {playable && (
          <CircleButton
            label={`${playLabel(item.progress, isSeries)} ${item.title}`}
            onClick={() =>
              play({
                tmdbId: item.tmdb_id,
                kind: item.kind,
                // A show needs an episode: where the viewer is, or the first
                // one. A card has no season list to consult, so an untouched
                // series starts at S1E1 - which is what Play means on
                // something you've never watched.
                season: isSeries ? (item.progress?.season ?? 1) : null,
                episode: isSeries ? (item.progress?.episode ?? 1) : null,
                title: item.title,
                backdropPath: item.backdrop_path,
              })
            }
            className="border-accent bg-accent text-on-accent hover:border-accent-hover hover:bg-accent-hover"
          >
            <Play className="size-4 fill-current" aria-hidden="true" />
          </CircleButton>
        )}

        {state.status === 'missing' && (
          <button
            type="button"
            onClick={() => request({ ...item, status: state.status })}
            className="inline-flex h-8 min-w-0 flex-1 items-center justify-center gap-1.5 overflow-hidden rounded-full bg-accent px-2.5 text-[12.5px] font-semibold whitespace-nowrap text-on-accent transition-colors hover:bg-accent-hover"
          >
            <Download className="size-[15px]" aria-hidden="true" />
            Request
          </button>
        )}

        <CircleButton
          label={state.in_my_list ? 'Remove from my list' : 'Add to my list'}
          onClick={() =>
            onRemoveFromList && state.in_my_list
              ? onRemoveFromList()
              : toggleList({ ...item, in_my_list: state.in_my_list })
          }
          className={state.in_my_list ? 'border-fg' : undefined}
        >
          {state.in_my_list ? (
            <Check className="size-4" aria-hidden="true" />
          ) : (
            <Plus className="size-4" aria-hidden="true" />
          )}
        </CircleButton>

        {/* Rating lives in the detail modal, where the four levels have room
            to be labelled. On a card the chevron goes there. */}
        {state.status !== 'missing' && (
          <button
            type="button"
            onClick={() => open(item.tmdb_id, item.kind)}
            aria-label={`More about ${item.title}`}
            className="ml-auto grid size-8 place-items-center rounded-full border-[1.5px] border-white/42 bg-bg/60 text-fg transition-colors hover:border-fg hover:bg-white/10"
          >
            <ChevronDown className="size-4" aria-hidden="true" />
          </button>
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
function overlayNote(availability: Availability): string | null {
  const { status, episodes_have, episodes_total, progress_pct } = availability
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
