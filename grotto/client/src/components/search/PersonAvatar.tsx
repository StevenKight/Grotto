import { tmdbImage } from '@/lib/tmdb'
import { cn } from '@/lib/utils'

/**
 * A person's portrait, or their initials when TMDB has no photo.
 *
 * The fallback is coloured from the name rather than from a palette, so the
 * same person is the same colour on every visit and a row of people doesn't
 * come out as a row of identical grey circles.
 */
export default function PersonAvatar({
  name,
  profilePath,
  className,
}: {
  name: string
  profilePath?: string | null
  /** Sets the size and text size; the shape and colour are here. */
  className?: string
}) {
  const photo = tmdbImage(profilePath, 'w185')
  const hue = hueOf(name)

  return (
    <span
      aria-hidden="true"
      className={cn(
        'grid shrink-0 place-items-center overflow-hidden rounded-full bg-card font-display font-semibold tracking-wide text-white/85',
        className,
      )}
      style={
        photo
          ? undefined
          : {
              background: `radial-gradient(80% 80% at 30% 20%, hsl(${hue} 30% 42%), hsl(${hue} 26% 22%))`,
            }
      }
    >
      {photo ? (
        <img src={photo} alt="" loading="lazy" className="size-full object-cover" />
      ) : (
        initials(name)
      )}
    </span>
  )
}

/** "Keanu Reeves" -> "KR". Two letters is all the circle has room for. */
function initials(name: string): string {
  return name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((word) => word[0]?.toUpperCase() ?? '')
    .join('')
}

/** A stable hue for a name, so the colour is the person's rather than random. */
function hueOf(name: string): number {
  let hash = 0
  for (const character of name) {
    hash = (hash * 31 + character.codePointAt(0)!) % 360
  }
  return hash
}
