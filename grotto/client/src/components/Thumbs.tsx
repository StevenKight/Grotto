import { ThumbsDown, ThumbsUp } from 'lucide-react'
import { cn } from '@/lib/utils'

/**
 * One rating level, drawn as one or two thumbs.
 *
 * The four levels are told apart by *how many* thumbs and which way up, not by
 * colour or a number: Dislike is one thumb down, Hate is two, Like is one up,
 * Love is two. That reads at a glance and survives being rendered at 15px on a
 * card button.
 */
export default function Thumbs({
  count,
  down,
  className,
}: {
  count: number
  down: boolean
  className?: string
}) {
  const Icon = down ? ThumbsDown : ThumbsUp

  return (
    <span className={cn('inline-flex items-center', count > 1 && '-space-x-1')}>
      {Array.from({ length: count }, (_, index) => (
        <Icon key={index} className={cn('size-4', className)} aria-hidden="true" />
      ))}
    </span>
  )
}
