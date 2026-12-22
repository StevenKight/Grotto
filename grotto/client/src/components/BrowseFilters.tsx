import type { BrowseAudio, BrowseAvailability, BrowseSort } from '@/api'
import { cn } from '@/lib/utils'

/**
 * Browse all's sticky filter bar: availability chips, then genre, sort, and
 * (for anime) audio.
 *
 * The chips carry no counts: the API doesn't report any.
 */

const CHIPS: { value: BrowseAvailability; label: string; dot?: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'on', label: 'On your server', dot: 'bg-st-ready' },
  { value: 'coming', label: 'Coming soon', dot: 'bg-st-downloading' },
  { value: 'not', label: 'Not on server', dot: 'bg-st-missing' },
]

const SORTS: { value: BrowseSort; label: string }[] = [
  { value: 'added', label: 'Recently added' },
  { value: 'rating', label: 'Highest rated' },
  { value: 'year', label: 'Newest release' },
  { value: 'az', label: 'A to Z' },
]

const AUDIO: { value: BrowseAudio; label: string }[] = [
  { value: 'any', label: 'Sub and dub' },
  { value: 'dub', label: 'Dubbed only' },
]

export interface BrowseFilterState {
  availability: BrowseAvailability
  genre: string | null
  sort: BrowseSort
  audio: BrowseAudio
}

export default function BrowseFilters({
  state,
  genres,
  showAudio,
  onChange,
}: {
  state: BrowseFilterState
  /** Genre names for this category, from the API. */
  genres: string[]
  /** Only anime has a dub/sub distinction worth filtering on. */
  showAudio: boolean
  onChange: (next: Partial<BrowseFilterState>) => void
}) {
  return (
    <div className="sticky top-[calc(var(--nav-h)+var(--cat-bar-h))] z-40 mb-1 flex flex-wrap items-center gap-x-3 gap-y-2.5 bg-bg px-[var(--gutter)] pb-4 pt-2.5 max-nav:static max-nav:gap-2 max-nav:pt-1.5">
      <div role="group" aria-label="Availability" className="flex flex-wrap gap-1.5">
        {CHIPS.map((chip) => (
          <button
            key={chip.value}
            type="button"
            aria-pressed={state.availability === chip.value}
            onClick={() => onChange({ availability: chip.value })}
            className={cn(
              'inline-flex h-9 items-center gap-[7px] rounded-full border px-3.5 text-[13px] font-medium transition-colors',
              state.availability === chip.value
                ? 'border-fg bg-fg text-bg'
                : 'border-line bg-surface text-fg-2 hover:border-white/25 hover:text-fg',
            )}
          >
            {chip.dot && (
              <i aria-hidden="true" className={cn('size-[7px] rounded-full', chip.dot)} />
            )}
            {chip.label}
          </button>
        ))}
      </div>

      <Select
        label="Genre"
        value={state.genre ?? 'all'}
        options={[
          { value: 'all', label: 'All genres' },
          ...genres.map((genre) => ({ value: genre, label: genre })),
        ]}
        onChange={(value) => onChange({ genre: value === 'all' ? null : value })}
      />

      <Select
        label="Sort by"
        value={state.sort}
        options={SORTS}
        onChange={(value) => onChange({ sort: value as BrowseSort })}
      />

      {showAudio && (
        <Select
          label="Audio"
          value={state.audio}
          options={AUDIO}
          onChange={(value) => onChange({ audio: value as BrowseAudio })}
        />
      )}
    </div>
  )
}

function Select({
  label,
  value,
  options,
  onChange,
}: {
  label: string
  value: string
  options: { value: string; label: string }[]
  onChange: (value: string) => void
}) {
  return (
    <select
      aria-label={label}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      className="h-9 rounded-full border border-line bg-surface px-3 text-[13px] font-medium text-fg-2 transition-colors hover:border-white/25 hover:text-fg"
    >
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </select>
  )
}
