import { useEffect, useRef, useState } from 'react'
import { Check, Clock, Download, Info, Play, Plus, Sparkles } from 'lucide-react'
import type { HeroSlide } from '@/api'
import { usePlayer } from '@/context/PlayerContext'
import { useTitleModal } from '@/context/TitleModalContext'
import { useAvailabilityWatch, useTitleState } from '@/context/TitleStateContext'
import { isPlayable } from '@/lib/availability'
import { playLabel } from '@/lib/playback'
import { artUrl, formatRuntime, formatScore } from '@/lib/format'
import { cn } from '@/lib/utils'

/**
 * The full-bleed carousel at the top of Home and each category page.
 *
 * It advances on its own, which means it has to be interruptible: it stops
 * while the pointer is over it or focus is inside it, so a slide can't change
 * under someone reading it or tabbing through its buttons. It never advances
 * at all for anyone who asked for reduced motion - the dots still work, so
 * nothing becomes unreachable.
 *
 * Slides cross-fade by stacking and toggling opacity, with the inactive ones
 * made inert so only the slide on screen can be interacted with.
 */

const ADVANCE_MS = 9000

export default function HeroCarousel({
  slides,
  underCategoryBar = false,
}: {
  slides: HeroSlide[]
  /** Shortens the hero by the category bar's height, so a category page's
   *  first row sits at the same place on screen as Home's. */
  underCategoryBar?: boolean
}) {
  const [attended, setAttended] = useState(false)
  // Focus returns to the slide when a title opened from it closes, so that
  // slide has to still be the one showing.
  const { target } = useTitleModal()
  const paused = attended || target !== null
  const reduceMotion = usePrefersReducedMotion()

  // Which slide is showing, tagged with the slides it belongs to. A new
  // page's hero restarts the rotation rather than landing mid-way through it,
  // and tracking that here rather than in an effect means there's never a
  // render showing slide 3 of a carousel that now has two.
  const key = slides.map((slide) => slide.title_id).join(',')
  const [rotation, setRotation] = useState({ key, index: 0 })
  if (rotation.key !== key) setRotation({ key, index: 0 })

  useEffect(() => {
    if (paused || reduceMotion || slides.length < 2) return
    const timer = window.setInterval(
      () =>
        setRotation((current) => ({
          ...current,
          index: (current.index + 1) % slides.length,
        })),
      ADVANCE_MS,
    )
    return () => window.clearInterval(timer)
  }, [paused, reduceMotion, slides.length])

  if (!slides.length) return null

  const current = Math.min(rotation.index, slides.length - 1)

  return (
    <section
      aria-roledescription="carousel"
      aria-label="Featured"
      onMouseEnter={() => setAttended(true)}
      // Keyboard focus still inside keeps it paused: the next slide would make
      // the focused button inert.
      onMouseLeave={(event) =>
        setAttended(event.currentTarget.querySelector(':focus-visible') !== null)
      }
      onFocus={() => setAttended(true)}
      onBlur={() => setAttended(false)}
      className={cn(
        // Pulled up under the fixed nav, which is a gradient over the
        // backdrop rather than a bar above it. The app shell pads for the
        // nav, so without this the hero would start below it and the
        // gradient would have nothing to sit on.
        'relative -mt-[var(--nav-h)] min-h-[460px] overflow-hidden',
        underCategoryBar ? 'h-[min(74vh,660px)]' : 'h-[min(78vh,700px)]',
      )}
    >
      {slides.map((slide, position) => (
        <Slide
          key={slide.title_id}
          slide={slide}
          position={position}
          total={slides.length}
          active={position === current}
        />
      ))}

      {slides.length > 1 && (
        <div
          role="tablist"
          aria-label="Featured titles"
          className="absolute bottom-[clamp(92px,14vh,140px)] right-[var(--gutter)] z-2 flex gap-1.5"
        >
          {slides.map((slide, position) => (
            <button
              key={slide.title_id}
              type="button"
              role="tab"
              aria-selected={position === current}
              aria-label={`Show ${slide.title}`}
              onClick={() => setRotation({ key, index: position })}
              className={cn(
                'h-1 rounded-sm transition-[width,background] duration-300',
                position === current ? 'w-[26px] bg-fg' : 'w-2.5 bg-white/35',
              )}
            />
          ))}
        </div>
      )}
    </section>
  )
}

function Slide({
  slide,
  position,
  total,
  active,
}: {
  slide: HeroSlide
  position: number
  total: number
  active: boolean
}) {
  const { resolve, toggleList, request } = useTitleState()
  const { open } = useTitleModal()
  const { play } = usePlayer()
  const state = resolve(slide)
  useAvailabilityWatch(slide)

  const backdrop = artUrl(slide.backdrop_path, 'w1280')
  const playable = isPlayable(state.availability)
  const Kicker = slide.kicker_icon === 'check' ? Check : Sparkles
  const isSeries = slide.title_id.startsWith('tv-')

  return (
    <div
      role="group"
      aria-roledescription="slide"
      aria-label={`${position + 1} of ${total}: ${slide.title}`}
      inert={!active}
      className={cn(
        'absolute inset-0 flex items-end px-[var(--gutter)] pb-[clamp(84px,13vh,132px)] transition-opacity duration-900',
        active ? 'opacity-100' : 'opacity-0',
      )}
    >
      {backdrop && (
        <img src={backdrop} alt="" className="absolute inset-0 size-full object-cover" />
      )}
      <div className="absolute inset-0 bg-linear-to-t from-bg to-transparent to-38%" />
      <div className="absolute inset-0 bg-linear-to-r from-bg from-0% via-bg/25 via-62% to-transparent to-85%" />

      <div className="relative max-w-[540px]">
        <div className="mb-3 inline-flex items-center gap-1.5 text-[13px] font-semibold tracking-wide text-accent">
          <Kicker className="size-4" aria-hidden="true" />
          {slide.kicker}
        </div>

        <h1 className="mb-3 font-display text-[clamp(38px,5.6vw,68px)] font-bold leading-none tracking-[-0.01em]">
          {slide.title}
        </h1>

        <MetaLine slide={slide} />

        {slide.overview && (
          <p className="mb-6 mt-3.5 line-clamp-3 text-base leading-relaxed text-fg-2">
            {slide.overview}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-2.5">
          {playable ? (
            <button
              type="button"
              onClick={() =>
                play({
                  titleId: slide.title_id,
                  title: slide.title,
                  backdropPath: slide.backdrop_path,
                })
              }
              className={PRIMARY_BUTTON}
            >
              <Play className="size-5 fill-current" aria-hidden="true" />
              {playLabel(slide.progress, isSeries)}
            </button>
          ) : state.status === 'missing' ? (
            <button
              type="button"
              onClick={() => request({ ...slide, status: state.status, indexer: state.indexer })}
              className={PRIMARY_BUTTON}
            >
              <Download className="size-5" aria-hidden="true" />
              Request
            </button>
          ) : state.status === 'requested' || state.status === 'searching' ? (
            // The slide was a Request a moment ago and the press worked.
            // Saying so beats leaving the button there to be pressed again.
            <span className={cn(SECONDARY_BUTTON, 'cursor-default')}>
              <Clock className="size-5" aria-hidden="true" />
              Requested
            </span>
          ) : null}

          <button
            type="button"
            onClick={() => open(slide.title_id)}
            className={SECONDARY_BUTTON}
          >
            <Info className="size-5" aria-hidden="true" />
            More info
          </button>

          <button
            type="button"
            onClick={() => toggleList({ ...slide, in_my_list: state.in_my_list })}
            aria-label={state.in_my_list ? 'Remove from my list' : 'Add to my list'}
            className={cn(SECONDARY_BUTTON, 'px-3.5')}
          >
            {state.in_my_list ? (
              <Check className="size-5" aria-hidden="true" />
            ) : (
              <Plus className="size-5" aria-hidden="true" />
            )}
          </button>
        </div>
      </div>
    </div>
  )
}

const PRIMARY_BUTTON =
  'inline-flex h-11.5 items-center gap-2 rounded-card bg-accent px-6 font-semibold text-on-accent transition-colors hover:bg-accent-hover active:scale-[0.98]'

const SECONDARY_BUTTON =
  'inline-flex h-11.5 items-center gap-2 rounded-card bg-white/15 px-6 font-semibold text-fg backdrop-blur-[6px] transition-colors hover:bg-white/22 active:scale-[0.98]'

/** Year · certification · runtime or seasons · genres · score. */
function MetaLine({ slide }: { slide: HeroSlide }) {
  const score = formatScore(slide.rating)
  const length = slide.season_count
    ? `${slide.season_count} season${slide.season_count > 1 ? 's' : ''}`
    : formatRuntime(slide.runtime)

  const parts: React.ReactNode[] = []
  if (slide.year) parts.push(<span key="year">{slide.year}</span>)
  if (slide.certification) {
    parts.push(
      <span key="cert" className="rounded-xs border border-white/35 px-1.5 text-xs">
        {slide.certification}
      </span>,
    )
  }
  if (length) parts.push(<span key="length">{length}</span>)
  if (slide.genres.length) {
    parts.push(<span key="genres">{slide.genres.slice(0, 2).join(', ')}</span>)
  }
  if (score) {
    parts.push(
      <span key="score" className="font-semibold text-fg">
        {score}
      </span>,
    )
  }

  return (
    <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1.5 text-sm text-fg-2">
      {parts.map((part, position) => (
        <span key={position} className="flex items-center gap-2.5">
          {position > 0 && <span className="text-faint">·</span>}
          {part}
        </span>
      ))}
    </div>
  )
}

/** Whether the viewer has asked for less animation, kept current if it changes. */
function usePrefersReducedMotion(): boolean {
  const query = useRef<MediaQueryList | null>(null)
  const [reduce, setReduce] = useState(false)

  useEffect(() => {
    query.current = window.matchMedia('(prefers-reduced-motion: reduce)')
    setReduce(query.current.matches)

    const onChange = (event: MediaQueryListEvent) => setReduce(event.matches)
    query.current.addEventListener('change', onChange)
    return () => query.current?.removeEventListener('change', onChange)
  }, [])

  return reduce
}
