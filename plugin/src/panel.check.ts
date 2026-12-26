import { defineCheck } from 'orca/testing'
import { HOSTILE, snapshot, stateOf } from './fixtures'
import type { ForecastState, Tier } from './protocol'

const show = (state: ForecastState) => ({ requests: { 'forecast.get': state } })
const tier = (name: Tier) => show(stateOf(snapshot(name)))
const down = Object.fromEntries(Object.keys(snapshot().sources).map((key) => [key, { status: 'degraded', reason: 'timed out' }]))

export default defineCheck({
  scheduled: tier('S'),
  likely: tier('A'),
  signal: tier('B'),
  landed: tier('C'),
  quiet: tier('QUIET'),
  stale: show(stateOf(snapshot('A', Date.now() - 50 * 60_000), { error: '引擎没有返回有效数据' })),
  down: show(stateOf(snapshot('QUIET', Date.now(), { sources: down, local_quota: {}, latest_thsottiaux_tweet: null }))),
  hostile: show(stateOf(snapshot('A', Date.now(), { latest_thsottiaux_tweet: { quoted_source_text: HOSTILE, link: 'javascript:alert(1)' } }))),
  empty: show(stateOf(null))
})
