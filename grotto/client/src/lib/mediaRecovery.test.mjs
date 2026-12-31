import assert from 'node:assert/strict'
import test from 'node:test'
import { recoveryPoint } from './mediaRecovery.ts'

test('a decoding error is recovered from once per spot', () => {
  assert.equal(recoveryPoint(42, null), 42)
  assert.equal(recoveryPoint(42.5, 42), null)
  // The start of the film is a spot like any other.
  assert.equal(recoveryPoint(0, null), 0)
  assert.equal(recoveryPoint(0, 42), 0)
  // Somewhere else in the film.
  assert.equal(recoveryPoint(900, 42), 900)
})
