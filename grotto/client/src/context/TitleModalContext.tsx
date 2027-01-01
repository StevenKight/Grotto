import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  type ReactNode,
} from 'react'
import { useLocation, useNavigate } from 'react-router'

/**
 * Which title the detail modal is showing, if any.
 *
 * The modal used to be a route (`/title/:id`). That made it linkable, but
 * it also meant opening a title *replaced* the page underneath: Home
 * unmounted, lost its data, and refetched the whole thing on the way back,
 * which is the flash. A modal that covers the page has to leave the page
 * there.
 *
 * So the target lives in the history entry's `state` rather than its URL. The
 * URL doesn't change, so the route match doesn't either and nothing under the
 * modal re-renders - but opening still pushes an entry, which is what keeps
 * the browser's Back button stepping back through open titles rather than
 * leaving the site. Navigating anywhere else lands on a location without the
 * state and closes the modal, for free.
 *
 * Because "More like this" can open a title from inside an open one, those
 * entries stack, and the two ways out are deliberately different: Back steps
 * one title, Close dismisses however many are open. See TitleModalTarget.
 *
 * What it gives up is a shareable link to a title, which nothing in Grotto
 * offers yet.
 */

export interface TitleModalTarget {
  titleId: string
  /**
   * How many modals deep this one is, counting from 1.
   *
   * "More like this" opens a title from inside an open modal, and each of
   * those is its own history entry. Without a depth, closing could only pop
   * one of them, so dismissing a modal you had arrived at from another one
   * revealed the first instead of closing - which is not what a close button
   * means. Keeping the count is what lets Close dismiss the whole chain and
   * Back step one link of it.
   */
  depth: number
}

interface TitleModalContextValue {
  /** The title the modal is showing, or null when it's closed. */
  target: TitleModalTarget | null
  open: (titleId: string) => void
  /** Dismisses the modal, however many titles deep it is. */
  close: () => void
  /** Returns to the title this one was opened from. */
  back: () => void
  /** Whether there is a title behind this one to go back to. */
  canGoBack: boolean
}

/** The key the modal's target travels under in a history entry's state. */
const STATE_KEY = 'titleModal'

const TitleModalContext = createContext<TitleModalContextValue | null>(null)

export function TitleModalProvider({ children }: { children: ReactNode }) {
  const location = useLocation()
  const navigate = useNavigate()

  const state = (location.state ?? null) as Record<string, unknown> | null
  const target = (state?.[STATE_KEY] as TitleModalTarget | undefined) ?? null

  // Where we are now, so open and close can push and replace the same URL.
  const here = `${location.pathname}${location.search}`

  const depth = target?.depth ?? 0

  // Going back is a history pop, which doesn't take effect until the browser
  // fires popstate - so a double-clicked close button would run twice and pop
  // twice as far, which at the end of a chain means leaving the site. One exit
  // per entry; landing somewhere new clears it.
  const leaving = useRef(false)
  useEffect(() => {
    leaving.current = false
  }, [target])

  // Remembered on the way in, because the page goes inert as the modal opens
  // and drops its focus. Only the first title of a chain is opened from it.
  const opener = useRef<Element | null>(null)
  const isOpen = depth > 0
  useEffect(() => {
    if (!isOpen) return
    return () => {
      if (opener.current instanceof HTMLElement) {
        opener.current.focus({ preventScroll: true })
      }
      opener.current = null
    }
  }, [isOpen])

  const open = useCallback(
    (titleId: string) => {
      if (depth === 0) opener.current = document.activeElement
      navigate(here, {
        state: { ...state, [STATE_KEY]: { titleId, depth: depth + 1 } },
        // The page underneath keeps its scroll position, because it is still
        // the page: only the entry it is shown under has changed.
        preventScrollReset: true,
      })
    },
    [navigate, here, state, depth],
  )

  const close = useCallback(() => {
    if (leaving.current) return
    leaving.current = true

    // Going back over the whole chain at once, rather than stripping the state
    // in place, is what keeps the close button and the browser's Back button
    // from disagreeing: the entry `depth` back is this same page before any
    // modal was opened on it, so landing there is the page as it was.
    if (depth > 0 && (window.history.state?.idx ?? 0) >= depth) {
      navigate(-depth)
      return
    }
    // Nothing to walk back over - a modal opened on the very first entry of
    // the session - so this one drops the state where it stands.
    const rest = { ...state }
    delete rest[STATE_KEY]
    navigate(here, { state: rest, replace: true, preventScrollReset: true })
  }, [navigate, here, state, depth])

  const back = useCallback(() => {
    if (leaving.current) return
    leaving.current = true
    navigate(-1)
  }, [navigate])

  const value = useMemo(
    () => ({ target, open, close, back, canGoBack: depth > 1 }),
    [target, open, close, back, depth],
  )

  return <TitleModalContext.Provider value={value}>{children}</TitleModalContext.Provider>
}

export function useTitleModal(): TitleModalContextValue {
  const ctx = useContext(TitleModalContext)
  if (!ctx) throw new Error('useTitleModal must be used inside <TitleModalProvider>')
  return ctx
}
