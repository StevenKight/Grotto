import { Link } from 'react-router'
import type { SearchPerson } from '@/api'
import PersonAvatar from '@/components/search/PersonAvatar'
import { personPath } from '@/lib/categoryPath'

/**
 * The people a search matched.
 *
 * A link rather than a button, because opening a person is a different page's
 * worth of state - it has its own URL, so Back closes it and a person can be
 * linked to.
 */
export default function PeopleRow({
  people,
  limit,
  onOpen,
}: {
  people: SearchPerson[]
  /** How many to show. The All chip shows a handful; the People chip shows them all. */
  limit: number
  /** Called when one is opened, which commits the search to recents. */
  onOpen: () => void
}) {
  return (
    <section aria-labelledby="people-heading" className="gutter-x pb-6.5 pt-2.5">
      <h2
        id="people-heading"
        className="mb-3.5 font-display text-[clamp(17px,1.6vw,21px)] font-semibold leading-tight"
      >
        People
      </h2>

      <div className="flex flex-wrap gap-x-2.5 gap-y-2">
        {people.slice(0, limit).map((person) => (
          <Link
            key={person.tmdb_id}
            to={personPath(person.tmdb_id, person.name)}
            onClick={onOpen}
            className="grid w-33 justify-items-center gap-0.5 rounded-[10px] px-1.5 py-2.5 text-center transition-colors hover:bg-white/4"
          >
            <PersonAvatar
              name={person.name}
              profilePath={person.profile_path}
              className="mb-2 size-21 text-[26px]"
            />
            <b className="line-clamp-2 text-sm font-semibold">{person.name}</b>
            <span className="line-clamp-2 text-xs text-muted">
              {[person.role, person.known_for?.[0]].filter(Boolean).join(' · ')}
            </span>
          </Link>
        ))}
      </div>
    </section>
  )
}
