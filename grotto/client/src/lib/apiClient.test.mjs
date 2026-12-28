import assert from 'node:assert/strict'
import test from 'node:test'
import { createServer } from 'vite'

const reply = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

/** A fresh copy of the API client, against a fake browser and server. */
async function setup(t, token, respond) {
  const stored = new Map(token ? [['access_token', token]] : [])
  globalThis.window = { location: { origin: 'http://grotto.test' } }
  globalThis.localStorage = {
    getItem: (key) => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
    removeItem: (key) => stored.delete(key),
  }
  const calls = []
  globalThis.fetch = async (input) => {
    const request = input instanceof Request ? input : null
    const path = new URL(request?.url ?? input, 'http://grotto.test').pathname
    calls.push(path)
    return respond(path, request)
  }

  const vite = await createServer({
    // The test needs no settings, and must not depend on a local .env.
    envDir: false,
    logLevel: 'error',
    server: { middlewareMode: true, ws: false },
  })
  t.after(() => vite.close())
  const api = await vite.ssrLoadModule('/src/lib/apiClient.ts')
  // The browser resolves relative URLs itself; Node needs an origin.
  api.client.setConfig({ baseUrl: 'http://grotto.test' })

  return { ...api, stored, calls }
}

test('an expired access token is refreshed when the app opens', async (t) => {
  const { client, stored, calls } = await setup(t, 'expired', (path, request) => {
    if (path === '/api/auth/refresh') return reply(200, { access_token: 'fresh' })
    return request.headers.get('Authorization') === 'Bearer fresh'
      ? reply(200, { username: 'watcher' })
      : reply(401, { detail: 'expired' })
  })

  const { data } = await client.get({ url: '/api/auth/me' })

  assert.deepEqual(calls, ['/api/auth/me', '/api/auth/refresh', '/api/auth/me'])
  assert.equal(data.username, 'watcher')
  assert.equal(stored.get('access_token'), 'fresh')
})

test('a server that is restarting keeps the token', async (t) => {
  const { restoreSession, stored } = await setup(t, 'kept', () => reply(502, {}))

  await assert.rejects(restoreSession())
  assert.equal(stored.get('access_token'), 'kept')
})

test('a refresh that cannot reach the server keeps the token', async (t) => {
  const { restoreSession, stored } = await setup(t, 'kept', (path) =>
    reply(path === '/api/auth/refresh' ? 502 : 401, {}),
  )

  await assert.rejects(restoreSession())
  assert.equal(stored.get('access_token'), 'kept')
})

test('a refused refresh signs out', async (t) => {
  const { restoreSession, stored } = await setup(t, 'old', () => reply(401, {}))

  assert.equal(await restoreSession(), null)
  assert.equal(stored.has('access_token'), false)
})

test('no token and no server is not the same as signed out', async (t) => {
  const { restoreSession } = await setup(t, null, () => reply(502, {}))

  await assert.rejects(restoreSession())
})
