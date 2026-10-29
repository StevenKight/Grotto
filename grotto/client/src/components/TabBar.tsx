import { NavLink } from 'react-router'
import { cn } from '@/lib/utils'
import { NAV_LINKS } from '@/components/nav-links'

/**
 * The mobile tab bar.
 *
 * Replaces the top nav's links at 760px and below, where they're hidden. The
 * body reserves space for it in index.css, and it respects the home-indicator
 * inset on iOS.
 */
export default function TabBar() {
  return (
    <nav
      aria-label="Primary"
      className="fixed inset-x-0 bottom-0 z-50 hidden h-[var(--tabbar-h)] grid-cols-5 border-t border-line bg-bg/96 backdrop-blur-[10px] pb-[env(safe-area-inset-bottom)] max-nav:grid"
    >
      {NAV_LINKS.map(({ to, label, icon: Icon }) => (
        <NavLink
          key={to}
          to={to}
          end={to === '/'}
          className={({ isActive }) =>
            cn(
              'grid content-center justify-items-center gap-[3px] text-[11px] font-medium',
              isActive ? 'text-accent' : 'text-faint',
            )
          }
        >
          <Icon className="size-[22px]" aria-hidden="true" />
          {label}
        </NavLink>
      ))}
    </nav>
  )
}
