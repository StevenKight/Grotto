import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
} from 'react'

import {
  loginApiAuthLoginPost,
  logoutApiAuthLogoutPost,
  readUsersMeApiAuthMeGet,
  registerApiAuthRegisterPost,
} from '@/api'
import type { UserResponse } from '@/api'
import GrottoLogo from '@/components/GrottoLogo'
import { restoreSession } from '@/lib/apiClient'
import { clearToken, onSessionExpired, setToken } from '@/lib/session'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface AuthContextValue {
  /** The currently authenticated user, or null if not logged in. */
  user: UserResponse | null
  /** True while the initial session is being restored on mount. */
  loading: boolean
  /** True once the session check has completed, regardless of outcome. */
  isAuthenticated: boolean
  login: (email: string, password: string) => Promise<void>
  register: (email: string, username: string, password: string) => Promise<void>
  logout: () => Promise<void>
}

// ---------------------------------------------------------------------------
// Context
// ---------------------------------------------------------------------------

const AuthContext = createContext<AuthContextValue | null>(null)

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function extractErrorMessage(error: unknown): string {
  if (error && typeof error === 'object' && 'detail' in error) {
    const detail = (error as { detail: unknown }).detail
    // FastAPI validation errors come back as a list of per-field objects.
    if (Array.isArray(detail)) {
      const first = detail[0]
      if (first && typeof first === 'object' && 'msg' in first) {
        return String((first as { msg: unknown }).msg)
      }
    }
    return String(detail)
  }
  return 'An unexpected error occurred'
}

// ---------------------------------------------------------------------------
// Provider
// ---------------------------------------------------------------------------

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<UserResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [unreachable, setUnreachable] = useState(false)

  // Restore the session on mount. An access token only lasts 15 minutes, so a
  // returning visitor usually arrives with an expired one (or none at all) and
  // a live refresh cookie — try that before giving up on them.
  useEffect(() => {
    let cancelled = false

    restoreSession()
      .then((restored) => {
        if (!cancelled) setUser(restored)
      })
      .catch(() => {
        if (!cancelled) setUnreachable(true)
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })

    return () => {
      cancelled = true
    }
  }, [])

  // The API client refreshes expired tokens on its own. When even that fails,
  // the session is genuinely over.
  useEffect(() => onSessionExpired(() => setUser(null)), [])

  const login = useCallback(async (email: string, password: string) => {
    const { data, error } = await loginApiAuthLoginPost({
      body: { email, password },
    })
    if (error) throw new Error(extractErrorMessage(error))

    setToken(data!.access_token)

    const { data: me, error: meError } = await readUsersMeApiAuthMeGet()
    if (meError) throw new Error(extractErrorMessage(meError))
    setUser(me!)
  }, [])

  const register = useCallback(
    async (email: string, username: string, password: string) => {
      const { error } = await registerApiAuthRegisterPost({
        body: { email, username, password },
      })
      if (error) throw new Error(extractErrorMessage(error))

      // Auto-login after successful registration.
      await login(email, password)
    },
    [login],
  )

  const logout = useCallback(async () => {
    // Revoke the refresh token server-side so the cookie can't be replayed.
    // A failure here still signs the user out locally.
    try {
      await logoutApiAuthLogoutPost()
    } finally {
      clearToken()
      setUser(null)
    }
  }, [])

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        isAuthenticated: user !== null,
        login,
        register,
        logout,
      }}
    >
      {unreachable ? (
        <div className="min-h-screen bg-bg text-fg flex items-center justify-center px-4">
          <div className="w-full max-w-md text-left">
            <div className="flex items-center justify-center gap-2 mb-8 text-accent">
              <GrottoLogo className="size-8" />
              <h1 className="font-display text-2xl font-bold tracking-[0.08em]">GROTTO</h1>
            </div>

            <div role="alert" className="bg-surface border border-line rounded-xl p-8">
              <h2 className="text-2xl font-bold mb-2 text-center">Can't reach the server</h2>
              <p className="text-muted text-sm mb-6 text-center">It may be restarting.</p>
              <button
                type="button"
                onClick={() => window.location.reload()}
                className="w-full bg-accent hover:bg-accent-hover text-on-accent font-semibold py-2.5 rounded-lg transition-all"
              >
                Try again
              </button>
            </div>
          </div>
        </div>
      ) : (
        children
      )}
    </AuthContext.Provider>
  )
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>')
  return ctx
}
