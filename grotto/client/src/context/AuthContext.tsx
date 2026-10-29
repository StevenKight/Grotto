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
  requestPasswordResetApiAuthRequestPasswordResetPost,
  resetPasswordApiAuthResetPasswordPost,
} from '@/api'
import type { UserResponse } from '@/api'
import { refreshAccessToken } from '@/lib/apiClient'
import { clearToken, getToken, onSessionExpired, setToken } from '@/lib/session'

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
  /** True when the signed-in account may use admin-only routes. */
  isAdmin: boolean
  login: (email: string, password: string) => Promise<void>
  register: (email: string, username: string, password: string) => Promise<void>
  logout: () => Promise<void>
  requestPasswordReset: (email: string) => Promise<void>
  resetPassword: (token: string, newPassword: string) => Promise<void>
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

  // Restore the session on mount. An access token only lasts 15 minutes, so a
  // returning visitor usually arrives with an expired one (or none at all) and
  // a live refresh cookie — try that before giving up on them.
  useEffect(() => {
    let cancelled = false

    async function restore() {
      let token = getToken()
      if (!token) {
        token = await refreshAccessToken()
      }

      if (!token) {
        if (!cancelled) setLoading(false)
        return
      }

      const { data, error } = await readUsersMeApiAuthMeGet()
      if (cancelled) return

      if (data) setUser(data)
      else if (error) clearToken()
      setLoading(false)
    }

    restore()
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

  const requestPasswordReset = useCallback(async (email: string) => {
    const { error } = await requestPasswordResetApiAuthRequestPasswordResetPost({
      body: { email },
    })
    if (error) throw new Error(extractErrorMessage(error))
  }, [])

  const resetPassword = useCallback(
    async (token: string, newPassword: string) => {
      const { error } = await resetPasswordApiAuthResetPasswordPost({
        body: { token, new_password: newPassword },
      })
      if (error) throw new Error(extractErrorMessage(error))
    },
    [],
  )

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        isAuthenticated: user !== null,
        isAdmin: user?.role === 'admin',
        login,
        register,
        logout,
        requestPasswordReset,
        resetPassword,
      }}
    >
      {children}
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
