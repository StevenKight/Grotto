import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ArrowLeft,
  Captions,
  Layers,
  Maximize,
  Minimize,
  Pause,
  Play,
  RotateCcw,
  RotateCw,
  SkipForward,
  Sliders,
  Volume2,
  VolumeX,
} from 'lucide-react'
import {
  clearProgressApiMeProgressFileIdDelete as clearProgress,
  getPreferencesApiMePreferencesGet as getPreferences,
  startPlayApiPlayPost as startPlay,
  updatePreferencesApiMePreferencesPut as updatePreferences,
} from '@/api'
import type { PlayStart, Preferences } from '@/api'
import EndCard from '@/components/player/EndCard'
import {
  CaptionsPanel,
  EpisodesPanel,
  SettingsPanel,
} from '@/components/player/PlayerPanels'
import Scrubber from '@/components/player/Scrubber'
import { usePlaybackEngine } from '@/components/player/usePlaybackEngine'
import { usePlayer, type PlayerTarget } from '@/context/PlayerContext'
import { useToast } from '@/context/ToastContext'
import {
  CAPTION_SIZES,
  endCardAt,
  formatClock,
  inIntro,
  playerSubheading,
} from '@/lib/playback'
import { artUrl } from '@/lib/format'
import { cn } from '@/lib/utils'

/**
 * The full-screen player.
 *
 * Rendered once by the app shell and shown whenever the player context has a
 * target, for the same reason the detail modal is: Play is pressed from Home,
 * from a rail, and from inside an open modal, and closing has to put you back
 * on the page you came from with its data intact.
 *
 * The controls fade after IDLE_MS of no movement while playing, which is what
 * makes it a player rather than a page with a video on it.
 */

/** How long the controls stay up after the last movement. */
const IDLE_MS = 3000

/** How long the "Resumed from…" chip stays on screen. */
const CHIP_MS = 6000

type Panel = 'captions' | 'settings' | 'episodes' | null

export default function Player() {
  const { target } = usePlayer()
  if (!target) return null
  // Keyed on the target so switching episode rebuilds rather than animating
  // one episode's state into another's - the same reason the detail modal is
  // keyed. The nonce is in the key so replaying what is already open works.
  return <Stage key={`${target.titleId}-${target.season}-${target.episode}-${target.nonce}`} target={target} />
}

function Stage({ target }: { target: PlayerTarget }) {
  const { play, close } = usePlayer()
  const { showToast } = useToast()

  // The fetch result carries the request it answers, so "is this loading?" is
  // derived rather than toggled - the same shape the detail modal uses. A
  // quality change mid-film can't leave the previous stream's payload on
  // screen, and nothing has to reset state on the way in.
  const [result, setResult] = useState<{
    key: string
    payload?: PlayStart
    error?: string
  } | null>(null)

  // Player settings. Seeded from the server's stored preferences and then
  // owned here, because they change far too often to round-trip each one
  // before applying it.
  const [quality, setQuality] = useState('original')
  const [audioIndex, setAudioIndex] = useState<number | null>(null)
  // `'auto'` means "whichever track the file marks default", resolved during
  // render. A real id or null is the viewer having chosen, including choosing
  // Off - which is why Off can't be represented by the auto state.
  const [subtitleChoice, setSubtitleChoice] = useState<number | null | 'auto'>('auto')
  const [captionSize, setCaptionSize] = useState('M')
  const [captionBox, setCaptionBox] = useState(false)
  const [autoplayNext, setAutoplayNext] = useState(true)
  const [speed, setSpeed] = useState(1)

  const [panel, setPanel] = useState<Panel>(null)
  const [uiVisible, setUiVisible] = useState(true)
  const [fullscreen, setFullscreen] = useState(false)
  const [scrubbing, setScrubbing] = useState(false)
  const [cardDismissed, setCardDismissed] = useState(false)

  const rootRef = useRef<HTMLDivElement>(null)
  const idleTimer = useRef(0)

  /* --------------------------------------------------------------------
     Loading the stream
     -------------------------------------------------------------------- */

  // Quality and audio are part of the key on purpose: changing either
  // re-signs and re-opens the stream, which is exactly what a quality switch
  // *is*.
  const requestKey = `${target.titleId}:${target.season}:${target.episode}:${target.nonce}:${quality}:${audioIndex}`
  const answered = result?.key === requestKey
  const payload = answered ? (result?.payload ?? null) : null
  const loadError = (answered && result?.error) || null

  // The episode the first answer opened. A quality change asks for that one,
  // or finishing it meanwhile would switch to the next.
  const opened = useRef({ season: target.season, episode: target.episode })

  useEffect(() => {
    let active = true
    const key = requestKey

    startPlay({
      body: {
        title_id: target.titleId,
        season: opened.current.season ?? null,
        episode: opened.current.episode ?? null,
        quality,
        audio_track: audioIndex,
      },
    })
      .then(({ data, response }) => {
        if (!active) return
        if (data) opened.current = { season: data.season, episode: data.episode }
        setResult(
          data
            ? { key, payload: data }
            : {
                key,
                error:
                  response?.status === 409
                    ? "That isn't on your server yet."
                    : "That couldn't be played right now.",
              },
        )
      })
      .catch(() => {
        if (active) {
          setResult({ key, error: "That couldn't be played right now." })
        }
      })

    return () => {
      active = false
    }
  }, [requestKey, target.titleId, quality, audioIndex])

  // Stored preferences, once per open. Applied as the starting point rather
  // than enforced: a choice made during this film wins over them.
  useEffect(() => {
    let active = true

    getPreferences()
      .then(({ data }) => {
        if (!active || !data) return
        if (data.subtitle_size) setCaptionSize(data.subtitle_size)
        if (data.subtitle_bg !== null && data.subtitle_bg !== undefined) {
          setCaptionBox(data.subtitle_bg)
        }
        if (data.autoplay_next !== null && data.autoplay_next !== undefined) {
          setAutoplayNext(data.autoplay_next)
        }
      })
      .catch(() => {})

    return () => {
      active = false
    }
  }, [])

  const savePreference = useCallback((values: Preferences) => {
    updatePreferences({ body: values }).catch(() => {})
  }, [])

  /* --------------------------------------------------------------------
     Playback
     -------------------------------------------------------------------- */

  const onEnded = useCallback(() => {
    // Running out with autoplay armed goes straight on; otherwise the card
    // is already up and the viewer decides.
    if (autoplayNext && payload?.next_episode?.playable) {
      play({
        titleId: payload.title_id,
        season: payload.next_episode.season,
        episode: payload.next_episode.number,
        title: payload.title,
        backdropPath: payload.backdrop_path,
      })
    }
  }, [autoplayNext, payload, play])

  const { videoRef, state, controls } = usePlaybackEngine(payload, { onEnded })

  const duration = state.duration || payload?.duration_s || 0

  // Derived rather than stored: the file's own default track until the viewer
  // picks one. Storing it would mean writing state from an effect the moment
  // the payload arrived, and then racing that write against a viewer who
  // chose "Off" in the meantime.
  const subtitleId =
    subtitleChoice === 'auto'
      ? (payload?.subtitle_tracks.find((track) => track.default)?.id ?? null)
      : subtitleChoice

  // Turning the chosen caption track on, and every other one off.
  //
  // `mode` is the only thing that actually shows a text track. It has to be
  // set imperatively on the TextTrack object - there is no React prop for it,
  // and the `default` attribute is only honoured for tracks present in the
  // markup before the element loads.
  //
  // Keyed on the payload as well, because replacing the source rebuilds the
  // track list and the modes come back as 'disabled'.
  useEffect(() => {
    const video = videoRef.current
    if (!video) return

    const apply = () => {
      // Walked as `<track>` *elements* rather than through
      // `video.textTracks`, so each one can be identified by the id it was
      // rendered with. Indexing into textTracks would assume the list holds
      // exactly our tracks in our order, and an HLS manifest carrying its
      // own subtitle renditions would shift every index by one.
      video.querySelectorAll('track').forEach((element) => {
        const id = Number(element.dataset.trackId)
        const mode = subtitleId !== null && id === subtitleId ? 'showing' : 'disabled'
        // Assigning the same mode again restarts the cue search, so only
        // write when it actually differs.
        if (element.track && element.track.mode !== mode) element.track.mode = mode
      })
    }

    apply()
    // The list fills in asynchronously after a source change, so re-apply as
    // tracks arrive rather than only once.
    video.textTracks.addEventListener('addtrack', apply)
    return () => video.textTracks.removeEventListener('addtrack', apply)
  }, [subtitleId, payload, videoRef])

  // Re-applied on every payload too: loading a new source resets the
  // element's playbackRate to 1, so a quality switch would silently drop a
  // chosen speed.
  useEffect(() => {
    controls.setSpeed(speed)
  }, [speed, payload, controls])

  /* --------------------------------------------------------------------
     The idle fade
     -------------------------------------------------------------------- */

  const poke = useCallback(() => {
    setUiVisible(true)
    window.clearTimeout(idleTimer.current)
    idleTimer.current = window.setTimeout(() => setUiVisible(false), IDLE_MS)
  }, [])

  // The initial fade timer. The controls already start visible, so this only
  // has to arm the countdown - no state is written on the way in.
  useEffect(() => {
    idleTimer.current = window.setTimeout(() => setUiVisible(false), IDLE_MS)
    return () => window.clearTimeout(idleTimer.current)
  }, [])

  /* --------------------------------------------------------------------
     The end card
     -------------------------------------------------------------------- */

  // Derived from where the playhead is, so seeking back out of the credits
  // withdraws the card for free. Dismissing it is the one piece of state:
  // "Watch credits" means leave me alone, not ask me again in four seconds.
  const pastCredits = Boolean(
    payload && duration && state.position > 1 && state.position >= endCardAt(payload, duration),
  )
  const cardShown = pastCredits && !cardDismissed

  const startNext = useCallback(() => {
    const next = payload?.next_episode
    if (!payload || !next?.playable) return
    play({
      titleId: payload.title_id,
      season: next.season,
      episode: next.number,
      title: payload.title,
      backdropPath: payload.backdrop_path,
    })
  }, [payload, play])

  // Anything that isn't "watching" pins the controls up.
  const controlsUp =
    uiVisible || !state.playing || panel !== null || scrubbing || cardShown

  /* --------------------------------------------------------------------
     Fullscreen
     -------------------------------------------------------------------- */

  const toggleFullscreen = useCallback(() => {
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {})
      return
    }
    rootRef.current
      ?.requestFullscreen()
      .catch(() => showToast("Full screen isn't available here."))
  }, [showToast])

  useEffect(() => {
    const onChange = () => setFullscreen(Boolean(document.fullscreenElement))
    document.addEventListener('fullscreenchange', onChange)
    return () => document.removeEventListener('fullscreenchange', onChange)
  }, [])

  /* --------------------------------------------------------------------
     Leaving
     -------------------------------------------------------------------- */

  const leave = useCallback(() => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {})
    close()
  }, [close])

  // The page behind doesn't scroll while the player is up.
  useEffect(() => {
    const previous = document.documentElement.style.overflow
    document.documentElement.style.overflow = 'hidden'
    return () => {
      document.documentElement.style.overflow = previous
    }
  }, [])

  /* --------------------------------------------------------------------
     Keyboard
     -------------------------------------------------------------------- */

  const toggleSubtitles = useCallback(() => {
    if (subtitleId !== null) {
      setSubtitleChoice(null)
      showToast('Subtitles off.')
      return
    }
    const first = payload?.subtitle_tracks[0]
    if (!first) {
      showToast('This file has no subtitles.')
      return
    }
    setSubtitleChoice(first.id)
    showToast(`Subtitles: ${first.label}.`)
  }, [payload, showToast, subtitleId])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      // Typing in a field inside the player - there is none today, but the
      // handler is global and capturing - must not be swallowed.
      const node = event.target as HTMLElement | null
      if (node?.closest('input, textarea, select, [contenteditable]')) return

      // Ctrl+F is the browser's, but still not for the page underneath.
      if (event.ctrlKey || event.altKey || event.metaKey) {
        event.stopImmediatePropagation()
        return
      }

      poke()
      const key = event.key.length === 1 ? event.key.toLowerCase() : event.key

      switch (key) {
        case ' ':
        case 'k':
          event.preventDefault()
          controls.togglePlay()
          break
        case 'arrowleft':
        case 'ArrowLeft':
          event.preventDefault()
          controls.seekBy(-10)
          break
        case 'arrowright':
        case 'ArrowRight':
          event.preventDefault()
          controls.seekBy(10)
          break
        case 'ArrowUp':
          event.preventDefault()
          controls.setVolume(state.volume + 0.1)
          break
        case 'ArrowDown':
          event.preventDefault()
          controls.setVolume(state.volume - 0.1)
          break
        case 'm':
          controls.toggleMute()
          break
        case 'f':
          toggleFullscreen()
          break
        case 'c':
          toggleSubtitles()
          break
        case 'Escape':
          // Escape closes an open panel first, then the player. Two meanings
          // for one key, in the order you'd expect them.
          if (panel) setPanel(null)
          else leave()
          break
        case '/':
          // Swallowed rather than handled: the shell opens search on "/"
          // from anywhere, and anywhere does not include the middle of a
          // film. Falls through to the stopImmediatePropagation below.
          event.preventDefault()
          break
        default:
          return
      }

      // The player owns the keyboard while it is open: "/" must not open
      // search from underneath it, and Escape must not reach the modal.
      event.stopImmediatePropagation()
    }

    document.addEventListener('keydown', onKeyDown, true)
    return () => document.removeEventListener('keydown', onKeyDown, true)
  }, [controls, panel, leave, poke, state.volume, toggleFullscreen, toggleSubtitles])

  /* --------------------------------------------------------------------
     Render
     -------------------------------------------------------------------- */

  const backdrop = artUrl(payload?.backdrop_path ?? target.backdropPath, 'w1280')
  const showSkipIntro = payload ? inIntro(payload, state.position) : false

  return (
    <div
      ref={rootRef}
      className={cn(
        'fixed inset-0 z-90 select-none overflow-hidden bg-black text-fg',
        !controlsUp && 'cursor-none',
      )}
      style={{ ['--caption-size' as string]: CAPTION_SIZES[captionSize] ?? CAPTION_SIZES.M }}
      onPointerMove={poke}
      onPointerDown={(event) => {
        if (!panel) return
        // Only an press *outside* the open panel dismisses it. Without this
        // check the panel closed on its own options: pointerdown fires before
        // click, so the panel unmounted and the button it was aimed at never
        // received the click at all - every option read as "closes the dialog
        // and does nothing".
        const node = event.target as HTMLElement | null
        if (node?.closest('[data-player-panel], [data-panel-toggle]')) return
        setPanel(null)
      }}
    >
      {/* The still behind the picture, so there is something to look at
          while the first segment is transcoded rather than a black box. */}
      {backdrop && !state.playing && (
        <img
          src={backdrop}
          alt=""
          className="absolute inset-0 size-full object-cover opacity-40"
        />
      )}

      <video
        ref={videoRef}
        className="absolute inset-0 size-full bg-black object-contain"
        playsInline
        onLoadedData={() => {
          if (!videoRef.current) return;
          
          // Grab all text tracks loaded in the video element
          const tracks = videoRef.current.textTracks;
          
          for (let i = 0; i < tracks.length; i++) {
            const track = tracks[i];
            
            // When cues load, loop through them and change their layout baseline
            track.addEventListener('cuechange', () => {
              const activeCues = track.activeCues;
              if (activeCues) {
                for (let j = 0; j < activeCues.length; j++) {
                  const cue = activeCues[j] as VTTCue;
                  
                  // 'snapToLines = true' tells the browser to respect numeric increments
                  cue.snapToLines = true; 
                  
                  // -1 is default bottom. -2 or -3 pushes it up line-by-line.
                  cue.line = -3; 
                }
              }
            });
          }
        }}
        onClick={() => {
          if (panel) { setPanel(null); return; }
          controls.togglePlay();
        }}
        onDoubleClick={toggleFullscreen}
      >
        {/* Captions are real text tracks, so the browser renders and
            positions them - including in native fullscreen, where an
            overlaid div would sit behind the video.

            Every track is rendered and the chosen one is turned on through
            its `mode` (see the effect below) rather than only mounting the
            selected one. A `<track>` added to a live element does not get
            `mode = 'showing'` from the `default` attribute, which is why
            subtitles appeared to switch and then showed nothing at all. The
            browser fetches a track's VTT only once its mode leaves
            'disabled', so listing all 38 of them costs nothing. */}
        {payload?.subtitle_tracks.map((track) => (
          <track
            key={track.id}
            data-track-id={track.id}
            kind="subtitles"
            src={track.url}
            srcLang={track.language ?? 'und'}
            label={track.label}
          />
        ))}
      </video>

      <div
        className={cn(
          'pointer-events-none absolute inset-0 bg-linear-to-b from-black/70 via-transparent to-black/85 transition-opacity duration-300',
          controlsUp ? 'opacity-100' : 'opacity-0',
        )}
      />

      {state.loading && !loadError && (
        <div
          role="status"
          aria-label="Loading"
          className="absolute left-1/2 top-1/2 -ml-7 -mt-7 size-14 animate-spin rounded-full border-[3px] border-white/18 border-t-accent"
        />
      )}

      {loadError && (
        <div className="absolute inset-0 grid place-items-center px-6 text-center">
          <div>
            <h2 className="font-display text-2xl font-semibold">{loadError}</h2>
            <button
              type="button"
              onClick={leave}
              className="mt-5 rounded-card bg-fg px-5 py-2.5 font-semibold text-bg"
            >
              Back to browse
            </button>
          </div>
        </div>
      )}

      {state.error && !loadError && (
        <div className="absolute inset-x-0 top-24 z-3 mx-auto w-fit rounded-md bg-surface/95 px-4 py-2.5 text-sm text-fg-2">
          {state.error}
        </div>
      )}

      {/* Top bar: back, and what is playing */}
      <div
        className={cn(
          'absolute inset-x-0 top-0 z-2 flex h-20 items-center gap-3.5 px-[clamp(16px,3vw,40px)] transition-opacity duration-300',
          controlsUp ? 'opacity-100' : 'pointer-events-none opacity-0',
        )}
      >
        <PlayerButton label="Back to browse" onClick={leave}>
          <ArrowLeft className="size-6" aria-hidden="true" />
        </PlayerButton>
        <div className="min-w-0">
          <div className="truncate font-display text-lg font-semibold">
            {payload?.title ?? target.title ?? 'Loading…'}
          </div>
          {payload && (
            <div className="truncate text-[13px] text-fg-2">
              {playerSubheading(payload)}
            </div>
          )}
        </div>
      </div>

      {/* Resumed-from chip */}
      {payload && payload.resume_position_s > 5 && (
        <ResumeChip
          key={payload.file_id}
          position={payload.resume_position_s}
          onStartOver={() => {
            controls.seekTo(0)
            // Start over means start over: the stored position goes too, or
            // the title would still sit in Continue watching at 40%.
            clearProgress({ path: { file_id: payload.file_id } }).catch(() => {})
          }}
        />
      )}

      {/* Skip intro */}
      {payload && showSkipIntro && (
        <button
          type="button"
          onClick={() => controls.seekTo(payload.markers.intro_end_s ?? 0)}
          className="absolute bottom-32 right-[clamp(16px,3vw,40px)] z-3 inline-flex h-11.5 items-center gap-2 rounded-card border-[1.5px] border-white/70 bg-surface/88 px-5 text-[15px] font-semibold transition-colors hover:bg-fg hover:text-bg max-nav:bottom-28"
        >
          Skip intro
          <SkipForward className="size-4.5" aria-hidden="true" />
        </button>
      )}

      {/* The end card */}
      {payload && cardShown && (
        <EndCard
          payload={payload}
          // The countdown runs only while actually playing and only when
          // there is something to count down to. A paused player sitting on
          // the card should stay there.
          autoplay={autoplayNext && state.playing && Boolean(payload.next_episode?.playable)}
          onPlayNext={startNext}
          onDismiss={() => setCardDismissed(true)}
          onClose={leave}
        />
      )}

      {/* Panels */}
      {payload && panel === 'captions' && (
        <CaptionsPanel
          payload={payload}
          audioIndex={audioIndex}
          subtitleId={subtitleId}
          captionSize={captionSize}
          captionBox={captionBox}
          onAudio={(index) => {
            setAudioIndex(index)
            const track = payload.audio_tracks.find((t) => t.index === index)
            savePreference({ audio_lang: track?.language })
            showToast('Switching audio track…')
          }}
          onSubtitle={(id) => {
            setSubtitleChoice(id)
            const track = payload.subtitle_tracks.find((t) => t.id === id)
            // Only a language is saved, which means full subtitles. Off and forced
            // clear it, so what plays next follows its own file.
            savePreference({ subtitle_lang: track && !track.forced ? track.language : null })
          }}
          onCaptionSize={(size) => {
            setCaptionSize(size)
            savePreference({ subtitle_size: size })
          }}
          onCaptionBox={(box) => {
            setCaptionBox(box)
            savePreference({ subtitle_bg: box })
          }}
        />
      )}

      {payload && panel === 'settings' && (
        <SettingsPanel
          payload={payload}
          quality={quality}
          speed={speed}
          autoplayNext={autoplayNext}
          onQuality={(id) => {
            setQuality(id)
            setPanel(null)
            showToast(
              id === 'original'
                ? 'Playing the original file.'
                : `Switched to ${id}. The server converts it as you watch.`,
            )
          }}
          onSpeed={setSpeed}
          onAutoplayNext={(on) => {
            setAutoplayNext(on)
            savePreference({ autoplay_next: on })
          }}
        />
      )}

      {payload && panel === 'episodes' && payload.season !== null && (
        <EpisodesPanel
          payload={payload}
          onPick={(season, episode) => {
            setPanel(null)
            play({
              titleId: payload.title_id,
              season,
              episode,
              title: payload.title,
              backdropPath: payload.backdrop_path,
            })
          }}
        />
      )}

      {/* Bottom bar: the scrub row over the controls */}
      <div
        className={cn(
          'absolute inset-x-0 bottom-0 z-2 px-[clamp(16px,3vw,40px)] pb-4 transition-opacity duration-300',
          controlsUp ? 'opacity-100' : 'pointer-events-none opacity-0',
        )}
      >
        <Scrubber
          position={state.position}
          duration={duration}
          buffered={state.buffered}
          onSeek={controls.seekTo}
          onScrubbingChange={setScrubbing}
        />

        <div className="mt-1 flex items-center gap-1">
          <PlayerButton
            label={state.playing ? 'Pause' : 'Play'}
            onClick={controls.togglePlay}
          >
            {state.playing ? (
              <Pause className="size-6 fill-current" aria-hidden="true" />
            ) : (
              <Play className="size-6 fill-current" aria-hidden="true" />
            )}
          </PlayerButton>

          <div className="flex max-nav:hidden">
            <PlayerButton label="Back 10 seconds" onClick={() => controls.seekBy(-10)}>
              <SkipTen icon="back" />
            </PlayerButton>
            <PlayerButton label="Forward 10 seconds" onClick={() => controls.seekBy(10)}>
              <SkipTen icon="forward" />
            </PlayerButton>
          </div>

          {/* The slider slides out on hover, as the design has it, so the bar
              isn't carrying a permanent volume control. */}
          <div className="group/vol flex items-center max-nav:hidden">
            <PlayerButton
              label={state.muted ? 'Unmute' : 'Mute'}
              onClick={controls.toggleMute}
            >
              {state.muted || state.volume === 0 ? (
                <VolumeX className="size-6" aria-hidden="true" />
              ) : (
                <Volume2 className="size-6" aria-hidden="true" />
              )}
            </PlayerButton>
            <input
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={state.muted ? 0 : state.volume}
              aria-label="Volume"
              onChange={(event) => controls.setVolume(Number(event.target.value))}
              className="w-0 opacity-0 accent-accent transition-[width,opacity,margin] group-hover/vol:mx-2 group-hover/vol:w-22 group-hover/vol:opacity-100 group-focus-within/vol:mx-2 group-focus-within/vol:w-22 group-focus-within/vol:opacity-100"
            />
          </div>

          <div className="min-w-0 flex-1 truncate px-3 text-center text-sm text-fg-2 max-nav:hidden">
            {payload && (
              <>
                <strong className="font-semibold text-fg">{payload.title}</strong>
                {payload.season !== null && ` · ${playerSubheading(payload)}`}
              </>
            )}
          </div>

          {payload?.season !== null && payload?.season !== undefined && (
            <PanelButton
              label="Episodes"
              active={panel === 'episodes'}
              onClick={() => setPanel(panel === 'episodes' ? null : 'episodes')}
            >
              <Layers className="size-6" aria-hidden="true" />
            </PanelButton>
          )}

          <PanelButton
            label="Audio and subtitles"
            active={panel === 'captions'}
            onClick={() => setPanel(panel === 'captions' ? null : 'captions')}
          >
            <Captions className="size-6" aria-hidden="true" />
          </PanelButton>

          <PanelButton
            label="Playback settings"
            active={panel === 'settings'}
            onClick={() => setPanel(panel === 'settings' ? null : 'settings')}
          >
            <Sliders className="size-6" aria-hidden="true" />
          </PanelButton>

          <PlayerButton
            label={fullscreen ? 'Exit full screen' : 'Full screen'}
            onClick={toggleFullscreen}
          >
            {fullscreen ? (
              <Minimize className="size-6" aria-hidden="true" />
            ) : (
              <Maximize className="size-6" aria-hidden="true" />
            )}
          </PlayerButton>
        </div>
      </div>

      {/* Caption styling. A `::cue` rule is the only way to style a real text
          track, and it can't be expressed as a utility class. */}
      <style>{`
        video::cue {
          font-size: var(--caption-size);
          font-weight: 500;
          line-height: 1.35;
          color: #fff;
          background: ${captionBox ? 'rgba(0,0,0,0.76)' : 'transparent'};
          text-shadow: ${captionBox ? 'none' : '0 0 3px #000, 0 2px 6px rgba(0,0,0,0.85)'};
        }
      `}</style>
    </div>
  )
}

/**
 * "Resumed from 13:32 · Start over", for a few seconds after opening.
 *
 * Its own component, keyed on the file, so the auto-hide timer belongs to one
 * appearance of the chip: it starts visible and the effect only has to arm
 * the timeout, rather than the parent writing state the moment a payload
 * arrives.
 */
function ResumeChip({
  position,
  onStartOver,
}: {
  position: number
  onStartOver: () => void
}) {
  const [shown, setShown] = useState(true)

  useEffect(() => {
    const timer = window.setTimeout(() => setShown(false), CHIP_MS)
    return () => window.clearTimeout(timer)
  }, [])

  if (!shown) return null

  return (
    <div className="absolute left-[clamp(16px,3vw,40px)] top-21 z-3 flex items-center gap-2.5 rounded-md bg-surface/92 px-3.5 py-2.5 text-sm text-fg-2">
      Resumed from{' '}
      <strong className="font-semibold tabular-nums text-fg">
        {formatClock(position)}
      </strong>
      <button
        type="button"
        onClick={() => {
          onStartOver()
          setShown(false)
        }}
        className="font-semibold text-accent hover:underline"
      >
        Start over
      </button>
    </div>
  )
}

function PlayerButton({
  label,
  onClick,
  children,
}: {
  label: string
  onClick: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      className="grid size-11 shrink-0 place-items-center rounded-full text-fg transition-[background,transform] hover:bg-white/12 active:scale-95"
    >
      {children}
    </button>
  )
}

function PanelButton({
  label,
  active,
  onClick,
  children,
}: {
  label: string
  active: boolean
  onClick: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      aria-expanded={active}
      // The toggle counts as "inside" too, or pressing it while its own panel
      // is open would close and immediately reopen it.
      data-panel-toggle
      onClick={onClick}
      className={cn(
        'grid size-11 shrink-0 place-items-center rounded-full transition-[background,transform,color] hover:bg-white/12 active:scale-95',
        active ? 'text-accent' : 'text-fg',
      )}
    >
      {children}
    </button>
  )
}

/** The circular-arrow icon with a "10" sitting inside it. */
function SkipTen({ icon }: { icon: 'back' | 'forward' }) {
  const Icon = icon === 'back' ? RotateCcw : RotateCw
  return (
    <span className="relative grid place-items-center">
      <Icon className="size-6" aria-hidden="true" />
      <span className="pointer-events-none absolute text-[8.5px] font-bold">10</span>
    </span>
  )
}
