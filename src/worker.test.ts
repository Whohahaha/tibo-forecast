import { assert, mountWorker, test } from 'orca/testing'
import { existsSync } from 'node:fs'
import { BUNDLED, ENGINE_ARGS, type EngineIo } from './engine'
import { snapshot } from './fixtures'
import type { ForecastState } from './protocol'
import { statusItem } from './status-bar'
import { toView } from './model'
import { activateWith, deactivate } from './worker'

const T0 = Date.parse('2026-12-26T17:00:00Z')
const MIN = 60_000

async function start(io: Partial<EngineIo>) {
  const seen = { runs: 0, opened: 0, now: T0 }
  const full: EngineIo = {
    readLatest: async () => null,
    // Slow enough that a request still finds the start-up run under way.
    runJson: async () => {
      await pause(30)
      return snapshot('A', seen.now)
    },
    openPanel: async () => void seen.opened++,
    now: () => seen.now,
    ...io
  }
  const run = full.runJson
  full.runJson = () => (seen.runs++, run())
  const worker = await mountWorker({ default: (orca) => activateWith(orca, full), deactivate })
  return { worker, seen }
}
const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))
const flush = () => pause(80)

test('a fresh latest.json is used as is', async () => {
  const { worker, seen } = await start({ readLatest: async () => snapshot('S', T0 - 5 * MIN) })
  const state = await worker.request('forecast.get')
  assert.equal(state.view?.tier, 'S')
  assert.equal(state.origin, 'precheck')
  assert.equal(seen.runs, 0)
})

test('a missing file runs the engine once in the background and tells the panel', async () => {
  const { worker, seen } = await start({})
  const first = await worker.request('forecast.get')
  assert.equal(first.view, null)
  assert.equal(first.refreshing, true)
  await flush()
  assert.equal(seen.runs, 1)
  assert.equal(worker.posts[0].event, 'forecast.changed')
  assert.equal((worker.posts[0].payload as ForecastState).origin, 'direct')
  await worker.request('forecast.get')
  assert.equal(seen.runs, 1)
})

test('a file older than 20 minutes shows and is refreshed; the newer snapshot wins', async () => {
  const { worker, seen } = await start({ readLatest: async () => snapshot('B', T0 - 21 * MIN) })
  const old = await worker.request('forecast.get')
  assert.equal(old.view?.tier, 'B')
  assert.equal(old.refreshing, true)
  await flush()
  assert.equal((await worker.request('forecast.get')).view?.tier, 'A')
  assert.equal(seen.runs, 1)
})

test('a failing engine keeps old data, hides details and is not hammered', async () => {
  const { worker, seen } = await start({
    readLatest: async () => snapshot('B', T0 - 40 * MIN),
    runJson: async () => { throw new Error('secret /Users/path') }
  })
  await worker.request('forecast.get')
  await flush()
  const state = await worker.request('forecast.get')
  assert.equal(state.view?.tier, 'B')
  assert.match(state.error ?? '', /引擎没有返回/)
  assert.equal(JSON.stringify(state).includes('secret'), false)
  assert.equal(seen.runs, 1)
  seen.now += 6 * MIN
  await worker.request('forecast.get')
  assert.equal(seen.runs, 2)
})

test('parallel manual refreshes share one run', async () => {
  const { worker, seen } = await start({})
  await Promise.all([worker.request('forecast.refresh'), worker.request('forecast.refresh')])
  assert.equal(seen.runs, 1)
})

test('commands refresh and open; the engine arguments are fixed and read-only', async () => {
  const { worker, seen } = await start({})
  assert.equal(await worker.command('refresh'), '已刷新：A 高概率/预告')
  await worker.command('open')
  assert.equal(seen.opened, 1)
  assert.deepEqual([ENGINE_ARGS.length, ENGINE_ARGS[3]], [4, '--json'])
  assert.deepEqual(worker.refusals, [])
})

test('opening without a desktop window explains itself', async () => {
  const { worker } = await start({ openPanel: async () => { throw new Error('serve mode') } })
  assert.match(String(await worker.command('open')), /无法打开面板/)
})

test('the status bar shows the tier and countdown', async () => {
  const { worker } = await start({ readLatest: async () => snapshot('S', T0) })
  await flush()
  const [item] = worker.host.callsOf('statusBar.update') as { text: string; tone: string }[]
  assert.equal(item.text, 'S 最晚 6 小时')
  assert.equal(item.tone, 'danger')
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})

test('the status bar marks passed targets, stale and missing data', () => {
  const view = toView(snapshot('S', T0))
  assert.equal(statusItem(view, T0 + 7 * 60 * MIN).text, 'S 待确认（过期）')
  assert.equal(statusItem(toView(snapshot('A', T0)), T0).text, 'A 高概率')
  assert.equal(statusItem(toView(snapshot('QUIET', T0)), T0).tone, 'neutral')
  assert.equal(statusItem(null, T0).text, '—')
})

test('the plugin ships its engine', () => assert.equal(existsSync(BUNDLED), true))
