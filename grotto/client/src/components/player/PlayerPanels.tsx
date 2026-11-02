import { useEffect, useState } from 'react'
import { Check } from 'lucide-react'
import { getTitleSeasonApiTitlesTmdbIdSeasonsSeasonNumberGet as getSeason } from '@/api'
import type { EpisodeDetail, PlayStart, SeasonDetail } from '@/api'
import { CAPTION_SIZE_OPTIONS, SPEED_OPTIONS } from '@/lib/playback'
import { formatAirDate, tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'

/**
 * The three panels that slide up from the player's controls: audio and
 * subtitles, playback settings, and the episode list.
 *
 * All three share a shell and two controls - a checked option row and a
 * segmented toggle - because the design uses the same two shapes throughout
 * and they should be the same two shapes in the markup.
 */

/** The panel shell: a card above the controls, right-aligned like the design. */
function Panel({
  label,
  columns,
  children,
}: {
  label: string
  /** The audio and settings panels are two columns; episodes is one. */
  columns?: boolean
  children: React.ReactNode
}) {
  return (
    <div
      role="dialog"
      aria-label={label}
      // Marks the panel as "inside", so the player's dismiss-on-press handler
      // leaves presses on its own options alone. See Player's onPointerDown.
      data-player-panel
      className={cn(
        'absolute bottom-24 right-[clamp(16px,3vw,40px)] z-4 max-h-[calc(100%-200px)] overflow-y-auto rounded-lg border border-line bg-surface/97 p-4 shadow-[0_20px_50px_rgba(0,0,0,0.8)]',
        'max-nav:inset-x-3 max-nav:bottom-21 max-nav:w-auto',
        columns
          ? 'grid grid-cols-2 gap-x-7 gap-y-2 max-nav:grid-cols-1'
          : 'w-[min(440px,calc(100%-32px))] max-nav:w-auto',
      )}
    >
      {children}
    </div>
  )
}

function Heading({ children, gap }: { children: React.ReactNode; gap?: boolean }) {
  return (
    <h5
      className={cn(
        'mb-1.5 text-[11.5px] font-semibold tracking-[0.06em] text-faint',
        gap && 'mt-4',
      )}
    >
      {children}
    </h5>
  )
}

/** One radio row with a check when it's chosen, and an optional right note. */
function Option({
  label,
  note,
  checked,
  onSelect,
}: {
  label: string
  note?: string | null
  checked: boolean
  onSelect: () => void
}) {
  return (
    <button
      type="button"
      role="menuitemradio"
      aria-checked={checked}
      onClick={onSelect}
      className={cn(
        'flex w-full items-center gap-2.5 rounded-card px-2.5 py-2 text-left text-sm transition-colors',
        checked ? 'font-medium text-fg' : 'text-fg-2 hover:bg-white/7 hover:text-fg',
      )}
    >
      <Check
        className={cn('size-4 shrink-0 text-accent', !checked && 'invisible')}
        aria-hidden="true"
      />
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {note && <small className="shrink-0 pl-3 text-xs text-faint">{note}</small>}
    </button>
  )
}

/** The pill toggle: caption size, caption background, speed. */
function Segmented<T extends string | number | boolean>({
  label,
  options,
  value,
  onChange,
}: {
  label: string
  options: { value: T; label: string }[]
  value: T
  onChange: (value: T) => void
}) {
  return (
    <div role="group" aria-label={label} className="flex gap-[3px] rounded-md bg-white/6 p-[3px]">
      {options.map((option) => (
        <button
          key={String(option.value)}
          type="button"
          aria-pressed={value === option.value}
          onClick={() => onChange(option.value)}
          className={cn(
            'h-7.5 flex-1 rounded-sm text-[13px] font-medium transition-colors',
            value === option.value
              ? 'bg-card text-fg'
              : 'text-muted hover:text-fg',
          )}
        >
          {option.label}
        </button>
      ))}
    </div>
  )
}

/* -------------------------------------------------------------------------
   Audio and subtitles
   ------------------------------------------------------------------------- */

export function CaptionsPanel({
  payload,
  audioIndex,
  subtitleId,
  captionSize,
  captionBox,
  onAudio,
  onSubtitle,
  onCaptionSize,
  onCaptionBox,
}: {
  payload: PlayStart
  audioIndex: number | null
  /** The chosen track's id, or null for off. */
  subtitleId: number | null
  captionSize: string
  captionBox: boolean
  onAudio: (index: number) => void
  onSubtitle: (id: number | null) => void
  onCaptionSize: (size: string) => void
  onCaptionBox: (box: boolean) => void
}) {
  // Direct play hands the browser the whole file, and a `<video>` element
  // gives no way to pick between its audio tracks - so switching audio is an
  // HLS-only capability, and saying so is better than a menu that lies.
  const canSwitchAudio = payload.mode === 'hls'

  return (
    <Panel label="Audio and subtitles" columns>
      <div>
        <Heading>Audio</Heading>
        {payload.audio_tracks.length ? (
          payload.audio_tracks.map((track) => (
            <Option
              key={track.index}
              label={track.label}
              checked={
                audioIndex === track.index ||
                (audioIndex === null && Boolean(track.default))
              }
              onSelect={() => onAudio(track.index)}
            />
          ))
        ) : (
          <p className="px-2.5 py-2 text-sm text-muted">No audio tracks.</p>
        )}
        {!canSwitchAudio && payload.audio_tracks.length > 1 && (
          <p className="mt-2 px-2.5 text-xs leading-snug text-faint">
            Switching audio needs the converted stream. Pick a quality under
            Settings to change track.
          </p>
        )}
      </div>

      <div>
        <Heading>Subtitles</Heading>
        <Option label="Off" checked={subtitleId === null} onSelect={() => onSubtitle(null)} />
        {payload.subtitle_tracks.map((track) => (
          <Option
            key={track.id}
            label={track.label}
            checked={subtitleId === track.id}
            onSelect={() => onSubtitle(track.id)}
          />
        ))}

        <Heading gap>Subtitle size</Heading>
        <Segmented
          label="Subtitle size"
          value={captionSize}
          onChange={onCaptionSize}
          options={CAPTION_SIZE_OPTIONS.map(([value, label]) => ({ value, label }))}
        />

        <Heading gap>Subtitle background</Heading>
        <Segmented
          label="Subtitle background"
          value={captionBox}
          onChange={onCaptionBox}
          options={[
            { value: false, label: 'Shadow' },
            { value: true, label: 'Box' },
          ]}
        />
      </div>
    </Panel>
  )
}

/* -------------------------------------------------------------------------
   Quality and speed
   ------------------------------------------------------------------------- */

export function SettingsPanel({
  payload,
  quality,
  speed,
  autoplayNext,
  onQuality,
  onSpeed,
  onAutoplayNext,
}: {
  payload: PlayStart
  quality: string
  speed: number
  autoplayNext: boolean
  onQuality: (id: string) => void
  onSpeed: (rate: number) => void
  onAutoplayNext: (on: boolean) => void
}) {
  return (
    <Panel label="Playback settings" columns>
      <div>
        <Heading>Quality</Heading>
        {payload.qualities.map((option) => (
          <Option
            key={option.id}
            label={
              option.id === 'original' && payload.source_quality
                ? `Original · ${payload.source_quality}`
                : option.label
            }
            note={option.note}
            checked={quality === option.id}
            onSelect={() => onQuality(option.id)}
          />
        ))}
      </div>

      <div>
        <Heading>Speed</Heading>
        <Segmented
          label="Speed"
          value={speed}
          onChange={onSpeed}
          options={SPEED_OPTIONS.map((rate) => ({ value: rate, label: `${rate}×` }))}
        />

        {payload.kind !== 'movie' && (
          <>
            <Heading gap>Next episode</Heading>
            <Segmented
              label="Autoplay next episode"
              value={autoplayNext}
              onChange={onAutoplayNext}
              options={[
                { value: true, label: 'Autoplay' },
                { value: false, label: 'Off' },
              ]}
            />
          </>
        )}
      </div>
    </Panel>
  )
}

/* -------------------------------------------------------------------------
   Episodes
   ------------------------------------------------------------------------- */

/** Episode states with a file behind them, so they can be switched to. */
const PLAYABLE = new Set(['ready'])

export function EpisodesPanel({
  payload,
  onPick,
}: {
  payload: PlayStart
  onPick: (season: number, episode: number) => void
}) {
  const season = payload.season ?? 1
  const [result, setResult] = useState<{ key: string; season?: SeasonDetail } | null>(null)

  // Keyed by the request it answers, so a slow response for the previous
  // episode's season can't land over the one asked for. Same shape as
  // EpisodeList in the detail modal.
  const requestKey = `${payload.tmdb_id}:${payload.kind}:${season}`
  const answered = result?.key === requestKey
  const loaded = answered ? (result?.season ?? null) : null

  useEffect(() => {
    let active = true
    const key = `${payload.tmdb_id}:${payload.kind}:${season}`

    getSeason({
      path: { tmdb_id: payload.tmdb_id, season_number: season },
      query: { kind: payload.kind },
    })
      .then(({ data, error }) => {
        if (active) setResult({ key, season: error || !data ? undefined : data })
      })
      .catch(() => {
        if (active) setResult({ key })
      })

    return () => {
      active = false
    }
  }, [payload.tmdb_id, payload.kind, season])

  return (
    <Panel label="Episodes">
      <Heading>Season {season}</Heading>

      {!answered && <p className="px-1 py-3 text-sm text-muted">Loading episodes…</p>}

      {answered && !loaded && (
        <p className="px-1 py-3 text-sm text-muted">
          Episodes couldn&rsquo;t be loaded.
        </p>
      )}

      {loaded?.episodes.map((episode) => (
        <EpisodeRow
          key={episode.number}
          episode={episode}
          now={episode.number === payload.episode}
          onPick={() => onPick(season, episode.number)}
        />
      ))}
    </Panel>
  )
}

function EpisodeRow({
  episode,
  now,
  onPick,
}: {
  episode: EpisodeDetail
  now: boolean
  onPick: () => void
}) {
  const playable = PLAYABLE.has(episode.status)
  const still = tmdbImage(episode.still_path, 'w185')

  return (
    <button
      type="button"
      disabled={!playable}
      aria-current={now ? 'true' : undefined}
      onClick={onPick}
      className={cn(
        'grid w-full grid-cols-[22px_116px_minmax(0,1fr)] items-center gap-3 rounded-card p-2 text-left',
        now && 'bg-white/8',
        playable ? 'hover:bg-white/5' : 'cursor-default',
      )}
    >
      <span className="text-[15px] text-fg-2">{episode.number}</span>

      <span className="relative block aspect-video overflow-hidden rounded-[5px] bg-card">
        {still && (
          <img
            src={still}
            alt=""
            loading="lazy"
            className={cn('size-full object-cover', !playable && 'saturate-50 brightness-60')}
          />
        )}
        {/* The viewer's own progress through this episode, which is what the
            panel is scanned for: where was I. */}
        {!now && episode.watch_percent ? (
          <span className="absolute inset-x-0 bottom-0 h-[3px] bg-white/20">
            <span
              className="block h-full bg-accent"
              style={{ width: `${episode.watch_percent}%` }}
            />
          </span>
        ) : null}
      </span>

      <span className="min-w-0">
        <span className="block truncate text-sm font-medium text-fg">
          {episode.name ?? `Episode ${episode.number}`}
        </span>
        <span className={cn('block truncate text-xs', now ? 'text-accent' : 'text-muted')}>
          {now ? 'Now playing' : episodeNote(episode)}
        </span>
      </span>
    </button>
  )
}

/** The one line under an episode's name: where it stands, or where you are. */
function episodeNote(episode: EpisodeDetail): string {
  if (episode.watched) return 'Watched'
  if (episode.time_left_label) return episode.time_left_label
  switch (episode.status) {
    case 'downloading':
      return `Downloading ${episode.progress_pct ?? 0}%`
    case 'upcoming':
      return `Airs ${formatAirDate(episode.air_date) ?? 'soon'}`
    case 'missing':
      return 'Not on server'
    default:
      return episode.runtime ? `${episode.runtime}m` : ''
  }
}
