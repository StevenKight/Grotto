/**
 * Where the access token lives, and how the app hears that a session ended.
 *
 * The access token is short-lived (15 minutes) and kept in localStorage. The
 * refresh token is never visible here: it lives in an httpOnly cookie the
 * browser sends to /api/auth/refresh on its own.
 *
 * `onSessionExpired` exists so the API client can tell the rest of the app
 * that refreshing failed, without importing React.
 */

const TOKEN_KEY = 'access_token'

type Listener = () => void

const listeners = new Set<Listener>()

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

/**
 * Subscribe to session expiry. Returns an unsubscribe function.
 */
export function onSessionExpired(listener: Listener): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/**
 * Drop the access token and tell every listener the session is over.
 */
export function expireSession(): void {
  clearToken()
  listeners.forEach((listener) => listener())
}
