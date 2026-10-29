import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { Check } from 'lucide-react'

/**
 * The app's one toast.
 *
 * Grotto's confirmations are brief and often undoable ("Added to My list ·
 * Undo"), so there is a single slot at the bottom of the screen: a new toast
 * replaces whatever is showing rather than stacking.
 */

interface ToastOptions {
  /** Shows an Undo button that runs this, then dismisses the toast. */
  undo?: () => void
  /** How long the toast stays up, in milliseconds. */
  duration?: number
}

interface ToastContextValue {
  showToast: (message: ReactNode, options?: ToastOptions) => void
  dismissToast: () => void
}

interface ToastState extends ToastOptions {
  id: number
  message: ReactNode
}

const DEFAULT_DURATION = 4000

const ToastContext = createContext<ToastContextValue | null>(null)

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toast, setToast] = useState<ToastState | null>(null)
  const [visible, setVisible] = useState(false)
  const timers = useRef<number[]>([])

  const clearTimers = useCallback(() => {
    timers.current.forEach(clearTimeout)
    timers.current = []
  }, [])

  const dismissToast = useCallback(() => {
    clearTimers()
    setVisible(false)
    // Let it slide out before it leaves the tree.
    timers.current.push(window.setTimeout(() => setToast(null), 250))
  }, [clearTimers])

  const showToast = useCallback(
    (message: ReactNode, options: ToastOptions = {}) => {
      clearTimers()
      setToast({ id: Date.now(), message, ...options })
      setVisible(true)
      timers.current.push(
        window.setTimeout(dismissToast, options.duration ?? DEFAULT_DURATION),
      )
    },
    [clearTimers, dismissToast],
  )

  useEffect(() => clearTimers, [clearTimers])

  return (
    <ToastContext.Provider value={{ showToast, dismissToast }}>
      {children}
      {toast && (
        <div
          role="status"
          aria-live="polite"
          className={`fixed left-1/2 bottom-7 z-100 flex items-center gap-2.5 rounded-lg border border-line bg-surface px-4 py-3 text-sm text-fg-2 shadow-[0_12px_30px_rgba(0,0,0,0.67)] transition-[opacity,transform] duration-250 max-nav:bottom-20 ${
            visible
              ? '-translate-x-1/2 translate-y-0 opacity-100'
              : 'pointer-events-none -translate-x-1/2 translate-y-5 opacity-0'
          }`}
        >
          <Check className="size-5 shrink-0 text-accent" aria-hidden="true" />
          <span>{toast.message}</span>
          {toast.undo && (
            <button
              type="button"
              onClick={() => {
                toast.undo?.()
                dismissToast()
              }}
              className="ml-1.5 font-semibold text-accent hover:text-accent-hover"
            >
              Undo
            </button>
          )}
        </div>
      )}
    </ToastContext.Provider>
  )
}

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext)
  if (!ctx) throw new Error('useToast must be used inside <ToastProvider>')
  return ctx
}
