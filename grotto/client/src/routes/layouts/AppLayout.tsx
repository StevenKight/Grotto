// src/routes/layouts/AppLayout.tsx
import { Navigate, Outlet, useLocation } from 'react-router'
import { useAuth } from '@/context/AuthContext'
import { TitleStateProvider } from '@/context/TitleStateContext'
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
 */
export default function AppLayout() {
  const { isAuthenticated, loading } = useAuth()
  const location = useLocation()

  if (loading) return null

  if (!isAuthenticated) {
    // Remember where they were headed so sign-in can return them there.
    return <Navigate to="/login" replace state={{ from: location }} />
  }

  return (
    <TitleStateProvider>
      <div className="flex min-h-svh flex-col">
        <TopNav />
        <main className="flex-1 pt-[var(--nav-h)]">
          <Outlet />
        </main>
        <SiteFooter />
        <TabBar />
      </div>
    </TitleStateProvider>
  )
}
