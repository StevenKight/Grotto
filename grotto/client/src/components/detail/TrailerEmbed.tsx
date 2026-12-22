import { X } from 'lucide-react'
import { useEffect } from 'react'
import { youtubeEmbed } from '@/lib/format'

/**
 * The trailer, over the detail page.
 *
 * youtube-nocookie rather than the ordinary embed: the whole point of a
 * self-hosted library is that browsing it doesn't hand a third party a
 * record of what you looked at.
 */
export default function TrailerEmbed({
  trailerKey,
  title,
  onClose,
}: {
  trailerKey: string
  title: string
  onClose: () => void
}) {
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        // Close the trailer, not the page behind it.
        event.stopPropagation()
        onClose()
      }
    }
    document.addEventListener('keydown', onKeyDown, true)
    return () => document.removeEventListener('keydown', onKeyDown, true)
  }, [onClose])

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`${title} trailer`}
      className="fixed inset-0 z-100 grid place-items-center bg-black/85 p-4"
      onClick={onClose}
    >
      <div
        className="relative aspect-video w-full max-w-4xl overflow-hidden rounded-xl bg-black"
        onClick={(event) => event.stopPropagation()}
      >
        <iframe
          src={youtubeEmbed(trailerKey)}
          title={`${title} trailer`}
          allow="accelerometer; autoplay; clipboard-write; encrypted-media; picture-in-picture"
          allowFullScreen
          className="size-full border-0"
        />
      </div>
      <button
        type="button"
        onClick={onClose}
        aria-label="Close trailer"
        className="absolute right-4 top-4 grid size-10 place-items-center rounded-full bg-bg/80 text-fg hover:bg-bg"
      >
        <X className="size-5" aria-hidden="true" />
      </button>
    </div>
  )
}
