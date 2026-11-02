import { useEffect, useState } from 'react'
import { Bell, Check, Clock, Download, Play } from 'lucide-react'
import type { PlayStart } from '@/api'
import Thumbs from '@/components/Thumbs'
import { useToast } from '@/context/ToastContext'
import { RATINGS, useTitleState } from '@/context/TitleStateContext'
import { AUTOPLAY_SECONDS, blockedNextReason } from '@/lib/playback'
import { tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'

/**
 * The card that rises over the credits.
 *
 * Which of the three it is isn't a style choice - it's what there is to do
 * next:
 *
 * - **Next episode**, with a countdown, when the following episode is on the
 *   server. This is the common case for a series and the only one that acts
 *   on its own.
 * - **Blocked**, when the next episode exists but isn't here: Request if the
 *   server could get it, Notify me if it is already coming. Both are better
 *   than a countdown that would fail.
 * - **Rate it**, for a film or a finale, because there is nothing to play and
 *   the one useful thing left to ask is what you thought.
 */

const CARD = 'absolute bottom-32 right-[clamp(16px,3vw,40px)] z-3 w-[min(390px,calc(100%-32px))] rounded-lg border border-line bg-surface/96 p-3.5 shadow-[0_20px_50px_rgba(0,0,0,0.8)] max-nav:bottom-28'
const KICKER = 'mb-2 text-xs font-semibold tracking-[0.04em] text-muted'
const PRIMARY = 'inline-flex h-9.5 items-center gap-2 rounded-card bg-fg px-4 text-sm font-semibold text-bg transition-colors hover:bg-white/85'
const SECONDARY = 'inline-flex h-9.5 items-center gap-2 rounded-card bg-white/12 px-4 text-sm font-semibold text-fg transition-colors hover:bg-white/20'

export default function EndCard({
  payload,
  autoplay,
  notified,
  onPlayNext,
  onDismiss,
  onClose,
  onNotify,
}: {
  payload: PlayStart
  /** Whether the countdown should be running. */
  autoplay: boolean
  /** Whether Notify me has already been pressed for this episode. */
  notified: boolean
  onPlayNext: () => void
  onDismiss: () => void
  onClose: () => void
  onNotify: () => void
}) {
  const next = payload.next_episode

  if (next?.playable) {
    return (
      <div className={CARD} role="region" aria-label="Up next">
        <h4 className={KICKER}>Next episode</h4>
        <NextRow payload={payload} dimmed={false}>
          {autoplay ? (
            <Countdown onElapsed={onPlayNext} />
          ) : (
            <p className="mt-1 text-[13px] text-muted">Ready when you are</p>
          )}
        </NextRow>
        <div className="mt-3 flex flex-wrap gap-2">
          <button type="button" onClick={onPlayNext} className={PRIMARY}>
            <Play className="size-4 fill-current" aria-hidden="true" />
            Play now
          </button>
          <button type="button" onClick={onDismiss} className={SECONDARY}>
            Watch credits
          </button>
        </div>
      </div>
    )
  }

  if (next) {
    const { reason, action } = blockedNextReason(next)
    return (
      <div className={CARD} role="region" aria-label="Up next">
        <h4 className={KICKER}>Up next</h4>
        <NextRow payload={payload} dimmed>
          <p className="mt-1 text-[13px] leading-snug text-muted">{reason}</p>
        </NextRow>
        <div className="mt-3 flex flex-wrap gap-2">
          {action === 'request' ? (
            <RequestNext payload={payload} />
          ) : notified ? (
            <span className={cn(SECONDARY, 'cursor-default')}>
              <Check className="size-4" aria-hidden="true" />
              We&rsquo;ll notify you
            </span>
          ) : (
            <button type="button" onClick={onNotify} className={SECONDARY}>
              <Bell className="size-4" aria-hidden="true" />
              Notify me
            </button>
          )}
          <button type="button" onClick={onDismiss} className={SECONDARY}>
            Dismiss
          </button>
        </div>
      </div>
    )
  }

  return <RateCard payload={payload} onClose={onClose} onDismiss={onDismiss} />
}

/**
 * "Playing in 7s", counting down to the next episode.
 *
 * Its own component so the ticking belongs to the card rather than to the
 * player: the countdown exists only while this card is up and autoplay is on,
 * so mounting it *is* starting it and unmounting it is cancelling it. Nothing
 * has to reconcile a timer against whether the card happens to be visible.
 */
function Countdown({ onElapsed }: { onElapsed: () => void }) {
  const [left, setLeft] = useState(AUTOPLAY_SECONDS)

  useEffect(() => {
    if (left <= 0) {
      onElapsed()
      return
    }
    const timer = window.setTimeout(() => setLeft((value) => value - 0.5), 500)
    return () => window.clearTimeout(timer)
  }, [left, onElapsed])

  return (
    <p className="mt-1 text-[13px] text-muted">
      Playing in {Math.max(0, Math.ceil(left))}s
    </p>
  )
}

/** The next episode's still and label, shared by both episode cards. */
function NextRow({
  payload,
  dimmed,
  children,
}: {
  payload: PlayStart
  dimmed: boolean
  children: React.ReactNode
}) {
  const next = payload.next_episode
  if (!next) return null
  const still = tmdbImage(next.still_path, 'w300')

  return (
    <div className="grid grid-cols-[128px_minmax(0,1fr)] items-center gap-3 max-nav:grid-cols-[96px_minmax(0,1fr)]">
      <div className="aspect-video overflow-hidden rounded-[5px] bg-card">
        {still && (
          <img
            src={still}
            alt=""
            className={cn('size-full object-cover', dimmed && 'saturate-50 brightness-65')}
          />
        )}
      </div>
      <div className="min-w-0">
        <div className="text-[14.5px] font-semibold leading-tight">
          S{next.season} · E{next.number}
          {next.name ? ` · ${next.name}` : ''}
        </div>
        {children}
      </div>
    </div>
  )
}

/**
 * Request for the next episode.
 *
 * Asks for that one episode rather than the whole show: the show is plainly
 * already on the server - you are watching it - so the thing missing is this
 * episode, and requesting the title would be asking Sonarr to re-add
 * something it has.
 */
function RequestNext({ payload }: { payload: PlayStart }) {
  const { requestEpisodes, resolve } = useTitleState()
  const [requested, setRequested] = useState(false)
  const next = payload.next_episode
  if (!next) return null

  const state = resolve({
    tmdb_id: payload.tmdb_id,
    kind: payload.kind,
    availability: payload.availability,
  })

  // Once asked, the button becomes a label: the episode is monitored and
  // searched, and pressing again would only make Sonarr repeat itself. Local
  // rather than read back off the episode, because the episode's status won't
  // move until the next availability sync and the button has to answer now.
  if (requested) {
    return (
      <span className={cn(SECONDARY, 'cursor-default')}>
        <Clock className="size-4" aria-hidden="true" />
        Requested
      </span>
    )
  }

  return (
    <button
      type="button"
      onClick={() => {
        setRequested(true)
        requestEpisodes(
          {
            tmdb_id: payload.tmdb_id,
            kind: payload.kind,
            title: payload.title,
            status: state.status,
          },
          [[next.season, next.number]],
        )
      }}
      className={PRIMARY}
    >
      <Download className="size-4" aria-hidden="true" />
      Request
    </button>
  )
}

/**
 * "How was it?" — the four thumbs, at the end of a film or a finale.
 *
 * The same four levels as everywhere else, laid out in a row rather than
 * behind a trigger: there is room here, and the whole card is the question.
 */
function RateCard({
  payload,
  onClose,
  onDismiss,
}: {
  payload: PlayStart
  onClose: () => void
  onDismiss: () => void
}) {
  const { rate, resolve } = useTitleState()
  const { showToast } = useToast()

  const state = resolve({
    tmdb_id: payload.tmdb_id,
    kind: payload.kind,
    availability: payload.availability,
  })

  return (
    <div className={CARD} role="region" aria-label="Rate this title">
      <h4 className={KICKER}>
        {payload.kind === 'movie' ? 'Finished' : 'Season finale'}
      </h4>
      <div className="text-[14.5px] font-semibold leading-tight">
        How was {payload.title}?
      </div>

      <div className="mt-2.5 flex gap-1">
        {RATINGS.map((rating) => (
          <button
            key={rating.value}
            type="button"
            aria-pressed={state.my_rating === rating.value}
            onClick={() =>
              rate(
                {
                  tmdb_id: payload.tmdb_id,
                  kind: payload.kind,
                  title: payload.title,
                  my_rating: state.my_rating,
                },
                rating.value,
              )
            }
            className={cn(
              'flex flex-1 flex-col items-center gap-1 rounded-md px-1 py-2 text-[11px] font-medium transition-colors',
              state.my_rating === rating.value
                ? 'bg-accent text-on-accent'
                : 'bg-white/5 text-fg-2 hover:bg-white/10 hover:text-fg',
            )}
          >
            <Thumbs count={rating.thumbs} down={rating.down} className="size-4.5" />
            {rating.label}
          </button>
        ))}
      </div>

      <div className="mt-3 flex flex-wrap gap-2">
        <button type="button" onClick={onClose} className={SECONDARY}>
          Back to browse
        </button>
        <button
          type="button"
          onClick={() => {
            onDismiss()
            showToast('Watching the credits.')
          }}
          className={SECONDARY}
        >
          Watch credits
        </button>
      </div>
    </div>
  )
}
