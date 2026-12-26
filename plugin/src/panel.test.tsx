import { assert, mockHost, mount, test } from 'orca/testing'
import { HOSTILE, snapshot, stateOf } from './fixtures'
import * as panel from './panel'
import { countdown, TIER_NAMES } from './format'
import type { ForecastState, Tier } from './protocol'

const open = (state: ForecastState) =>
  mount(panel, { host: mockHost({ requests: { 'forecast.get': state, 'forecast.refresh': stateOf(snapshot('B')) } }) })
const text = (view: Awaited<ReturnType<typeof open>>) => JSON.stringify(view.tree())

test('shows every tier with its name', async () => {
  for (const tier of ['S', 'A', 'B', 'C', 'QUIET'] as Tier[]) {
    const view = await open(stateOf(snapshot(tier)))
    assert.ok(view.find({ type: 'Badge', text: TIER_NAMES[tier] }), tier)
    assert.deepEqual(view.errors, [])
    assert.deepEqual(view.warnings, [])
    assert.deepEqual(view.refusals, [])
    await view.unmount()
  }
})

test('says 最晚 for a deadline, used share, and 暂无 without a forecast', async () => {
  const view = await open(stateOf(snapshot('S')))
  assert.ok(view.find({ type: 'Heading', text: /^最晚 06:/ }))
  assert.ok(view.find({ text: '已用 64%' }))
  assert.ok(view.find({ text: /为已用份额，不是剩余/ }))
  assert.match(text(view), /暂无/)
  await view.unmount()
})

test('a target that passes while open stops the countdown', async () => {
  const at = Date.now()
  const view = await open(stateOf(snapshot('S', at, { target_time: { utc: new Date(at + 1500).toISOString(), target_kind: 'deadline' } })))
  assert.ok(view.find({ type: 'Heading', text: /^最晚 00:00:0/ }))
  await new Promise((resolve) => setTimeout(resolve, 3200))
  await view.settled()
  assert.equal(view.find({ type: 'Heading', text: /最晚/ }), null)
  assert.ok(view.find({ text: /最晚期限已过/ }))
  await view.unmount()
})

test('warns about stale data, failed refreshes and a total outage', async () => {
  const stale = await open(stateOf(snapshot('A', Date.now() - 25 * 60_000), { error: '引擎没有返回有效数据' }))
  assert.ok(stale.find({ type: 'Callout', text: /数据已过期|25 分钟前/ }))
  assert.ok(stale.find({ type: 'Callout', label: '刷新失败' }) ?? stale.find({ text: /引擎没有返回/ }))
  await stale.unmount()
  const down = await open(stateOf(snapshot('QUIET', Date.now(), { sources: {} })))
  assert.match(text(down), /等级不可信/)
  await down.unmount()
})

test('names a degraded source and its reason', async () => {
  const base = snapshot()
  const view = await open(stateOf({ ...base, sources: { ...base.sources, quotareset: { status: 'degraded', reason: 'timed out' } } }))
  assert.ok(view.find({ type: 'Text', text: '异常' }))
  assert.ok(view.find({ type: 'Text', text: 'timed out' }))
  assert.equal(view.findAll({ type: 'Text', text: '正常' }).length, 7)
  await view.unmount()
})

test('hostile text stays text and gives no link', async () => {
  const row = { time: new Date().toISOString(), quoted_source_text: HOSTILE, link: 'javascript:alert(1)' }
  const view = await open(stateOf(snapshot('A', Date.now(), {
    latest_thsottiaux_tweet: { created_at: row.time, quoted_source_text: HOSTILE, link: row.link },
    recent_resets: [row], reset_talks: []
  })))
  assert.ok(view.find({ type: 'Text', text: /<img src=x onerror=alert\(1\)>/ }))
  assert.equal(view.findAll({ type: 'Link' }).length, 0)
  assert.equal(view.findAll({ type: 'Markdown' }).length, 0)
  await view.unmount()
})

test('the refresh button asks the worker, and an empty state offers a retry', async () => {
  const view = await open(stateOf(null))
  await view.press({ text: '重试' })
  assert.ok(view.find({ type: 'Badge', text: TIER_NAMES.B }))
  await view.press({ text: '立即刷新' })
  assert.equal(view.host.callsOf('plugin.request').filter((call) => JSON.stringify(call).includes('forecast.refresh')).length, 2)
  await view.unmount()
})

test('formats countdowns', () => {
  assert.equal(countdown(23_420_000), '06:30:20')
  assert.equal(countdown(90_000_000), '1 天 01:00:00')
  assert.equal(countdown(-5), '00:00:00')
})
