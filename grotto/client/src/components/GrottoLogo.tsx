/**
 * The Grotto mark: a cave mouth with a darker inner arch.
 *
 * Taken from design/home.html, where it sits to the left of the wordmark in
 * the nav. It inherits the current text colour.
 */
export default function GrottoLogo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true" className={className}>
      <path
        d="M4 28V16C4 9.4 9.4 4 16 4s12 5.4 12 12v12"
        fill="none"
        stroke="currentColor"
        strokeWidth="3"
        strokeLinecap="round"
      />
      <path d="M10 28v-9a6 6 0 0 1 12 0v9" fill="currentColor" opacity=".35" />
    </svg>
  )
}
