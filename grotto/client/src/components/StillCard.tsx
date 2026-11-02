import { Check, ChevronDown, Play, Plus } from 'lucide-react'
import type { TitleCard } from '@/api'
import { usePlayer } from '@/context/PlayerContext'
import { useTitleModal } from '@/context/TitleModalContext'
import { useTitleState } from '@/context/TitleStateContext'
import { playLabel, progressSubtitle, watchedFraction } from '@/lib/playback'
import { tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'

/**
 * One title as a 16:9 still, for Continue watching.
 *
 * A poster is the wrong shape for this row. The card is about an episode you
 * are partway through, so it wants that episode's still, its name, how much
 * is left, and a progress bar - none of which fits on a 2:3 poster, and the
 * still is the frame you recognise.
 *
 * The whole artwork is a Resume button rather than an opener: on this row
 * there is only one thing you came to do.
 */
export default function StillCard({
  item,
  size = 'rail',
}: {
  item: TitleCard
  size?: 'rail' | 'grid'
}) {
  const { progress } = item
  const { play } = usePlayer()
  const { open } = useTitleModal()
  const { resolve, toggleList } = useTitleState()
  const state = resolve(item)

  // The episode's own still when there is one, falling back to the title's
  // backdrop - a film has no episode still, and nor does an episode nobody
  // has opened the season for.
  const art =
    tmdbImage(progress?.still_path, 'w300') ?? tmdbImage(item.backdrop_path, 'w780')

  const resume = () =>
    play({
      tmdbId: item.tmdb_id,
      kind: item.kind,
      season: progress?.season ?? null,
      episode: progress?.episode ?? null,
      title: item.title,
      backdropPath: item.backdrop_path,
    })

  const label = `${playLabel(progress, item.kind !== 'movie')} ${item.title}`
  const bar = watchedFraction(progress)

  return (
    <div
      className={cn(
        'group/card relative hover:z-41 focus-within:z-41',
        size === 'rail' && 'w-[var(--still-w)] shrink-0 snap-start',
      )}
    >
      <div
        data-card-media
        className={cn(
          'relative aspect-video overflow-hidden rounded-card bg-card transition-[transform,box-shadow] duration-200',
          'group-hover/card:scale-[1.04] group-hover/card:shadow-[0_14px_30px_rgba(0,0,0,0.7),0_0_0_1px_rgba(255,255,255,0.25)]',
          'group-focus-within/card:scale-[1.04]',
        )}
      >
        {art ? (
          <img src={art} alt="" loading="lazy" className="size-full object-cover" />
        ) : (
          <div className="grid size-full place-items-center p-3 text-center font-display text-sm font-semibold text-faint">
            {item.title}
          </div>
        )}

        {/* Which episode this is, up in the corner where the badge sits on a
            poster card. */}
        {progress?.episode_label && (
          <span className="absolute left-1.5 top-1.5 z-2 inline-flex items-center gap-1.5 rounded-full bg-bg/82 px-2 py-1 text-[11.5px] font-semibold text-fg">
            <span className="size-1.5 rounded-full bg-accent" aria-hidden="true" />
            {progress.up_next ? `Up next · ${progress.episode_label}` : progress.episode_label}
          </span>
        )}

        <button
          type="button"
          onClick={resume}
          aria-label={label}
          className="absolute inset-0 z-1 grid place-items-center rounded-card bg-bg/20 transition-colors hover:bg-bg/40 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-focus"
        >
          <span className="grid size-13 place-items-center rounded-full border-[1.5px] border-white/70 bg-bg/55 transition-transform group-hover/card:scale-105">
            <Play className="size-6 fill-current" aria-hidden="true" />
          </span>
        </button>

        {/* The foot of the card: what this is on the left, what you can do
            with it on the right.

            One row rather than two layers that trade places. A poster is
            recognisable on its own; a 16:9 still of a single frame often
            isn't, so the title has to be readable whether or not the card is
            hovered - and hovering is exactly when you want to confirm what
            you are about to press. So the text stays put and the buttons
            come in beside it. */}
        <div className="pointer-events-none absolute inset-x-0 bottom-0 z-2 flex items-end gap-2 bg-linear-to-t from-bg/94 via-bg/60 to-transparent px-2.5 pb-3 pt-9">
          <div className="min-w-0 flex-1">
            <div className="truncate text-[13.5px] font-semibold leading-tight text-fg">
              {item.title}
            </div>
            {progress && (
              <div className="truncate text-[11.5px] leading-snug text-fg-2">
                {progressSubtitle(progress)}
              </div>
            )}
          </div>

          {/* `invisible` as well as transparent, so the buttons can't be
              clicked - or tabbed to - while they are faded out. */}
          <div className="pointer-events-auto flex shrink-0 items-center gap-1.5 invisible opacity-0 transition-opacity duration-200 group-hover/card:visible group-hover/card:opacity-100 group-focus-within/card:visible group-focus-within/card:opacity-100">
            <button
              type="button"
              onClick={() => toggleList({ ...item, in_my_list: state.in_my_list })}
              aria-label={state.in_my_list ? 'Remove from my list' : 'Add to my list'}
              className={cn(
                'grid size-8 place-items-center rounded-full border-[1.5px] bg-bg/60 text-fg transition-colors hover:border-fg hover:bg-white/10',
                state.in_my_list ? 'border-fg' : 'border-white/42',
              )}
            >
              {state.in_my_list ? (
                <Check className="size-4" aria-hidden="true" />
              ) : (
                <Plus className="size-4" aria-hidden="true" />
              )}
            </button>
            <button
              type="button"
              onClick={() => open(item.tmdb_id, item.kind)}
              aria-label={`More about ${item.title}`}
              className="grid size-8 place-items-center rounded-full border-[1.5px] border-white/42 bg-bg/60 text-fg transition-colors hover:border-fg hover:bg-white/10"
            >
              <ChevronDown className="size-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* The bar is last and highest, so it sits over the scrim rather than
            under it - and it never fades, because how far through you are is
            true whether or not the pointer is on the card.

            No bar for an episode not yet started: "Up next" is the state,
            and a 0% bar reads as a stall rather than as a fresh episode. */}
        {bar !== null && (
          <div className="absolute inset-x-0 bottom-0 z-3 h-[3px] bg-white/20">
            <span className="block h-full bg-accent" style={{ width: `${bar}%` }} />
          </div>
        )}
      </div>

    </div>
  )
}
