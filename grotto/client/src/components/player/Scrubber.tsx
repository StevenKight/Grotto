import { useCallback, useRef, useState } from 'react'
import { formatClock } from '@/lib/playback'
import { cn } from '@/lib/utils'

/**
 * The seek bar, with a preview tooltip and a keyboard handler.
 *
 * Dragging is done with pointer capture rather than document-level listeners:
 * the pointer can leave the bar - and the window - mid-drag, and capture is
 * what keeps the events coming to the element that owns the gesture.
 *
 * The bar is a real `role="slider"` with arrow-key handling, because seeking
 * is the one player control that is genuinely hard to use without the mouse
 * and the easiest to get wrong.
 */
export default function Scrubber({
  position,
  duration,
  buffered,
  onSeek,
  onScrubbingChange,
}: {
  position: number
  duration: number
  buffered: number
  onSeek: (seconds: number) => void
  /** Keeps the controls from fading out mid-drag. */
  onScrubbingChange?: (scrubbing: boolean) => void
}) {
  const trackRef = useRef<HTMLDivElement>(null)
  const [dragging, setDragging] = useState(false)
  // Where the tooltip sits and what it says. Null when the pointer isn't on
  // the bar, which is also what hides it.
  const [hover, setHover] = useState<{ x: number; time: number } | null>(null)

  const played = duration ? Math.min(100, (position / duration) * 100) : 0
  const ahead = duration ? Math.min(100, (buffered / duration) * 100) : 0

  const timeAt = useCallback(
    (clientX: number): { x: number; time: number } | null => {
      const track = trackRef.current
      if (!track || !duration) return null
      const rect = track.getBoundingClientRect()
      const x = Math.min(Math.max(clientX - rect.left, 0), rect.width)
      return { x, time: (x / rect.width) * duration }
    },
    [duration],
  )

  const setScrubbing = useCallback(
    (value: boolean) => {
      setDragging(value)
      onScrubbingChange?.(value)
    },
    [onScrubbingChange],
  )

  return (
    <div className="flex items-center gap-3.5 text-[13px] tabular-nums text-fg-2">
      <span className="w-14 shrink-0 text-right">{formatClock(position)}</span>

      <div
        ref={trackRef}
        role="slider"
        tabIndex={0}
        aria-label="Seek"
        aria-valuemin={0}
        aria-valuemax={Math.round(duration)}
        aria-valuenow={Math.round(position)}
        aria-valuetext={`${formatClock(position)} of ${formatClock(duration)}`}
        className="group/scrub relative flex h-6 flex-1 cursor-pointer touch-none items-center"
        onPointerDown={(event) => {
          const spot = timeAt(event.clientX)
          if (!spot) return
          event.currentTarget.setPointerCapture(event.pointerId)
          setScrubbing(true)
          setHover(spot)
          onSeek(spot.time)
        }}
        onPointerMove={(event) => {
          const spot = timeAt(event.clientX)
          if (!spot) return
          setHover(spot)
          if (dragging) onSeek(spot.time)
        }}
        onPointerUp={() => setScrubbing(false)}
        onPointerCancel={() => setScrubbing(false)}
        onPointerLeave={() => {
          if (!dragging) setHover(null)
        }}
        onKeyDown={(event) => {
          // Arrows nudge, Home and End jump. The same keys the player's own
          // global handler uses, stopped here so they don't fire twice.
          const step = event.shiftKey ? 60 : 10
          if (event.key === 'ArrowLeft') onSeek(position - step)
          else if (event.key === 'ArrowRight') onSeek(position + step)
          else if (event.key === 'Home') onSeek(0)
          else if (event.key === 'End') onSeek(duration)
          else return
          event.preventDefault()
          event.stopPropagation()
        }}
      >
        <div
          className={cn(
            'relative h-1 w-full rounded-sm bg-white/22 transition-[height]',
            'group-hover/scrub:h-1.5 group-focus-visible/scrub:h-1.5',
            dragging && 'h-1.5',
          )}
        >
          <span
            className="absolute inset-y-0 left-0 rounded-[inherit] bg-white/36"
            style={{ width: `${ahead}%` }}
          />
          <span
            className="absolute inset-y-0 left-0 rounded-[inherit] bg-accent"
            style={{ width: `${played}%` }}
          />
        </div>

        <span
          className={cn(
            'pointer-events-none absolute top-1/2 -ml-[7.5px] -mt-[7.5px] size-[15px] rounded-full bg-accent transition-transform',
            'scale-0 group-hover/scrub:scale-100 group-focus-visible/scrub:scale-100',
            dragging && 'scale-100',
          )}
          style={{ left: `${played}%` }}
        />

        {hover && (
          <div
            className="pointer-events-none absolute bottom-6 -translate-x-1/2"
            style={{ left: `${hover.x}px` }}
          >
            <span className="rounded-xs bg-black/80 px-1.5 py-0.5 text-[12.5px] font-semibold text-fg">
              {formatClock(hover.time)}
            </span>
          </div>
        )}
      </div>

      <span className="w-14 shrink-0">{formatClock(Math.max(0, duration - position))}</span>
    </div>
  )
}
