/**
 * Load a page twice: once from the server alone, which answers at once, and
 * once with the indexers, which can take seconds the first time.
 *
 * `onData` is told which one it has. The early answer is dropped if the full
 * one got there first. Returns a function that cancels both.
 */
export function loadServerFirst<T>(
  load: (indexers: boolean) => Promise<{ data?: T }>,
  onData: (data: T, partial: boolean) => void,
  onFail: () => void,
): () => void {
  let done = false

  load(false)
    .then(({ data }) => {
      if (data && !done) onData(data, true)
    })
    .catch(() => {})

  load(true)
    .catch(() => ({ data: undefined }))
    .then(({ data }) => {
      if (done) return
      done = true
      if (data) onData(data, false)
      else onFail()
    })

  return () => {
    done = true
  }
}
