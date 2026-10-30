import { useCallback, useEffect, useRef, useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { cn } from '@/lib/utils'

/**
 * A horizontally scrolling row of cards, with arrows at the gutters.
 *
 * The arrows only appear when there's something that way: hiding them at the
 * ends is what stops a row looking like it has more in it than it does. They
 * also only cover the artwork, not the titles underneath, which is why the
 * media height is measured rather than guessed - a poster's height depends on
 * a viewport-relative width, so no fixed number is right at two screen sizes.
 *
 * Scrolling itself is native: a snap-scrolling overflow container, so touch,
 * trackpad, and keyboard all work without being reimplemented.
 */
export default function Rail({
  label,
  children,
}: {
  /** Names the row in the arrows' labels, e.g. "Scroll Trending left". */
  label: string
  children: React.ReactNode
}) {
  const railRef = useRef<HTMLDivElement>(null)
  const [atStart, setAtStart] = useState(true)
  const [atEnd, setAtEnd] = useState(true)
  const [mediaHeight, setMediaHeight] = useState<number | null>(null)

  const sync = useCallback(() => {
    const rail = railRef.current
    if (!rail) return
    setAtStart(rail.scrollLeft < 8)
    setAtEnd(rail.scrollLeft + rail.clientWidth > rail.scrollWidth - 8)
  }, [])

  useEffect(() => {
    const rail = railRef.current
    if (!rail) return

    sync()

    // The rail's own size, the cards in it, and the artwork's height all
    // change on resize, and the first two also change when a page swaps its
    // rows out from under the same component.
    const observer = new ResizeObserver(() => {
      sync()
      const media = rail.querySelector('[data-card-media]')
      if (media instanceof HTMLElement) setMediaHeight(media.offsetHeight)
    })
    observer.observe(rail)
    const media = rail.querySelector('[data-card-media]')
    if (media instanceof HTMLElement) {
      observer.observe(media)
      setMediaHeight(media.offsetHeight)
    }

    return () => observer.disconnect()
  }, [sync, children])

  function scroll(direction: -1 | 1) {
    const rail = railRef.current
    if (!rail) return
    rail.scrollBy({ left: direction * rail.clientWidth * 0.85, behavior: 'smooth' })
  }

  return (
    <div className="group/rail relative">
      <div
        ref={railRef}
        onScroll={sync}
        className="flex snap-x snap-mandatory gap-2.5 overflow-x-auto overscroll-x-contain scroll-p-[var(--gutter)] px-[var(--gutter)] pb-3.5 pt-4 [-ms-overflow-style:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        {children}
      </div>

      <RailButton
        side="prev"
        label={`Scroll ${label} left`}
        hidden={atStart}
        height={mediaHeight}
        onClick={() => scroll(-1)}
      />
      <RailButton
        side="next"
        label={`Scroll ${label} right`}
        hidden={atEnd}
        height={mediaHeight}
        onClick={() => scroll(1)}
      />
    </div>
  )
}

function RailButton({
  side,
  label,
  hidden,
  height,
  onClick,
}: {
  side: 'prev' | 'next'
  label: string
  hidden: boolean
  height: number | null
  onClick: () => void
}) {
  if (hidden) return null

  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      style={height ? { height } : undefined}
      className={cn(
        'absolute top-4 z-4 grid w-[max(36px,calc(var(--gutter)-6px))] place-items-center bg-bg/72 text-fg opacity-0 transition-[opacity,background] duration-200',
        'group-hover/rail:opacity-100 focus-visible:opacity-100 hover:bg-bg/90',
        // No hover on a touch screen, so the arrows would never appear.
        'max-nav:hidden',
        side === 'prev' ? 'left-0 rounded-r-card' : 'right-0 rounded-l-card',
        !height && 'bottom-[46px]',
      )}
    >
      {side === 'prev' ? (
        <ChevronLeft className="size-7" aria-hidden="true" />
      ) : (
        <ChevronRight className="size-7" aria-hidden="true" />
      )}
    </button>
  )
}
