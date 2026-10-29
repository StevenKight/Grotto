/**
 * A page that exists but has no content yet.
 *
 * Slice 1 ships the shell: every route resolves, is navigable, and names
 * itself. The later slices replace these with real surfaces — rows and a hero
 * for the category pages, results for search, cards for My list.
 */
export default function PagePlaceholder({
  title,
  description,
}: {
  title: string
  description: string
}) {
  return (
    <section className="gutter-x pt-10 pb-16">
      <h1 className="font-display text-[clamp(28px,4vw,44px)] font-bold leading-tight tracking-[-0.01em]">
        {title}
      </h1>
      <p className="mt-3 max-w-xl text-base text-muted">{description}</p>
    </section>
  )
}
