import type { TitleCard } from '@/api'
import CardOverlay from '@/components/CardOverlay'
import StatusBadge from '@/components/StatusBadge'
import { useTitleModal } from '@/context/TitleModalContext'
import { useAvailabilityWatch, useTitleState } from '@/context/TitleStateContext'
import { isOffServer } from '@/lib/availability'
import { watchedFraction } from '@/lib/playback'
import { artUrl } from '@/lib/format'
import { cn } from '@/lib/utils'

/**
 * One title as a poster tile.
 *
 * The shape every surface in the app reuses: rows on Home, the category
 * pages, the browse grids, search results, My list, and "More like this". It
 * renders a TitleCard straight from the API, so none of those places invents
 * its own idea of what a title looks like.
 *
 * Titles that aren't on the server are dimmed rather than hidden - the point
 * of Grotto is that you can see them and ask for them.
 *
 * Nothing is written under the poster. The artwork carries the title already,
 * and a caption under every tile competes with it; what the card can't say on
 * its own - the year, the genre, the score, why it isn't here - is on the
 * hover overlay, where there is room to say it properly. The still cards in
 * Continue watching do carry a label, because one frame of video is not
 * recognisable the way a poster is.
 *
 * The whole artwork is one button that opens the detail modal, sitting *under*
 * the hover overlay's own buttons. That way clicking anywhere on the card
 * opens the title, the overlay's buttons still get their own clicks, and
 * nothing ends up nested inside anything.
 */
export default function PosterCard({
  item,
  size = 'default',
  onRemoveFromList,
}: {
  item: TitleCard
  /**
   * `rail` fixes the card to the poster width for a horizontal row;
   * `default` fills its grid column; `compact` is the smaller tile used
   * inside the detail page.
   */
  size?: 'default' | 'rail' | 'compact'
  /** Passed to the overlay's list button. See CardOverlay. */
  onRemoveFromList?: () => void
}) {
  // Requesting a title changes its badge, and the card may be one of several
  // copies of it on screen, so availability comes from the shared store - which
  // is also where a download's progress stays current.
  const { resolve } = useTitleState()
  const { availability, status, indexer } = resolve(item)
  useAvailabilityWatch(item)
  const { open } = useTitleModal()

  const poster = artUrl(item.poster_path)
  const dimmed = isOffServer(status)
  const downloading = status === 'downloading'
  const watchBar = watchedFraction(item.progress)

  return (
    <div
      className={cn(
        // Hovering scales the card up past its own box, so it has to rise
        // above the sticky filter bar (z-40) that the grids on Browse all and
        // My list sit under - otherwise the top of a hovered card is clipped.
        // Still below the category bar (z-45) and the nav (z-50), which stay
        // readable over everything.
        'group/card relative hover:z-41 focus-within:z-41',
        size === 'rail' && 'w-[var(--poster-w)] shrink-0 snap-start',
      )}
    >
      <div
        data-card-media
        className={cn(
          'relative aspect-[2/3] overflow-hidden rounded-card bg-card transition-[transform,box-shadow] duration-200',
          'group-hover/card:scale-[1.06] group-hover/card:shadow-[0_14px_30px_rgba(0,0,0,0.7),0_0_0_1px_rgba(255,255,255,0.25)]',
          'group-focus-within/card:scale-[1.06] group-focus-within/card:z-3',
        )}
      >
        {poster ? (
          <img
            src={poster}
            alt=""
            loading="lazy"
            className={cn(
              'size-full object-cover transition-[filter] duration-200',
              dimmed && 'saturate-[0.55] brightness-[0.72]',
              // No indexer had it: fainter still, but left where it is.
              dimmed && indexer === 'not_found' && 'opacity-45',
            )}
          />
        ) : (
          // No poster: the title itself stands in, rather than a
          // broken image or an empty rectangle.
          <div className="grid size-full place-items-center bg-card p-3 text-center font-display text-sm font-semibold text-faint">
            {item.title}
          </div>
        )}

        <button
          type="button"
          onClick={() => open(item.title_id)}
          aria-label={item.title}
          className="absolute inset-0 z-1 rounded-card focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-focus"
        />

        <div className="absolute left-1.5 top-1.5 z-2 flex flex-col items-start gap-1">
          <StatusBadge availability={availability} indexer={indexer} />
          {item.requested_by_me && (
            <span className="rounded-full bg-accent px-2 py-1 text-[11px] font-semibold text-on-accent">
              Your request
            </span>
          )}
        </div>

        {/* Two different bars that never both apply: how much of the file the
            *server* has, and how much of it *you* have watched. Download
            progress wins, because a title still arriving is the more urgent
            fact about it - and you can't be partway through something that
            isn't here yet. */}
        {downloading ? (
          <div className="absolute inset-x-0 bottom-0 z-2 h-[3px] bg-white/18">
            <span
              className="block h-full bg-st-downloading transition-[width] duration-500"
              style={{ width: `${availability.progress_pct ?? 0}%` }}
            />
          </div>
        ) : (
          watchBar !== null && (
            <div className="absolute inset-x-0 bottom-0 z-2 h-[3px] bg-white/18">
              <span
                className="block h-full bg-accent"
                style={{ width: `${watchBar}%` }}
              />
            </div>
          )
        )}

        {size !== 'compact' && (
          <div className="pointer-events-none absolute inset-0 z-3 flex flex-col justify-end gap-2 bg-linear-to-t from-bg/96 via-bg/75 to-transparent p-2.5 opacity-0 transition-opacity duration-200 group-hover/card:opacity-100 group-focus-within/card:opacity-100">
            <CardOverlay item={item} onRemoveFromList={onRemoveFromList} />
          </div>
        )}
      </div>
    </div>
  )
}
