import assert from 'node:assert/strict'
import test from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup, renderToString } from 'react-dom/server'
import { createServer } from 'vite'

test('a refused request says why, and still rejects', async (t) => {
  const toasts = []
  globalThis.recordToast = (message) => toasts.push(message)
  let status = 429
  globalThis.fetch = async () =>
    new Response(JSON.stringify({ detail: 'refused' }), {
      status,
      headers: { 'Content-Type': 'application/json' },
    })

  const vite = await createServer({
    // The test needs no settings, and must not depend on a local .env.
    envDir: false,
    logLevel: 'error',
    server: { middlewareMode: true, ws: false },
    plugins: [
      {
        name: 'record-toasts',
        enforce: 'pre',
        load: (id) =>
          id.endsWith('/ToastContext.tsx')
            ? 'export const useToast = () => ({ showToast: globalThis.recordToast })'
            : null,
      },
    ],
  })
  t.after(() => vite.close())
  const { client } = await vite.ssrLoadModule('/src/api/client.gen.ts')
  // The browser resolves relative URLs itself; Node needs an origin.
  client.setConfig({ baseUrl: 'http://grotto.test' })
  const { TitleStateProvider, useTitleState } = await vite.ssrLoadModule(
    '/src/context/TitleStateContext.tsx',
  )

  let state
  const Grab = () => {
    state = useTitleState()
    return null
  }
  renderToString(createElement(TitleStateProvider, null, createElement(Grab)))

  const ask = () =>
    state.requestEpisodes(
      { title_id: 'tv-1', title: 'Show', status: 'partial', indexer: null },
      [[1, 1]],
    )
  const lastToast = () => renderToStaticMarkup(toasts.at(-1))

  await assert.rejects(ask())
  assert.match(lastToast(), /all your requests for today/)

  status = 503
  await assert.rejects(ask())
  assert.match(lastToast(), /Try again in a moment/)
})
