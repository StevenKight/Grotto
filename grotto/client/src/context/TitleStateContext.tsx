import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import {
  addToMyListApiMeListTitleIdPut as addToList,
  clearRatingApiMeRatingsTitleIdDelete as clearRatingCall,
  createRequestApiRequestsPost as createRequest,
  getAvailabilityApiTitlesAvailabilityPost as getAvailability,
  rateTitleApiMeRatingsTitleIdPut as rateTitle,
  removeFromMyListApiMeListTitleIdDelete as removeFromList,
} from '@/api'
import type { Availability, AvailabilityStatus, TitleCard } from '@/api'
import { useToast } from '@/context/ToastContext'

/**
 * What the viewer has done to a title, for every copy of it on screen.
 *
 * The same title appears in several places at once: a hero slide, two or three
 * rails, the detail page behind a modal. Pressing + on one of them has to
 * change all of them, and the only way that happens without every page
 * refetching is one store keyed by the title rather than state held per card.
 *
 * Writes are optimistic. The button changes immediately, the call goes out,
 * and a failure puts the old value back and says so - because the alternative
 * is a button that does nothing for 400ms and then maybe works. Everything
 * here is also idempotent on the server, so a double click is harmless.
 *
 * Nothing is pre-loaded: a card arrives from the API already carrying
 * `in_my_list` and `my_rating`, so this only holds what has *changed* since
 * the page loaded. `resolve` is what merges the two.
 *
 * Availability is the one thing in here that changes without anybody pressing
 * anything, so the store also polls it - see useAvailabilityPoll at the
 * bottom. That makes the store the newest thing on the page by definition,
 * which is why every surface should read availability through `resolve`
 * rather than off the card it was handed.
 */

/** A title's identity, the API's `title_id`: "movie-603" or "tv-81189". */
export type TitleKey = string

/** The per-title state this store overrides, all fields optional. */
interface TitleOverride {
  in_my_list?: boolean
  my_rating?: number | null
  /**
   * Availability fields that have changed since the card was fetched - the
   * status a Request just set, or everything the poll last read. Partial
   * because a request knows the new status and nothing else.
   */
  availability?: Partial<Availability>
  /** The save date, kept so Undo can restore it rather than inventing now. */
  added_at?: string | null
}

/** A card with any local changes applied. */
export interface ResolvedTitle {
  in_my_list: boolean
  my_rating: number | null
  /**
   * The card's availability with anything newer merged in. Read this rather
   * than the card's own `availability`: a card is only as current as the page
   * load that fetched it, and a download moves.
   */
  availability: Availability
  /** `availability.status`, which is all most callers want. */
  status: AvailabilityStatus
}

interface TitleStateContextValue {
  /** A card's fields with anything changed since page load applied. */
  resolve: (item: Pick<TitleCard, 'title_id' | 'in_my_list' | 'my_rating' | 'availability'>) => ResolvedTitle
  toggleList: (item: ListTarget) => Promise<void>
  request: (item: RequestTarget) => Promise<void>
  requestEpisodes: (item: RequestTarget, episodes: [number, number][]) => Promise<void>
  rate: (item: RateTarget, value: number) => Promise<void>
  /** Applies state the page fetched itself, e.g. after a Request all. */
  apply: (titleId: TitleKey, override: TitleOverride) => void
  /**
   * Adds a title to the availability poll until the returned function is
   * called. Use the `useAvailabilityWatch` hook rather than this directly.
   */
  watch: (titleId: TitleKey) => () => void
}

interface ListTarget {
  title_id: TitleKey
  title: string
  /** Where the toggle starts from, which the card already knows. */
  in_my_list: boolean
  /** The original save date, so Undo restores rather than re-saves. */
  added_at?: string | null
}

interface RequestTarget {
  title_id: TitleKey
  title: string
  /** The badge's current status, so a failed request can put it back. */
  status: AvailabilityStatus
}

interface RateTarget {
  title_id: TitleKey
  title: string
  my_rating: number | null
}

/** The four thumbs levels, in the order the control shows them. */
export const RATINGS: { value: number; label: string; thumbs: number; down: boolean }[] = [
  { value: -2, label: 'Hate', thumbs: 2, down: true },
  { value: -1, label: 'Dislike', thumbs: 1, down: true },
  { value: 1, label: 'Like', thumbs: 1, down: false },
  { value: 2, label: 'Love', thumbs: 2, down: false },
]

export function ratingLabel(value: number | null): string | null {
  return RATINGS.find((rating) => rating.value === value)?.label ?? null
}

const TitleStateContext = createContext<TitleStateContextValue | null>(null)

export function TitleStateProvider({ children }: { children: ReactNode }) {
  const { showToast } = useToast()
  const [overrides, setOverrides] = useState<Record<TitleKey, TitleOverride>>({})

  const merge = useCallback((key: TitleKey, override: TitleOverride) => {
    setOverrides((current) => ({ ...current, [key]: { ...current[key], ...override } }))
  }, [])

  const apply = useCallback(
    (titleId: TitleKey, override: TitleOverride) => merge(titleId, override),
    [merge],
  )

  const resolve = useCallback<TitleStateContextValue['resolve']>(
    (item) => {
      const override = overrides[item.title_id] ?? {}
      const availability = { ...item.availability, ...override.availability }
      return {
        in_my_list: override.in_my_list ?? item.in_my_list ?? false,
        // Key presence rather than ??, because a cleared rating is stored as
        // null and ?? would fall straight back through to the stale value the
        // card was rendered with.
        my_rating:
          'my_rating' in override ? (override.my_rating ?? null) : (item.my_rating ?? null),
        availability,
        status: availability.status,
      }
    },
    [overrides],
  )

  const toggleList = useCallback(
    async (item: ListTarget) => {
      const key = item.title_id
      // What it is toggling *from* comes from the caller, which has already
      // resolved it. Reading it back out of the store here would mean either
      // depending on the store - making every handler on the page stale
      // whenever any title changes - or reading a ref during render.
      const wasListed = item.in_my_list
      const savedAt = item.added_at ?? null

      merge(key, { in_my_list: !wasListed })

      try {
        if (wasListed) {
          await removeFromList({
            path: { title_id: item.title_id },
            throwOnError: true,
          })
          showToast(
            <>
              Removed <strong>{item.title}</strong> from your list.
            </>,
            {
              undo: () => {
                merge(key, { in_my_list: true })
                // Restores the original save date, so undoing a removal
                // doesn't move the title to the top of My list.
                addToList({
                  path: { title_id: item.title_id },
                  query: { added_at: savedAt ?? undefined },
                }).catch(() => merge(key, { in_my_list: false }))
              },
            },
          )
        } else {
          const { data } = await addToList({
            path: { title_id: item.title_id },
            throwOnError: true,
          })
          merge(key, { in_my_list: true, added_at: data?.added_at ?? null })
          showToast(
            <>
              Added <strong>{item.title}</strong> to your list.
            </>,
          )
        }
      } catch {
        merge(key, { in_my_list: wasListed })
        showToast(
          wasListed
            ? "That couldn't be removed from your list. Try again in a moment."
            : "That couldn't be added to your list. Try again in a moment.",
        )
      }
    },
    [merge, showToast],
  )

  const send = useCallback(
    async (
      item: RequestTarget,
      body: { scope: string; episodes?: [number, number][] },
      successMessage: ReactNode,
    ) => {
      const key = item.title_id
      const previous = item.status

      // Only a whole-title request changes the title's own badge. Asking for
      // missing episodes of a show that is already partly here doesn't make
      // the show "requested" - it is still partly here.
      if (body.scope === 'title') merge(key, { availability: { status: 'requested' } })

      try {
        const { data } = await createRequest({
          body: {
            title_id: item.title_id,
            scope: body.scope,
            seasons: [],
            episodes: body.episodes ?? [],
          },
          throwOnError: true,
        })
        if (data) merge(key, { availability: { status: data.availability } })
        showToast(successMessage)
      } catch (error) {
        if (body.scope === 'title') merge(key, { availability: { status: previous } })
        showToast(requestErrorMessage(error, item.title))
        throw error
      }
    },
    [merge, showToast],
  )

  const request = useCallback(
    (item: RequestTarget) =>
      send(
        item,
        { scope: 'title' },
        <>
          Requested <strong>{item.title}</strong>. We&rsquo;ll let you know when
          it&rsquo;s ready.
        </>,
      ).catch(() => {}),
    [send],
  )

  const requestEpisodes = useCallback(
    (item: RequestTarget, episodes: [number, number][]) =>
      send(
        item,
        { scope: 'episodes', episodes },
        <>
          Requested the missing episodes of <strong>{item.title}</strong>.
        </>,
      ).catch(() => {}),
    [send],
  )

  const rate = useCallback(
    async (item: RateTarget, value: number) => {
      const key = item.title_id
      const previous = item.my_rating
      // Pressing the level you already chose clears it, which is how the
      // control says "actually, no opinion".
      const cleared = previous === value
      const next = cleared ? null : value

      merge(key, { my_rating: next })

      try {
        if (cleared) {
          await clearRatingCall({
            path: { title_id: item.title_id },
            throwOnError: true,
          })
          showToast('Rating cleared.')
        } else {
          await rateTitle({
            path: { title_id: item.title_id },
            body: { value },
            throwOnError: true,
          })
          showToast(
            <>
              You rated <strong>{item.title}</strong>: {ratingLabel(value)}.
            </>,
          )
        }
      } catch {
        merge(key, { my_rating: previous })
        showToast("That rating couldn't be saved. Try again in a moment.")
      }
    },
    [merge, showToast],
  )

  const { watch } = useAvailabilityPoll(merge)

  const value = useMemo(
    () => ({ resolve, toggleList, request, requestEpisodes, rate, apply, watch }),
    [resolve, toggleList, request, requestEpisodes, rate, apply, watch],
  )

  return <TitleStateContext.Provider value={value}>{children}</TitleStateContext.Provider>
}

export function useTitleState(): TitleStateContextValue {
  const ctx = useContext(TitleStateContext)
  if (!ctx) throw new Error('useTitleState must be used inside <TitleStateProvider>')
  return ctx
}

/* -------------------------------------------------------------------------
   Keeping a download's progress current
   ------------------------------------------------------------------------- */

/**
 * Statuses that are going to change on their own, so they're worth watching.
 *
 * `searching` is in here even though it can last days - a show nobody has
 * seeded yet sits there indefinitely - because it is also the state a request
 * passes through on its way to downloading, and a badge that froze on
 * "Searching" until you reloaded would be the same complaint again. The cost
 * of watching one that never moves is one request every POLL_MS while the tab
 * is in front of you, which the server's own LIBRARY_POLL_MIN_SECONDS floor
 * keeps from turning into Sonarr/Radarr traffic.
 */
const TRANSIENT_STATUSES: AvailabilityStatus[] = ['downloading', 'requested', 'searching']

/**
 * How often the watched titles are re-read.
 *
 * Fast enough that a progress bar reads as movement, slow enough that one
 * open page isn't hammering Sonarr and Radarr. The server also won't re-read
 * the libraries more than once every LIBRARY_POLL_MIN_SECONDS however often
 * it is asked, so a tighter interval here would buy nothing.
 */
const POLL_MS = 8000

/** The server's AVAILABILITY_BATCH_LIMIT. Over it, the poll is refused. */
const POLL_BATCH_LIMIT = 24

/**
 * Keeps whatever is mid-flight on screen up to date.
 *
 * The problem this solves: a card is only as current as the page load that
 * fetched it, so a download would sit at whatever percentage it happened to
 * be at when you arrived until you reloaded. Availability is also the one
 * thing on a card that changes without anybody touching it.
 *
 * It polls what is both **on screen** and **not finished** - registered by
 * `useAvailabilityWatch` from the components that draw availability - and
 * stops the moment that set empties, which it does as soon as everything has
 * arrived. One request covers every watched title, so three downloads cost
 * the same as one; the results go into the same override store as everything
 * else, so a poll updates the hero, the rails, and the open detail modal
 * together.
 */
function useAvailabilityPoll(merge: (key: TitleKey, override: TitleOverride) => void) {
  // Ref-counted: the same title is often on screen two or three times, and it
  // should stay watched until the last of them is gone. The count lives in a
  // ref and the *key list* in state, so mounting a second card for a title
  // already being watched doesn't restart the loop.
  const counts = useRef(new Map<TitleKey, { count: number }>())
  const [watching, setWatching] = useState<TitleKey[]>([])

  const watch = useCallback((key: TitleKey) => {
    const entry = counts.current.get(key)
    if (entry) entry.count += 1
    else {
      counts.current.set(key, { count: 1 })
      setWatching((current) => [...current, key])
    }

    return () => {
      const current = counts.current.get(key)
      if (!current) return
      current.count -= 1
      if (current.count > 0) return
      counts.current.delete(key)
      setWatching((keys) => keys.filter((k) => k !== key))
    }
  }, [])

  // The joined key list rather than the array, so a re-render with the same
  // titles in it doesn't restart the timer and push the next read out.
  const pollKey = watching.join(',')

  useEffect(() => {
    if (!pollKey) return

    let stopped = false
    let reading = false
    let timer = 0

    const read = async () => {
      const titles = [...counts.current.keys()]
        .slice(0, POLL_BATCH_LIMIT)
        .map((title_id) => ({ title_id }))
      if (!titles.length) return

      const { data } = await getAvailability({ body: { titles } })
      if (stopped || !data) return
      for (const entry of data.items) {
        merge(entry.title_id, { availability: entry.availability })
      }
    }

    const tick = async () => {
      reading = true
      // Nothing on screen needs updating while the tab is in the background,
      // so a page left open overnight costs nothing until it is looked at.
      // A failed read is not worth saying anything about either: the card
      // still shows the last thing we knew and the next pass is seconds away.
      if (!document.hidden) await read().catch(() => {})
      reading = false
      if (!stopped) timer = window.setTimeout(tick, POLL_MS)
    }

    // The first read waits a beat: whatever is on screen was just fetched.
    timer = window.setTimeout(tick, POLL_MS)

    // Coming back to the tab is the one moment the cards are certainly stale,
    // so it reads straight away rather than after another whole interval. A
    // read already in flight is left to schedule the next one itself, or this
    // would end up with two chains of timers running.
    const onVisible = () => {
      if (document.hidden || stopped || reading) return
      window.clearTimeout(timer)
      tick()
    }
    document.addEventListener('visibilitychange', onVisible)

    return () => {
      stopped = true
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [pollKey, merge])

  return { watch }
}

/**
 * Keeps one title's availability current for as long as it isn't settled.
 *
 * Call it from anything that draws availability. It is a no-op for a title
 * that is on the server or can't be requested - which is almost all of them -
 * so the cost is one effect per card rather than any traffic.
 */
export function useAvailabilityWatch(
  item: Pick<TitleCard, 'title_id' | 'in_my_list' | 'my_rating' | 'availability'>,
): void {
  const { resolve, watch } = useTitleState()
  const { title_id } = item
  const transient = TRANSIENT_STATUSES.includes(resolve(item).status)

  useEffect(() => {
    if (!transient) return
    return watch(title_id)
  }, [transient, title_id, watch])
}

/**
 * Why a request was turned down, in words that say what to do about it.
 *
 * The three cases the API distinguishes are all actionable, and a generic
 * "something went wrong" would hide the two that aren't retryable.
 */
function requestErrorMessage(error: unknown, title: string): ReactNode {
  const status = (error as { response?: { status?: number } })?.response?.status

  if (status === 429) {
    return "You've used all your requests for today. Try again tomorrow."
  }
  if (status === 409) {
    return (
      <>
        <strong>{title}</strong> can&rsquo;t be requested yet.
      </>
    )
  }
  return (
    <>
      <strong>{title}</strong> couldn&rsquo;t be requested. Try again in a moment.
    </>
  )
}
