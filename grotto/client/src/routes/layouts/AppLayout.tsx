// src/routes/layouts/AppLayout.tsx
import { useEffect } from 'react'
import { Navigate, Outlet, useLocation, useNavigate } from 'react-router'
import { useAuth } from '@/context/AuthContext'
import { PlayerProvider } from '@/context/PlayerContext'
import { TitleModalProvider, useTitleModal } from '@/context/TitleModalContext'
import { TitleStateProvider } from '@/context/TitleStateContext'
import TitleModal from '@/components/detail/TitleModal'
import Player from '@/components/player/Player'
import TopNav from '@/components/TopNav'
import TabBar from '@/components/TabBar'
import SiteFooter from '@/components/SiteFooter'

/**
 * The signed-in shell: fixed nav on top, mobile tab bar at the bottom, footer
 * under the page. Everything inside <Outlet /> is one of the app's surfaces.
 *
 * The title-state store sits here rather than per page, because the same
 * title shows up on several surfaces at once and pressing + on one of them has
 * to change all of them - including the detail modal, which renders over
 * whichever page is underneath.
 *
 * The modal and the player are siblings of <Outlet /> for the same reason:
 * each covers the page rather than replacing it, so the page it was opened
 * from is still mounted and still has its data when it closes. The player is
 * last so it sits over the modal - Play inside an open title has to put the
 * film in front of the page it was started from.
 */
export default function AppLayout() {
  const { isAuthenticated, loading } = useAuth()
  const location = useLocation()
  const navigate = useNavigate()

  // "/" opens search from anywhere, the way it does in a browser or a mail
  // client. The search page itself focuses the field once it's open.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey) return
      const target = event.target as HTMLElement | null
      if (target?.closest('input, textarea, select, [contenteditable]')) return
      if (window.location.pathname === '/search') return
      event.preventDefault()
      navigate('/search')
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [navigate])

  if (loading) return null

  if (!isAuthenticated) {
    // Remember where they were headed so sign-in can return them there.
    return <Navigate to="/login" replace state={{ from: location }} />
  }

  return (
    <TitleStateProvider>
      <TitleModalProvider>
        <PlayerProvider>
          <Page />
          <TitleModal />
          <Player />
        </PlayerProvider>
      </TitleModalProvider>
    </TitleStateProvider>
  )
}

/** Everything a title window covers, and so out of reach while one is open. */
function Page() {
  const { target } = useTitleModal()
  return (
    <div inert={target !== null} className="flex min-h-svh flex-col">
      <TopNav />
      <main className="flex-1 pt-[var(--nav-h)]">
        <Outlet />
      </main>
      <SiteFooter />
      <TabBar />
    </div>
  )
}
