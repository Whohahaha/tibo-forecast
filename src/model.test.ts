import { assert, test } from 'orca/testing'
import { HOSTILE, snapshot } from './fixtures'
import { httpsLink, plain, toView } from './model'
import type { Tier } from './protocol'

test('reads every tier from the engine unchanged', () => {
  for (const tier of ['S', 'A', 'B', 'C', 'QUIET'] as Tier[]) assert.equal(toView(snapshot(tier))?.tier, tier)
})

test('refuses what is not a schema 1 snapshot', () => {
  for (const value of [null, 'x', [], {}, snapshot('S', Date.now(), { schema_version: 2 }),
    snapshot('S', Date.now(), { tier: 'Z' }), snapshot('S', Date.now(), { generated_at: 'soon' })]) {
    assert.equal(toView(value), null)
  }
})

test('survives missing and malformed fields', () => {
  const view = toView({ schema_version: 1, tier: 'QUIET', generated_at: '2026-12-26T17:00:00Z',
    sources: 3, recent_resets: [null, 4, {}], past_fired_events: [null], local_quota: { '5h': { used_percent: 'x' } } })
  assert.ok(view)
  assert.equal(view.sources.length, 8)
  assert.equal(view.allDown, true)
  assert.equal(view.target, null)
  assert.deepEqual(view.quota, [])
  assert.deepEqual(view.timeline, [])
})

test('groups feeds into eight sites and keeps degraded states apart', () => {
  const base = snapshot()
  const view = toView({ ...base, sources: { ...base.sources,
    'whenreset-feed': { status: 'degraded', reason: 'HTTP Error 500' }, quotareset: { status: 'degraded', reason: 'timed out' } } })
  const byId = new Map(view?.sources.map((source) => [source.id, source]))
  assert.equal(byId.size, 8)
  assert.equal(byId.get('whenreset')?.state, 'partial')
  assert.equal(byId.get('whenreset')?.p48, 16.5)
  assert.equal(byId.get('whenreset')?.problem, 'whenreset-feed: HTTP Error 500')
  assert.equal(byId.get('quotareset')?.state, 'down')
  assert.equal(byId.get('tiboreset')?.state, 'ok')
  assert.equal(view?.allDown, false)
})

test('lists a tweet once, newest first, and quota age from the reading', () => {
  const at = Date.parse('2026-12-26T17:00:00Z')
  const view = toView(snapshot('S', at))
  assert.deepEqual(view?.timeline.map((item) => item.kind), ['talk', 'reset', 'reset'])
  assert.equal(view?.quota[0].observedAt, at - 480_000)
})

test('cleans hostile text and keeps only https links', () => {
  assert.equal(plain(HOSTILE).includes('\u202E'), false)
  assert.equal(plain(HOSTILE).includes('\u0007'), false)
  for (const bad of ['javascript:alert(1)', 'http://x.com/a', 'file:///etc/passwd', 'data:text/html,x',
    'https://x.com@evil.example/', '//x.com', '', null]) assert.equal(httpsLink(bad), null)
  assert.equal(httpsLink('https://x.com/a'), 'https://x.com/a')
})
