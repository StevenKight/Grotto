import type { AnimeDetail, TitleDetail } from '@/api'
import { isPlayable } from '@/lib/availability'
import { formatMonthYear, formatPartialDate, formatScore } from '@/lib/format'

/**
 * The definition list beside the overview: cast, crew, genres, and - when
 * the title is actually on the server - what's on disk.
 *
 * The "On your server" facts only appear when there's a file to describe.
 * Showing "Subtitles: —" for something nobody has downloaded is noise.
 *
 * An anime also gets what AniDB knows.
 */
export default function DetailFacts({
  title,
  anime,
}: {
  title: TitleDetail
  anime: AnimeDetail | null
}) {
  const facts: Array<[string, string]> = []

  const cast = title.cast.length ? title.cast : (anime?.cast ?? [])
  if (cast.length) {
    const names = cast.slice(0, 4).map((person) => person.name)
    facts.push(['Cast', cast.length > 4 ? `${names.join(', ')}, more` : names.join(', ')])
  }

  // The design shows one crew line, worded by role: "Directed by" for a
  // film, "Created by" for a show.
  if (title.crew.length) {
    const job = title.crew[0].job
    const label = job === 'Creator' ? 'Created by' : `${job}ed by`
    facts.push([label, title.crew.map((person) => person.name).join(', ')])
  }

  if (title.genres.length) {
    facts.push(['Genres', title.genres.join(', ')])
  }

  if (anime) facts.push(...animeFacts(anime))

  const onServer = isPlayable(title.availability) || title.availability.status === 'downloading'
  if (onServer) {
    const quality = title.availability.quality
    const audio = title.audio_languages.join(' · ')
    const line = [quality, audio].filter(Boolean).join(' · ')
    if (line) facts.push(['On your server', line])
    if (title.subtitle_languages.length) {
      facts.push(['Subtitles', title.subtitle_languages.join(', ')])
    }
    const added = formatMonthYear(title.availability.available_at)
    if (added) facts.push(['Added', added])
  }

  if (!facts.length) return null

  return (
    <dl className="m-0 grid content-start gap-2.5 text-[13px] leading-normal">
      {facts.map(([term, value]) => (
        <div key={term}>
          <dt className="inline text-faint after:content-[':_']">{term}</dt>
          <dd className="m-0 inline text-fg-2">{value}</dd>
        </div>
      ))}
    </dl>
  )
}

function animeFacts(anime: AnimeDetail): Array<[string, string]> {
  const facts: Array<[string, string]> = []
  if (anime.other_titles.length) {
    facts.push(['Also known as', anime.other_titles.join(' · ')])
  }

  const from = formatPartialDate(anime.aired_from)
  const to = formatPartialDate(anime.aired_to)
  const aired = to && to !== from ? `${from} – ${to}` : from
  const episodes = anime.episode_count ?? 0
  const count = episodes > 1 ? `${episodes} episodes` : null
  if (from) facts.push(['First aired', [aired, count].filter(Boolean).join(' · ')])

  const score = formatScore(anime.rating)
  if (score) {
    facts.push(['AniDB rating', `${score} / 10 from ${anime.votes.toLocaleString()} votes`])
  }
  return facts
}
