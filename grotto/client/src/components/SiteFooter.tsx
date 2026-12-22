/**
 * The page footer.
 *
 * The notice is not decoration: attribution is required by the terms of
 * both sources, which is where Radarr and Sonarr get their text and artwork.
 */
export default function SiteFooter() {
  return (
    <footer className="flex flex-wrap justify-between gap-x-6 gap-y-2 border-t border-line pt-6 pb-10 gutter-x text-xs text-faint">
      <span>Grotto · your home media server</span>
      <span>
        Metadata from TMDB, TheTVDB and AniDB. Grotto isn&rsquo;t endorsed or certified by any of them.
      </span>
    </footer>
  )
}
