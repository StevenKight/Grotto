/** A page's one line of text, when there is nothing else to show on it. */
export default function Notice({ children }: { children: React.ReactNode }) {
  return <p className="gutter-x py-24 text-center text-muted">{children}</p>
}
