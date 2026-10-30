import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import {
  addToMyListApiMeListTmdbIdPut as addToList,
  clearRatingApiMeRatingsTmdbIdDelete as clearRatingCall,
  createRequestApiRequestsPost as createRequest,
  rateTitleApiMeRatingsTmdbIdPut as rateTitle,
  removeFromMyListApiMeListTmdbIdDelete as removeFromList,
} from '@/api'
import type { AvailabilityStatus, TitleCard, TitleKind } from '@/api'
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
 */

/** A title's identity. The same TMDB id can be both a film and a series. */
export type TitleKey = string

export function titleKey(tmdbId: number, kind: TitleKind): TitleKey {
  return `${kind}-${tmdbId}`
}

/** The per-title state this store overrides, all fields optional. */
interface TitleOverride {
  in_my_list?: boolean
  my_rating?: number | null
  status?: AvailabilityStatus
  /** The save date, kept so Undo can restore it rather than inventing now. */
  added_at?: string | null
}

/** A card with any local changes applied. */
export interface ResolvedTitle {
  in_my_list: boolean
  my_rating: number | null
  status: AvailabilityStatus
}

interface TitleStateContextValue {
  /** A card's fields with anything changed since page load applied. */
  resolve: (item: Pick<TitleCard, 'tmdb_id' | 'kind' | 'in_my_list' | 'my_rating' | 'availability'>) => ResolvedTitle
  toggleList: (item: ListTarget) => Promise<void>
  request: (item: RequestTarget) => Promise<void>
  requestEpisodes: (item: RequestTarget, episodes: [number, number][]) => Promise<void>
  rate: (item: RateTarget, value: number) => Promise<void>
  /** Applies state the page fetched itself, e.g. after a Request all. */
  apply: (tmdbId: number, kind: TitleKind, override: TitleOverride) => void
}

interface ListTarget {
  tmdb_id: number
  kind: TitleKind
  title: string
  /** Where the toggle starts from, which the card already knows. */
  in_my_list: boolean
  /** The original save date, so Undo restores rather than re-saves. */
  added_at?: string | null
}

interface RequestTarget {
  tmdb_id: number
  kind: TitleKind
  title: string
  /** The badge's current status, so a failed request can put it back. */
  status?: AvailabilityStatus
}

interface RateTarget {
  tmdb_id: number
  kind: TitleKind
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
    (tmdbId: number, kind: TitleKind, override: TitleOverride) =>
      merge(titleKey(tmdbId, kind), override),
    [merge],
  )

  const resolve = useCallback<TitleStateContextValue['resolve']>(
    (item) => {
      const override = overrides[titleKey(item.tmdb_id, item.kind)] ?? {}
      return {
        in_my_list: override.in_my_list ?? item.in_my_list ?? false,
        // Key presence rather than ??, because a cleared rating is stored as
        // null and ?? would fall straight back through to the stale value the
        // card was rendered with.
        my_rating:
          'my_rating' in override ? (override.my_rating ?? null) : (item.my_rating ?? null),
        status: override.status ?? item.availability.status,
      }
    },
    [overrides],
  )

  const toggleList = useCallback(
    async (item: ListTarget) => {
      const key = titleKey(item.tmdb_id, item.kind)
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
            path: { tmdb_id: item.tmdb_id },
            query: { kind: item.kind },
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
                  path: { tmdb_id: item.tmdb_id },
                  query: { kind: item.kind, added_at: savedAt ?? undefined },
                }).catch(() => merge(key, { in_my_list: false }))
              },
            },
          )
        } else {
          const { data } = await addToList({
            path: { tmdb_id: item.tmdb_id },
            query: { kind: item.kind },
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
      const key = titleKey(item.tmdb_id, item.kind)
      const previous = item.status

      // Only a whole-title request changes the title's own badge. Asking for
      // missing episodes of a show that is already partly here doesn't make
      // the show "requested" - it is still partly here.
      if (body.scope === 'title') merge(key, { status: 'requested' })

      try {
        const { data } = await createRequest({
          body: {
            tmdb_id: item.tmdb_id,
            kind: item.kind,
            scope: body.scope,
            seasons: [],
            episodes: body.episodes ?? [],
          },
          throwOnError: true,
        })
        if (data) merge(key, { status: data.availability })
        showToast(successMessage)
      } catch (error) {
        if (body.scope === 'title') merge(key, { status: previous })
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
      const key = titleKey(item.tmdb_id, item.kind)
      const previous = item.my_rating
      // Pressing the level you already chose clears it, which is how the
      // control says "actually, no opinion".
      const cleared = previous === value
      const next = cleared ? null : value

      merge(key, { my_rating: next })

      try {
        if (cleared) {
          await clearRatingCall({
            path: { tmdb_id: item.tmdb_id },
            query: { kind: item.kind },
            throwOnError: true,
          })
          showToast('Rating cleared.')
        } else {
          await rateTitle({
            path: { tmdb_id: item.tmdb_id },
            query: { kind: item.kind },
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

  const value = useMemo(
    () => ({ resolve, toggleList, request, requestEpisodes, rate, apply }),
    [resolve, toggleList, request, requestEpisodes, rate, apply],
  )

  return <TitleStateContext.Provider value={value}>{children}</TitleStateContext.Provider>
}

export function useTitleState(): TitleStateContextValue {
  const ctx = useContext(TitleStateContext)
  if (!ctx) throw new Error('useTitleState must be used inside <TitleStateProvider>')
  return ctx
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
