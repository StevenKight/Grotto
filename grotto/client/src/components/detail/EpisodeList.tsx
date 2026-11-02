import { useEffect, useState } from 'react'
import { Bell, Download, Play } from 'lucide-react'
import {
  getTitleSeasonApiTitlesTmdbIdSeasonsSeasonNumberGet as getSeason,
} from '@/api'
import type { EpisodeDetail, SeasonDetail, TitleDetail } from '@/api'
import { usePlayer } from '@/context/PlayerContext'
import { useToast } from '@/context/ToastContext'
import { useTitleState } from '@/context/TitleStateContext'
import { formatAirDate, tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'

/**
 * The season picker and its episode rows.
 *
 * Each season is fetched on demand rather than up front: a long-running show
 * is twenty TMDB season calls, and nobody opens twenty of them.
 */
export default function EpisodeList({ title }: { title: TitleDetail }) {
  const { tmdb_id: tmdbId, kind, seasons } = title
  const [selected, setSelected] = useState(seasons[0]?.season_number ?? 1)
  // Keyed by the request it answers, so switching seasons can't leave the
  // previous one's episodes on screen and nothing resets state on the way in.
  const requestKey = `${tmdbId}:${kind}:${selected}`
  const [result, setResult] = useState<{ key: string; season?: SeasonDetail } | null>(null)

  const answered = result?.key === requestKey
  const loading = !answered
  const season = answered ? (result?.season ?? null) : null
  const failed = answered && !result?.season

  useEffect(() => {
    let active = true
    const key = `${tmdbId}:${kind}:${selected}`

    getSeason({ path: { tmdb_id: tmdbId, season_number: selected }, query: { kind } })
      .then(({ data, error }) => {
        if (!active) return
        setResult({ key, season: error || !data ? undefined : data })
      })
      .catch(() => {
        if (active) setResult({ key })
      })

    // Dropping the result of a season the user has already navigated away
    // from keeps a slow response from overwriting a newer one.
    return () => {
      active = false
    }
  }, [tmdbId, kind, selected])

  return (
    <section aria-labelledby="episodes-heading" className="px-9 pb-7 pt-1.5 max-nav:px-4">
      <h3
        id="episodes-heading"
        className="mb-3.5 flex flex-wrap items-center gap-3 font-display text-xl font-semibold"
      >
        Episodes
        {seasons.length > 1 ? (
          <select
            aria-label="Season"
            value={selected}
            onChange={(event) => setSelected(Number(event.target.value))}
            className="h-9 rounded-card border border-line bg-card px-3 text-sm font-medium text-fg"
          >
            {seasons.map((entry) => (
              <option key={entry.season_number} value={entry.season_number}>
                {entry.name}
              </option>
            ))}
          </select>
        ) : (
          <span className="text-sm font-medium text-muted">
            {seasons[0]?.name ?? 'Season 1'}
          </span>
        )}
        {season && (
          <span className="ml-auto flex items-center gap-3 text-[13px] font-normal text-muted max-nav:ml-0 max-nav:w-full">
            {season.episodes_have} of {season.episodes_total} on your server
            <RequestMissing title={title} season={season} />
          </span>
        )}
      </h3>

      {loading && <p className="py-6 text-sm text-muted">Loading episodes…</p>}

      {failed && !loading && (
        <p className="py-6 text-sm text-muted">
          Episodes couldn&rsquo;t be loaded. Try again in a moment.
        </p>
      )}

      {!loading && !failed && season && (
        <div>
          {season.episodes.map((episode) => (
            <EpisodeRow key={episode.number} episode={episode} title={title} />
          ))}
        </div>
      )}
    </section>
  )
}

/**
 * "Request missing" for the season on screen.
 *
 * Only shown when there is something to ask for *and* the show is already on
 * the server. A show the server hasn't got at all has a Request button at the
 * top of the page that covers every season, and offering both would be two
 * buttons for one job - the prototype hides this one for exactly that reason.
 *
 * Once pressed it becomes a label: the episodes are monitored and searched,
 * and pressing again would only make Sonarr repeat itself.
 */
function RequestMissing({
  title,
  season,
}: {
  title: TitleDetail
  season: SeasonDetail
}) {
  const { resolve, requestEpisodes } = useTitleState()
  const [requested, setRequested] = useState<number | null>(null)
  const status = resolve(title).status

  const missing = season.episodes.filter((episode) => episode.status === 'missing')
  const onServer = status === 'ready' || status === 'partial' || status === 'downloading'

  if (!missing.length || !onServer) return null

  if (requested === season.season_number) {
    return <span className="font-medium text-st-requested">Requested</span>
  }

  return (
    <button
      type="button"
      onClick={() => {
        setRequested(season.season_number)
        requestEpisodes(
          { ...title, status },
          missing.map((episode) => [episode.season, episode.number] as [number, number]),
        )
      }}
      className="inline-flex h-7.5 items-center rounded-full border border-white/25 px-3 text-[12.5px] font-semibold text-fg transition-colors hover:border-white/60 hover:bg-white/8"
    >
      Request missing
    </button>
  )
}

function EpisodeRow({
  episode,
  title,
}: {
  episode: EpisodeDetail
  title: TitleDetail
}) {
  const { play } = usePlayer()
  const still = tmdbImage(episode.still_path, 'w300')
  const playable = episode.status === 'ready'
  const dimmed = episode.status === 'missing' || episode.status === 'upcoming'
  const partway = !episode.watched && (episode.watch_percent ?? 0) > 0

  return (
    <div
      className={cn(
        'grid grid-cols-[30px_150px_minmax(0,1fr)_auto] items-center gap-4 rounded-lg border-b border-line px-3 py-3.5 last:border-b-0',
        'max-nav:grid-cols-[120px_minmax(0,1fr)] max-nav:gap-x-3 max-nav:gap-y-1.5 max-nav:px-1',
        playable && 'hover:bg-white/4',
      )}
    >
      <div className="text-center font-display text-xl font-semibold text-faint max-nav:hidden">
        {episode.number}
      </div>

      <div className="relative aspect-video overflow-hidden rounded-[5px] bg-card">
        {still && (
          <img
            src={still}
            alt=""
            loading="lazy"
            className={cn(
              'size-full object-cover',
              dimmed && 'saturate-50 brightness-[0.65]',
              // A watched episode is dimmed too, which is how a long season
              // shows at a glance where you got to.
              episode.watched && 'brightness-[0.8]',
            )}
          />
        )}
        {playable && (
          <button
            type="button"
            onClick={() =>
              play({
                tmdbId: title.tmdb_id,
                kind: title.kind,
                season: episode.season,
                episode: episode.number,
                title: title.title,
                backdropPath: title.backdrop_path,
              })
            }
            aria-label={`${partway ? 'Resume' : 'Play'} episode ${episode.number}, ${episode.name ?? ''}`}
            className="absolute inset-0 z-1 grid place-items-center bg-bg/40 opacity-0 transition-opacity hover:opacity-100 focus-visible:opacity-100"
          >
            <Play className="size-6.5 fill-current drop-shadow-[0_2px_6px_rgba(0,0,0,0.67)]" />
          </button>
        )}
        {partway && (
          <div className="absolute inset-x-0 bottom-0 z-2 h-[3px] bg-white/20">
            <span
              className="block h-full bg-accent"
              style={{ width: `${episode.watch_percent}%` }}
            />
          </div>
        )}
      </div>

      <div className="min-w-0">
        <div className="flex justify-between gap-3 text-[14.5px] font-semibold max-nav:flex-col max-nav:gap-0">
          <span className="truncate">
            {episode.number}. {episode.name ?? `Episode ${episode.number}`}
          </span>
          <span className="shrink-0 text-[13px] font-normal text-muted">
            {episodeRightNote(episode)}
          </span>
        </div>
        {episode.overview && (
          <p className="mt-1 line-clamp-2 text-[13px] leading-normal text-muted">
            {episode.overview}
          </p>
        )}
      </div>

      <div className="flex min-w-24 justify-end max-nav:col-span-full max-nav:min-w-0 max-nav:justify-start">
        <EpisodeState episode={episode} />
      </div>
    </div>
  )
}

/**
 * The right-hand note on an episode row.
 *
 * Where the viewer is takes precedence over how long it is: once you have
 * started something, "24m left" is the useful number and the runtime isn't.
 */
function episodeRightNote(episode: EpisodeDetail): string {
  if (episode.watched) return 'Watched'
  if (episode.time_left_label) return episode.time_left_label
  if (episode.status === 'upcoming') {
    return `Airs ${formatAirDate(episode.air_date) ?? 'soon'}`
  }
  return episode.runtime ? `${episode.runtime}m` : ''
}

function EpisodeState({ episode }: { episode: EpisodeDetail }) {
  const { showToast } = useToast()

  switch (episode.status) {
    case 'downloading':
      return (
        <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-[12.5px] text-st-downloading">
          <Download className="size-[15px]" aria-hidden="true" />
          {episode.progress_pct ?? 0}%
        </span>
      )
    case 'upcoming':
      return (
        <button
          type="button"
          onClick={() => showToast('Coming soon.')}
          className="inline-flex h-7.5 items-center gap-1.5 whitespace-nowrap rounded-full border border-st-requested/40 px-3 text-[12.5px] font-semibold text-st-requested hover:bg-st-requested/8"
        >
          <Bell className="size-3.5" aria-hidden="true" />
          Notify me
        </button>
      )
    case 'missing':
      return (
        <span className="whitespace-nowrap text-[12.5px] text-muted">Not on server</span>
      )
    default:
      return null
  }
}
