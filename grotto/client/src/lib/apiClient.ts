import { client } from '../api/client.gen'
import { readUsersMeApiAuthMeGet } from '../api'
import type { UserResponse } from '../api'
import { clearToken, expireSession, getToken, setToken } from './session'

/**
 * The API lives behind /api on this same origin: Vite proxies it in dev and
 * nginx proxies it in the container. Same origin is what lets the refresh
 * token sit in a plain SameSite=Lax cookie. VITE_API_URL is an escape hatch
 * for pointing a local client at a remote API.
 */
const BASE_URL = import.meta.env.VITE_API_URL ?? ''

const REFRESH_PATH = '/api/auth/refresh'

/**
 * Auth routes must never trigger a refresh-and-retry of themselves. Reading
 * the profile is the exception: it needs a live access token like any page.
 */
function isAuthRequest(url: string): boolean {
  const { pathname } = new URL(url, window.location.origin)
  return pathname.startsWith('/api/auth/') && pathname !== '/api/auth/me'
}

// One refresh at a time. Several requests failing with a 401 at once (which
// is the normal case when a page loads with an expired token) all wait on the
// same call instead of racing and burning the rotating refresh token.
let inFlightRefresh: Promise<string | null> | null = null

async function requestNewAccessToken(): Promise<string | null> {
  const response = await fetch(`${BASE_URL}${REFRESH_PATH}`, {
    method: 'POST',
    credentials: 'include',
  })

  if (response.status === 401) return null
  if (!response.ok) throw new Error(`Token refresh failed: ${response.status}`)

  const data = (await response.json()) as { access_token?: string }
  if (!data.access_token) throw new Error('Token refresh gave no access token')

  setToken(data.access_token)
  return data.access_token
}

// null means signed out; a throw means the server couldn't be reached.
function refreshAccessToken(): Promise<string | null> {
  if (!inFlightRefresh) {
    inFlightRefresh = requestNewAccessToken().finally(() => {
      inFlightRefresh = null
    })
  }
  return inFlightRefresh
}

/**
 * fetch with transparent token refresh.
 *
 * On a 401 it exchanges the refresh cookie for a new access token and replays
 * the original request once. If the refresh is refused the session is over, so
 * the token is dropped and the app is told to send the user back to sign in. If
 * the refresh can't reach the server, this throws and the token is kept.
 */
async function fetchWithRefresh(
  input: RequestInfo | URL,
  init?: RequestInit,
): Promise<Response> {
  // The SDK always hands us a fully built Request; accept the wider fetch
  // signature anyway so this stays a drop-in replacement.
  const request = input instanceof Request ? input : new Request(input, init)

  // Clone before sending: a Request's body can only be read once.
  const replayable = request.clone()
  const response = await fetch(request)

  if (response.status !== 401 || isAuthRequest(request.url)) {
    return response
  }

  const token = await refreshAccessToken()
  if (!token) {
    expireSession()
    return response
  }

  replayable.headers.set('Authorization', `Bearer ${token}`)
  return fetch(replayable)
}

client.setConfig({
  baseUrl: BASE_URL,
  // Send the refresh cookie even when VITE_API_URL points at another origin.
  credentials: 'include',
  fetch: fetchWithRefresh,
})

// Attach the stored access token to every request.
client.interceptors.request.use((request) => {
  const token = getToken()
  if (token) {
    request.headers.set('Authorization', `Bearer ${token}`)
  }
  return request
})

/**
 * The signed-in user when the app opens, or null if nobody is signed in. Throws
 * if the server can't say, which must not sign anyone out.
 */
export async function restoreSession(): Promise<UserResponse | null> {
  if (!getToken() && !(await refreshAccessToken())) return null

  const { data, response } = await readUsersMeApiAuthMeGet()
  if (data) return data
  if (response?.status === 401) {
    clearToken()
    return null
  }
  throw new Error("Can't reach the server")
}

export { client }
