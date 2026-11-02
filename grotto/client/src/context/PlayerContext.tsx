import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import type { TitleKind } from '@/api'

/**
 * What the player is playing, if anything.
 *
 * The player is a full-screen overlay rather than a route, for the same
 * reason the detail modal is (see TitleModalContext): Play is pressed from
 * Home, from a rail, from inside an open detail modal, and closing it has to
 * put you back exactly where you were with the page still loaded. A route
 * would unmount whatever was underneath.
 *
 * Unlike the modal it does *not* push a history entry. Back during a film
 * should leave the film, and a player that was a history entry would make
 * Back ambiguous with the modal's own stack - which the player can be opened
 * from. Escape and the back arrow are the two ways out, which is what the
 * design shows.
 *
 * The context holds only the *target*: which title, which episode, and which
 * card asked. Everything else - the signed URL, the track lists, the resume
 * position - is fetched by the player itself from POST /play, because that is
 * one round trip and it would go stale sitting in here.
 */

export interface PlayerTarget {
  tmdbId: number
  kind: TitleKind
  /** Series only. Both are set together or neither is. */
  season?: number | null
  episode?: number | null
  /**
   * The title, for the loading state's heading.
   *
   * Carried so the overlay can name what it is opening during the moment
   * before POST /play answers. Without it the player opens on a blank screen,
   * which reads as broken rather than as loading.
   */
  title?: string
  /**
   * TMDB backdrop path, for the same reason: something behind the spinner.
   */
  backdropPath?: string | null
  /**
   * A nonce, so pressing Play on the thing already loaded restarts it.
   *
   * Without it, choosing the episode that is already playing from the
   * episodes panel would be a no-op - the target would be identical, and
   * nothing would re-render.
   */
  nonce: number
}

interface PlayerContextValue {
  target: PlayerTarget | null
  /** Open the player on a film, or on one episode of a series. */
  play: (target: Omit<PlayerTarget, 'nonce'>) => void
  close: () => void
  /**
   * Bumped every time the player closes.
   *
   * Watching something changes what the *server* would say about it: a title
   * enters or leaves Continue watching, its progress bar moves, an episode
   * becomes watched. None of that is something the client can work out for
   * itself - whether a title still belongs in the row is a question about the
   * row - so the surfaces that show it re-read when this changes.
   *
   * A counter rather than a callback registry, because it lets each page say
   * "refetch when this moves" with it as an effect dependency, which is the
   * same shape they already use for their filters.
   */
  watchedVersion: number
}

const PlayerContext = createContext<PlayerContextValue | null>(null)

export function PlayerProvider({ children }: { children: ReactNode }) {
  const [target, setTarget] = useState<PlayerTarget | null>(null)
  const [watchedVersion, setWatchedVersion] = useState(0)

  const play = useCallback((next: Omit<PlayerTarget, 'nonce'>) => {
    setTarget({ ...next, nonce: Date.now() })
  }, [])

  const close = useCallback(() => {
    setTarget(null)
    setWatchedVersion((version) => version + 1)
  }, [])

  const value = useMemo(
    () => ({ target, play, close, watchedVersion }),
    [target, play, close, watchedVersion],
  )

  return <PlayerContext.Provider value={value}>{children}</PlayerContext.Provider>
}

export function usePlayer(): PlayerContextValue {
  const ctx = useContext(PlayerContext)
  if (!ctx) throw new Error('usePlayer must be used inside <PlayerProvider>')
  return ctx
}
