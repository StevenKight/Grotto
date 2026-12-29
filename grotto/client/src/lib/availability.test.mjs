import assert from 'node:assert/strict'
import test from 'node:test'
import { createServer } from 'vite'

async function loadAvailability(t) {
  const vite = await createServer({
    // The test needs no settings, and must not depend on a local .env.
    configFile: false,
    envFile: false,
    server: { middlewareMode: true, ws: false },
    appType: 'custom',
    logLevel: 'silent',
  })
  t.after(() => vite.close())
  return vite.ssrLoadModule('/src/lib/availability.ts')
}

test('a show keeps Play while another episode downloads', async (t) => {
  const { isPlayable } = await loadAvailability(t)

  assert.equal(isPlayable({ status: 'downloading', episodes_have: 50 }), true)
  assert.equal(isPlayable({ status: 'downloading', episodes_have: 0 }), false)
  // A film has no episodes to count.
  assert.equal(isPlayable({ status: 'downloading', episodes_have: null }), false)
  assert.equal(isPlayable({ status: 'partial', episodes_have: 3 }), true)
  assert.equal(isPlayable({ status: 'missing', episodes_have: 0 }), false)
})

test('an upgrading film reads as ready and says how far the upgrade is', async (t) => {
  const { isPlayable, isUpgrading, badgeLabel, availabilityLine } = await loadAvailability(t)
  const film = { status: 'ready', progress_pct: 0, quality: 'WEBDL-1080p' }

  assert.equal(isPlayable(film), true)
  assert.equal(isUpgrading(film), true)
  assert.equal(badgeLabel(film), 'Ready · 0%')
  assert.equal(availabilityLine(film, false), 'On your server · WEBDL-1080p · upgrading 0%')

  const settled = { status: 'ready', progress_pct: null }
  assert.equal(isUpgrading(settled), false)
  assert.equal(badgeLabel(settled), 'Ready')
  assert.equal(isUpgrading({ status: 'downloading', progress_pct: 40 }), false)
})

test('the indexers only speak for titles the server has not got', async (t) => {
  const { indexerBadge, needsCheck, indexerState } = await loadAvailability(t)

  // A card with an answer is newer than one stored earlier, either way round.
  assert.equal(indexerState('available', 'not_found'), 'available')
  assert.equal(indexerState('not_found', 'available'), 'not_found')
  // A card with none picks up what was asked since.
  assert.equal(indexerState('checking', 'not_found'), 'not_found')
  assert.equal(indexerState('unknown', 'available'), 'available')
  // Nothing is asking, so "Checking…" isn't said.
  assert.equal(indexerState('checking', undefined), null)
  assert.equal(indexerState('unknown', undefined), 'unknown')
  assert.equal(indexerState(undefined, undefined), null)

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
