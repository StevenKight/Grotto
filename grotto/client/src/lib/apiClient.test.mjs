import assert from 'node:assert/strict'
import test from 'node:test'
import { createServer } from 'vite'

test('an expired access token is refreshed when the app opens', async (t) => {
  const stored = new Map([['access_token', 'expired']])
  globalThis.window = { location: { origin: 'http://grotto.test' } }
  globalThis.localStorage = {
    getItem: (key) => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
    removeItem: (key) => stored.delete(key),
  }
  const calls = []
  const reply = (status, body) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    })
  globalThis.fetch = async (input) => {
    const request = input instanceof Request ? input : null
    const path = new URL(request?.url ?? input, 'http://grotto.test').pathname
    calls.push(path)
    if (path === '/api/auth/refresh') return reply(200, { access_token: 'fresh' })
    return request.headers.get('Authorization') === 'Bearer fresh'
      ? reply(200, { username: 'watcher' })
      : reply(401, { detail: 'expired' })
  }

  const vite = await createServer({
    // The test needs no settings, and must not depend on a local .env.
    envDir: false,
    logLevel: 'error',
    server: { middlewareMode: true, ws: false },
  })
  t.after(() => vite.close())
  const { client } = await vite.ssrLoadModule('/src/lib/apiClient.ts')
  // The browser resolves relative URLs itself; Node needs an origin.
  client.setConfig({ baseUrl: 'http://grotto.test' })

  const { data } = await client.get({ url: '/api/auth/me' })

  assert.deepEqual(calls, ['/api/auth/me', '/api/auth/refresh', '/api/auth/me'])
  assert.equal(data.username, 'watcher')
  assert.equal(stored.get('access_token'), 'fresh')
})
