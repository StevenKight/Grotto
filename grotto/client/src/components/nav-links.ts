import { Bookmark, Film, Home, Sparkles, Tv } from 'lucide-react'
import type { LucideIcon } from 'lucide-react'

/**
 * The five primary destinations, shared by the top nav and the mobile tab bar
 * so they can never drift apart.
 *
 * Icons are only drawn in the tab bar; the top nav is text.
 */
export interface NavLink {
  to: string
  label: string
  icon: LucideIcon
}

export const NAV_LINKS: NavLink[] = [
  { to: '/', label: 'Home', icon: Home },
  { to: '/movies', label: 'Movies', icon: Film },
  { to: '/shows', label: 'Shows', icon: Tv },
  { to: '/anime', label: 'Anime', icon: Sparkles },
  { to: '/my-list', label: 'My list', icon: Bookmark },
]
