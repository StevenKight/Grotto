import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Hls from 'hls.js'
import { saveProgressApiMeProgressPut as saveProgress } from '@/api'
import type { PlayStart } from '@/api'
import { recoveryPoint } from '@/lib/mediaRecovery'

/**
 * Attaches a stream to a `<video>` element and keeps the server posted.
 *
 * Everything stateful about actually playing lives here, so the player
 * component is only layout and input. Three jobs:
 *
 * 1. **Attach the source.** A direct-play URL goes straight on the element.
 *    An HLS playlist goes through hls.js, or straight on the element in the
 *    few browsers hls.js can't run in.
 * 2. **Mirror the element's state into React.** The `<video>` element is the
 *    source of truth for time, duration, and whether it is playing - reading
 *    it through events rather than keeping a parallel copy is what stops the
 *    scrub bar and the real position drifting apart.
 * 3. **Save progress.** Every PROGRESS_INTERVAL_MS while playing, and on
 *    pause, close, and page-hide.
 */

/** How often progress is written while playing. The plan's ten seconds. */
const PROGRESS_INTERVAL_MS = 10_000

/**
 * Don't bother saving a position that has barely moved.
 *
 * The interval fires on a timer rather than on movement, so a paused player
 * left open would otherwise rewrite the same number every ten seconds.
 */
const PROGRESS_MIN_DELTA_S = 2

export interface PlaybackState {
  /** Seconds. Mirrors the element, updated on timeupdate. */
  position: number
  /**
   * Seconds. The element's duration once known, falling back to the server's
   * probe - which is what makes the scrub bar drawable before the first
   * frame arrives.
   */
  duration: number
  playing: boolean
  /** True while the element has nothing to play yet. Drives the spinner. */
  loading: boolean
  /** How far ahead the browser has buffered, in seconds. */
  buffered: number
  muted: boolean
  volume: number
  /** A message when the stream failed outright, for the error state. */
  error: string | null
}

export interface PlaybackControls {
  togglePlay: () => void
  seekTo: (seconds: number) => void
  seekBy: (seconds: number) => void
  setVolume: (value: number) => void
  toggleMute: () => void
  setSpeed: (rate: number) => void
}

export function usePlaybackEngine(
  payload: PlayStart | null,
  options: { onEnded?: () => void } = {},
): {
  videoRef: React.RefObject<HTMLVideoElement | null>
  state: PlaybackState
  controls: PlaybackControls
} {
  const videoRef = useRef<HTMLVideoElement>(null)
  const hlsRef = useRef<Hls | null>(null)

  // The last position written, so the interval can skip a no-op write.
  const savedAt = useRef(0)
  // Held in a ref as well as state: the unmount cleanup has to save the
  // position it stopped at, and reading state in a cleanup closure would read
  // whatever it was when the effect ran.
  const positionRef = useRef(0)
  const durationRef = useRef(0)
  // Which file that position is in, and where the current source starts.
  const fileRef = useRef<string | null>(null)
  const resumeRef = useRef(0)
  // The chosen playback rate. Loading a source resets the element's own
  // playbackRate to 1, so the rate has to be re-applied once the new one is
  // ready - and that means remembering it somewhere the element isn't.
  const speedRef = useRef(1)

  // Volume and mute outlive one file: switching episode shouldn't reset them.
  // They are seeded from the element's defaults and then owned here.
  const [state, setState] = useState<PlaybackState>({
    position: 0,
    duration: 0,
    playing: false,
    loading: true,
    buffered: 0,
    muted: false,
    volume: 1,
    error: null,
  })

  const onEnded = options.onEnded

  /* --------------------------------------------------------------------
     Saving progress
     -------------------------------------------------------------------- */

  const write = useCallback(
    (position: number, duration: number) => {
      if (!payload) return
      // Nothing to say about a file whose length we don't know: the server
      // computes "watched" as a percentage, and it would have no denominator.
      if (!duration) return
      savedAt.current = position

      // Fire and forget. A failed save is not worth interrupting playback
      // over - the next one is ten seconds away, and the worst case is
      // resuming from slightly further back than you stopped.
      saveProgress({
        body: { file_id: payload.file_id, position_s: position, duration_s: duration },
        // Or the browser may cancel the save made as the tab closes.
        keepalive: true,
      }).catch(() => {})
    },
    [payload],
  )

  // The periodic save. Only while playing: a paused player is not making
  // progress, and the pause itself already wrote one.
  useEffect(() => {
    if (!payload || !state.playing) return

    const timer = window.setInterval(() => {
      if (Math.abs(positionRef.current - savedAt.current) < PROGRESS_MIN_DELTA_S) return
      write(positionRef.current, durationRef.current)
    }, PROGRESS_INTERVAL_MS)

    return () => window.clearInterval(timer)
  }, [payload, state.playing, write])

  // Closing the tab or navigating away mid-film has to count. `pagehide`
  // rather than `beforeunload`, which is not fired reliably on mobile.
  useEffect(() => {
    if (!payload) return
    const onHide = () => write(positionRef.current, durationRef.current)
    window.addEventListener('pagehide', onHide)
    return () => window.removeEventListener('pagehide', onHide)
  }, [payload, write])

  // The last write, when the player closes or switches file. This is the one
  // that matters most: it is the position the viewer actually stopped at.
  useEffect(() => {
    if (!payload) return
    return () => {
      write(positionRef.current, durationRef.current)
    }
  }, [payload, write])

  /* --------------------------------------------------------------------
     Attaching the stream
     -------------------------------------------------------------------- */

  useEffect(() => {
    const video = videoRef.current
    if (!video || !payload) return

    let cancelled = false
    // Refs rather than state: nothing renders from these until an event
    // fires, and setting state synchronously in an effect body is what
    // causes a cascading render. The element's own `loadstart` and
    // `loadedmetadata` events are what put the new file's numbers on screen.
    //
    // The same file at another quality or audio track carries on from where it
    // was. The server's answer would be the start, once past the point where a
    // title counts as watched.
    if (fileRef.current !== payload.file_id) {
      fileRef.current = payload.file_id
      positionRef.current = payload.resume_position_s
    }
    resumeRef.current = positionRef.current
    durationRef.current = payload.duration_s ?? 0
    savedAt.current = positionRef.current

    const fail = (message: string) => {
      if (!cancelled) setState((current) => ({ ...current, error: message, loading: false }))
    }

    if (payload.mode === 'hls') {
      // hls.js first, even where the browser plays HLS itself: Chrome's own
      // player misses the exact spot on a jump, and converts the start of the
      // film on a resume. An iPhone too old for hls.js has only its own.
      if (Hls.isSupported()) {
        const hls = new Hls({
          // The segments are transcoded on demand, so the first one of a
          // fresh seek takes as long as ffmpeg takes. The defaults give up
          // well before that and drop the stream.
          manifestLoadingTimeOut: 30_000,
          fragLoadingTimeOut: 60_000,
          fragLoadingMaxRetry: 4,
          // Or it converts the start of the film before the seek below.
          startPosition: resumeRef.current,
        })
        hlsRef.current = hls
        let lastFailed: number | null = null
        hls.on(Hls.Events.ERROR, (_event, data) => {
          // hls.js reloads by itself for this one, fatal or not, so it has to be
          // counted here too or the same spot can fail for ever.
          const reset = data.details === Hls.ErrorDetails.MEDIA_SOURCE_REQUIRES_RESET
          if (!data.fatal && !reset) return
          // A fatal media error is often recoverable by re-attaching, which
          // is cheaper than making the viewer press Play again.
          if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
            const at = recoveryPoint(positionRef.current, lastFailed)
            if (at !== null) {
              // Re-attaching loads the metadata again, which seeks to this.
              lastFailed = resumeRef.current = at
              // At 0, hls.js restarts from this rather than from the video.
              hls.config.startPosition = at
              hls.recoverMediaError()
              return
            }
            // Stopped first: a reload still under way would clear the message.
            // Other errors leave what is already buffered playing.
            hls.destroy()
            hlsRef.current = null
          }
          fail("This stream stopped working. Try again in a moment.")
        })
        hls.loadSource(payload.url)
        hls.attachMedia(video)
      } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
        video.src = payload.url
      } else {
        fail("This browser can't play the converted stream.")
      }
    } else {
      video.src = payload.url
    }

    return () => {
      cancelled = true
      if (hlsRef.current) {
        hlsRef.current.destroy()
        hlsRef.current = null
      }
      // Dropping the source is what stops the browser carrying on
      // downloading a film nobody is watching any more.
      video.removeAttribute('src')
      video.load()
    }
  }, [payload])

  /* --------------------------------------------------------------------
     Mirroring the element
     -------------------------------------------------------------------- */

  useEffect(() => {
    const video = videoRef.current
    if (!video || !payload) return

    // A fresh source - a new episode, or the same one at another quality -
    // starts over from the resume point with nothing buffered. Done on the
    // element's own event rather than in the attaching effect's body, so the
    // reset is driven by the element reaching that state.
    const onLoadStart = () =>
      setState((current) => ({
        ...current,
        position: resumeRef.current,
        duration: payload.duration_s ?? 0,
        playing: false,
        loading: true,
        buffered: 0,
        error: null,
      }))

    const onLoadedMetadata = () => {
      const resume = resumeRef.current
      // Seeking to the resume point has to wait for metadata: before that the
      // element has no duration and the seek is silently dropped.
      if (resume > 0 && Math.abs(video.currentTime - resume) > 1) {
        video.currentTime = resume
      }
      const duration = Number.isFinite(video.duration) && video.duration > 0
        ? video.duration
        : (payload.duration_s ?? 0)
      durationRef.current = duration
      // The new source came up at 1x; put the chosen rate back.
      video.playbackRate = speedRef.current
      setState((current) => ({ ...current, duration, loading: false }))
      // Autoplay can be refused - a browser that hasn't seen a gesture on
      // this origin yet - and that is not an error state. The viewer presses
      // Play and it works.
      void video.play().catch(() => {})
    }

    const onTimeUpdate = () => {
      // An element being reloaded reports 0, which must not be kept or saved.
      if (video.readyState === 0) return
      positionRef.current = video.currentTime
      setState((current) => ({ ...current, position: video.currentTime }))
    }

    const onProgress = () => {
      const { buffered } = video
      if (!buffered.length) return
      setState((current) => ({ ...current, buffered: buffered.end(buffered.length - 1) }))
    }

    const onPlay = () => setState((current) => ({ ...current, playing: true, loading: false }))
    const onPause = () => {
      setState((current) => ({ ...current, playing: false }))
      write(positionRef.current, durationRef.current)
    }
    const onWaiting = () => setState((current) => ({ ...current, loading: true }))
    const onPlaying = () => setState((current) => ({ ...current, loading: false }))
    const onVolumeChange = () =>
      setState((current) => ({ ...current, muted: video.muted, volume: video.volume }))
    const onError = () =>
      setState((current) => ({
        ...current,
        loading: false,
        error: "This file couldn't be played.",
      }))
    const onEndedEvent = () => {
      // Mark it finished at the real end rather than at the 90% threshold,
      // so a film watched to the credits is recorded as watched to the end.
      write(durationRef.current, durationRef.current)
      setState((current) => ({ ...current, playing: false }))
      onEnded?.()
    }

    video.addEventListener('loadstart', onLoadStart)
    video.addEventListener('loadedmetadata', onLoadedMetadata)
    video.addEventListener('timeupdate', onTimeUpdate)
    video.addEventListener('progress', onProgress)
    video.addEventListener('play', onPlay)
    video.addEventListener('pause', onPause)
    video.addEventListener('waiting', onWaiting)
    video.addEventListener('playing', onPlaying)
    video.addEventListener('volumechange', onVolumeChange)
    video.addEventListener('error', onError)
    video.addEventListener('ended', onEndedEvent)

    return () => {
      video.removeEventListener('loadstart', onLoadStart)
      video.removeEventListener('loadedmetadata', onLoadedMetadata)
      video.removeEventListener('timeupdate', onTimeUpdate)
      video.removeEventListener('progress', onProgress)
      video.removeEventListener('play', onPlay)
      video.removeEventListener('pause', onPause)
      video.removeEventListener('waiting', onWaiting)
      video.removeEventListener('playing', onPlaying)
      video.removeEventListener('volumechange', onVolumeChange)
      video.removeEventListener('error', onError)
      video.removeEventListener('ended', onEndedEvent)
    }
  }, [payload, write, onEnded])

  /* --------------------------------------------------------------------
     Controls
     -------------------------------------------------------------------- */

  const togglePlay = useCallback(() => {
    const video = videoRef.current
    if (!video) return
    if (video.paused) void video.play().catch(() => {})
    else video.pause()
  }, [])

  const seekTo = useCallback((seconds: number) => {
    const video = videoRef.current
    if (!video) return
    const duration = durationRef.current || video.duration || 0
    const target = Math.min(Math.max(seconds, 0), duration ? duration - 0.25 : seconds)
    video.currentTime = target
    // A reload goes back to the last place chosen, even the start.
    positionRef.current = resumeRef.current = target
    setState((current) => ({ ...current, position: target }))
  }, [])

  const seekBy = useCallback(
    (seconds: number) => seekTo(positionRef.current + seconds),
    [seekTo],
  )

  const setVolume = useCallback((value: number) => {
    const video = videoRef.current
    if (!video) return
    const clamped = Math.min(Math.max(value, 0), 1)
    video.volume = clamped
    // Dragging the slider to zero is how people mute, so treat it as that
    // rather than leaving an unmuted player at zero volume.
    video.muted = clamped === 0
  }, [])

  const toggleMute = useCallback(() => {
    const video = videoRef.current
    if (!video) return
    video.muted = !video.muted
    // Unmuting something that was dragged to zero has to put the sound back,
    // or the button appears to do nothing.
    if (!video.muted && video.volume === 0) video.volume = 0.5
  }, [])

  const setSpeed = useCallback((rate: number) => {
    speedRef.current = rate
    const video = videoRef.current
    if (video) video.playbackRate = rate
  }, [])

  // Memoised: the object is a dependency of effects in the player, and a
  // fresh one every render would re-run all of them on every frame of
  // playback - which is sixty re-runs a second while the time updates.
  const controls = useMemo(
    () => ({ togglePlay, seekTo, seekBy, setVolume, toggleMute, setSpeed }),
    [togglePlay, seekTo, seekBy, setVolume, toggleMute, setSpeed],
  )

  return { videoRef, state, controls }
}
