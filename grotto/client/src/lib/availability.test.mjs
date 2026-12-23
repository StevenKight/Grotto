import assert from 'node:assert/strict'
import test from 'node:test'
import { createServer } from 'vite'

test('the indexers only speak for titles the server has not got', async (t) => {
  const vite = await createServer({
    // The test needs no settings, and must not depend on a local .env.
    configFile: false,
    envFile: false,
    server: { middlewareMode: true, ws: false },
    appType: 'custom',
    logLevel: 'silent',
  })
  t.after(() => vite.close())
  const { indexerBadge, needsCheck } = await vite.ssrLoadModule('/src/lib/availability.ts')

  assert.equal(indexerBadge('missing', 'checking').label, 'Checking…')
  assert.equal(indexerBadge('missing', 'available').label, 'Available')
  assert.equal(indexerBadge('missing', 'not_found').label, 'Not found yet')
  // Not queued keeps the server's own wording, and so does anything here.
  assert.equal(indexerBadge('missing', 'unknown'), null)
  assert.equal(indexerBadge('missing', null), null)
  assert.equal(indexerBadge('ready', 'not_found'), null)

  const card = (status, indexer_state) => ({ availability: { status }, indexer_state })
  assert.equal(needsCheck(card('missing', 'unknown')), true)
  assert.equal(needsCheck(card('missing', 'checking')), true)
  assert.equal(needsCheck(card('missing', 'not_found')), false)
  assert.equal(needsCheck(card('requested', 'unknown')), false)
})
