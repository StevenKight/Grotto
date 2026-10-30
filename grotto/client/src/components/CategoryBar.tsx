import { useEffect, useState } from 'react'
import { cn } from '@/lib/utils'

/**
 * The bar under the nav on a category page: the page's name, and the view
 * switch.
 *
 * It floats transparently over the hero and goes solid once the page scrolls,
 * for the same reason the nav does - a backdrop is unreadable behind text
 * otherwise. In Browse all there's no hero to float over, so it starts solid.
 *
 * The three views are the design's; Upcoming is disabled until the calendar
 * slice. It's shown rather than hidden so the switch doesn't change shape
 * when that lands, and it's `disabled` rather than silently inert so it
 * announces itself as unavailable.
 */

export type CategoryView = 'featured' | 'browse' | 'upcoming'

const VIEWS: { value: CategoryView; label: string; disabled?: boolean }[] = [
  { value: 'featured', label: 'Featured' },
  { value: 'browse', label: 'Browse all' },
  { value: 'upcoming', label: 'Upcoming', disabled: true },
]

export default function CategoryBar({
  title,
  view,
  onViewChange,
  alwaysSolid = false,
}: {
  title: string
  view: CategoryView
  onViewChange: (view: CategoryView) => void
  alwaysSolid?: boolean
}) {
  const scrolled = useScrolled()
  const solid = alwaysSolid || scrolled

  return (
    <div
      className={cn(
        'fixed inset-x-0 top-[var(--nav-h)] z-45 flex h-[var(--cat-bar-h)] items-center gap-4 gutter-x transition-[background,box-shadow] duration-250 max-nav:gap-2.5',
        solid && 'bg-bg/96 shadow-[0_1px_0_var(--color-line)]',
      )}
    >
      <h1 className="font-display text-[clamp(22px,2.4vw,30px)] font-bold leading-none max-nav:text-xl">
        {title}
      </h1>

      <div
        role="group"
        aria-label="View"
        className="ml-auto grid w-[330px] grid-cols-3 gap-1 rounded-full bg-surface p-1 max-nav:w-[190px]"
      >
        {VIEWS.map((option) => (
          <button
            key={option.value}
            type="button"
            disabled={option.disabled}
            aria-pressed={view === option.value}
            onClick={() => onViewChange(option.value)}
            title={option.disabled ? 'Coming soon.' : undefined}
            className={cn(
              'h-8 rounded-full text-[13px] font-medium transition-colors',
              view === option.value
                ? 'bg-fg text-bg'
                : 'text-fg-2 hover:text-fg disabled:cursor-default disabled:text-faint disabled:hover:text-faint',
            )}
          >
            {option.label}
          </button>
        ))}
      </div>
    </div>
  )
}

/** True once the page has scrolled far enough that the bar needs a backdrop. */
function useScrolled(): boolean {
  const [scrolled, setScrolled] = useState(false)

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 24)
    onScroll()
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [])

  return scrolled
}
