import { useEffect, useRef, type ReactNode } from 'react'

/**
 * "Are you sure?", for requesting what no indexer had.
 *
 * A native modal dialog, which keeps focus inside itself and sits above
 * everything, the title page included. Escape cancels it and goes no further,
 * and focus returns to whatever had it.
 */
export default function ConfirmRequest({
  children,
  onAnswer,
}: {
  children: ReactNode
  onAnswer: (request: boolean) => void
}) {
  const ref = useRef<HTMLDialogElement>(null)

  useEffect(() => {
    const before = document.activeElement as HTMLElement | null
    const dialog = ref.current
    dialog?.showModal()
    return () => {
      dialog?.close()
      before?.focus()
    }
  }, [])

  return (
    <dialog
      ref={ref}
      aria-labelledby="confirm-title"
      aria-describedby="confirm-body"
      // The title page listens for Escape on the document.
      onKeyDown={(event) => {
        if (event.key === 'Escape') event.stopPropagation()
      }}
      onCancel={(event) => {
        event.preventDefault()
        onAnswer(false)
      }}
      className="m-auto w-[min(440px,calc(100vw-32px))] rounded-xl border border-line bg-surface p-6 text-fg backdrop:bg-black/70"
    >
      <h2 id="confirm-title" className="mb-2.5 font-display text-xl font-semibold">
        Not available right now
      </h2>
      <p id="confirm-body" className="mb-5 leading-relaxed text-fg-2">
        {children}
      </p>
      <div className="flex justify-end gap-2.5">
        <button
          type="button"
          onClick={() => onAnswer(false)}
          className="h-10.5 rounded-card bg-white/12 px-4.5 text-sm font-semibold transition-colors hover:bg-white/20"
        >
          Cancel
        </button>
        <button
          type="button"
          onClick={() => onAnswer(true)}
          className="h-10.5 rounded-card bg-accent px-4.5 text-sm font-semibold text-on-accent transition-colors hover:bg-accent-hover"
        >
          Request anyway
        </button>
      </div>
    </dialog>
  )
}
