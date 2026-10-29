/**
 * The page footer.
 *
 * The TMDB notice is not decoration: attribution is required by TMDB's terms,
 * and TMDB is the only metadata source Grotto uses.
 */
export default function SiteFooter() {
  return (
    <footer className="flex flex-wrap justify-between gap-x-6 gap-y-2 border-t border-line pt-6 pb-10 gutter-x text-xs text-faint">
      <span>Grotto · your home media server</span>
      <span>
        Metadata and images from TMDB. Grotto isn&rsquo;t endorsed or certified by TMDB.
      </span>
    </footer>
  )
}
