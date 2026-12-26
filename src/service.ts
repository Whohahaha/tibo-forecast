import type { EngineIo } from './engine'
import { STALE_MS, toView } from './model'
import type { ForecastState, View } from './protocol'

/** After a failed or finished automatic run, wait this long before the next automatic one. */
const AUTO_RETRY_MS = 5 * 60_000

export type Service = { get(): Promise<ForecastState>; refresh(): Promise<ForecastState> }

export function createService(
  io: EngineIo,
  onChange: (state: ForecastState) => void,
  log: (message: string) => void
): Service {
  let direct: View | null = null
  let running: Promise<void> | null = null
  let error: string | null = null
  let lastRun = -Infinity

  async function state(): Promise<ForecastState> {
    const file = toView(await io.readLatest())
    // A file from the future (a clock change) would otherwise win for ever.
    const latest = file && file.generatedAt <= io.now() + 5 * 60_000 ? file : null
    const useDirect = direct !== null && (latest === null || direct.generatedAt > latest.generatedAt)
    const view = useDirect ? direct : latest
    return {
      view,
      origin: view ? (useDirect ? 'direct' : 'precheck') : null,
      refreshing: running !== null,
      error
    }
  }

  function start(): Promise<void> {
    if (running) return running
    lastRun = io.now()
    running = io
      .runJson()
      .then((value) => {
        const view = toView(value)
        if (!view) throw new Error('unexpected snapshot format')
        direct = view
        error = null
      })
      .catch((reason: unknown) => {
        // The panel gets a fixed sentence; the detail goes to `orca plugin logs`.
        log('engine --json failed: ' + String(reason instanceof Error ? reason.message : reason).slice(0, 300))
        error = '引擎没有返回有效数据'
      })
      .finally(() => {
        running = null
      })
    return running
  }

  return {
    async get() {
      const current = await state()
      const old = !current.view || io.now() - current.view.generatedAt > STALE_MS
      if (old && !running && io.now() - lastRun >= AUTO_RETRY_MS) {
        void start().then(async () => onChange(await state()))
        return { ...current, refreshing: true }
      }
      return { ...current, error: old ? current.error : null }
    },
    async refresh() {
      await start()
      const next = await state()
      onChange(next)
      return next
    }
  }
}
