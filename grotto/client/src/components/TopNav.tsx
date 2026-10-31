import { useEffect, useRef, useState } from 'react'
import { Link, NavLink, useNavigate } from 'react-router'
import { Bell, Search } from 'lucide-react'
import { useAuth } from '@/context/AuthContext'
import { cn } from '@/lib/utils'
import GrottoLogo from '@/components/GrottoLogo'
import { NAV_LINKS } from '@/components/nav-links'

/**
 * The fixed top navigation.
 *
 * It starts as a gradient over the hero and goes solid once the page scrolls,
 * which is what keeps a backdrop readable behind it. The links collapse on
 * narrow screens, where the tab bar takes over.
 */
export default function TopNav() {
  const { user, logout } = useAuth()
  const navigate = useNavigate()
  const [solid, setSolid] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onScroll = () => setSolid(window.scrollY > 8)
    onScroll()
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [])

  // Close the avatar menu on an outside click or Escape.
  useEffect(() => {
    if (!menuOpen) return

    const onPointerDown = (event: MouseEvent) => {
      if (!menuRef.current?.contains(event.target as Node)) setMenuOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMenuOpen(false)
    }

    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [menuOpen])

  const initials = user?.username ? user.username.slice(0, 2).toUpperCase() : '?'

  async function handleSignOut() {
    setMenuOpen(false)
    await logout()
    navigate('/login', { replace: true })
  }

  return (
    <header
      className={cn(
        'fixed inset-x-0 top-0 z-50 flex h-[var(--nav-h)] items-center gap-8 gutter-x transition-[background,box-shadow] duration-250 max-nav:gap-4',
        solid
          ? 'bg-bg/96 shadow-[0_1px_0_var(--color-line)]'
          : 'bg-linear-to-b from-bg/90 to-transparent',
      )}
    >
      <Link
        to="/"
        aria-label="Grotto home"
        className="flex items-center gap-2 font-display text-[21px] font-bold leading-none tracking-[0.08em] text-accent"
      >
        <GrottoLogo className="size-[26px]" />
        GROTTO
      </Link>

      <nav aria-label="Primary" className="flex gap-6 max-nav:hidden">
        {NAV_LINKS.map(({ to, label }) => (
          <NavLink
            key={to}
            to={to}
            end={to === '/'}
            className={({ isActive }) =>
              cn(
                'relative py-1.5 text-sm font-medium transition-colors',
                isActive
                  ? 'text-fg after:absolute after:inset-x-0 after:-bottom-[3px] after:h-0.5 after:rounded-sm after:bg-accent'
                  : 'text-muted hover:text-fg',
              )
            }
          >
            {label}
          </NavLink>
        ))}
      </nav>

      <div className="relative ml-auto flex items-center gap-1" ref={menuRef}>
        {/* Teal while you're on the search page, like a nav link's underline:
            the icon is the only thing marking that destination up here. */}
        <NavLink
          to="/search"
          aria-label="Search"
          className={({ isActive }) =>
            cn(
              'grid size-10 place-items-center rounded-full transition-colors hover:bg-white/8',
              isActive ? 'text-accent' : 'text-fg-2 hover:text-fg',
            )
          }
        >
          <Search className="size-5" aria-hidden="true" />
        </NavLink>

        {/* Notifications arrive with the calendar slice; the bell holds its
            place in the shell until then. */}
        <button
          type="button"
          aria-label="Notifications"
          disabled
          className="grid size-10 place-items-center rounded-full text-fg-2 transition-colors disabled:cursor-default disabled:text-faint"
        >
          <Bell className="size-5" aria-hidden="true" />
        </button>

        <button
          type="button"
          onClick={() => setMenuOpen((open) => !open)}
          aria-expanded={menuOpen}
          aria-haspopup="menu"
          title={user ? `Signed in as ${user.username}` : undefined}
          className="ml-2 grid size-8 place-items-center rounded-card bg-accent text-[13px] font-semibold text-on-accent"
        >
          {initials}
        </button>

        {menuOpen && (
          <div
            role="menu"
            className="absolute right-0 top-13 w-56 rounded-[10px] border border-line bg-surface p-2 shadow-[0_18px_40px_rgba(0,0,0,0.67)]"
          >
            <div className="px-2 py-1.5">
              <p className="truncate text-sm font-semibold text-fg">{user?.username}</p>
              <p className="truncate text-xs text-faint">{user?.email}</p>
            </div>
            <button
              type="button"
              role="menuitem"
              onClick={handleSignOut}
              className="mt-1 w-full rounded-card px-2 py-2 text-left text-sm text-fg-2 transition-colors hover:bg-white/5 hover:text-fg"
            >
              Sign out
            </button>
          </div>
        )}
      </div>
    </header>
  )
}
