/**
 * Where to carry on from after a fatal decoding error, or null to give up: the
 * same spot failing again after one recovery would only fail for ever.
 */
export function recoveryPoint(
  position: number,
  lastFailed: number | null,
): number | null {
  return lastFailed !== null && Math.abs(position - lastFailed) <= 1 ? null : position
}
