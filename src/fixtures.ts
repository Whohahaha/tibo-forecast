// Engine-shaped snapshots for the tests and check scenarios; all values are made up.
import { toView } from './model'
import type { ForecastState, Tier } from './protocol'

const MIN = 60_000
const HOUR = 60 * MIN
const iso = (at: number): string => new Date(at).toISOString()

export function snapshot(tier: Tier = 'QUIET', at = Date.now(), patch: Record<string, unknown> = {}) {
  const ok = { status: 'ok' }
  const tweet = (id: number) => `https://x.com/thsottiaux/status/${id}`
  const targets = { S: { utc: iso(at + 6.5 * HOUR), target_kind: 'deadline', label: 'by 4 PM PT' }, C: { utc: iso(at - 3 * MIN), target_kind: null, label: null } }
  const reasons = { S: ['scheduled reset'], A: ['fresh reset talk', 'high forecast probability'], B: ['leading signal'], C: ['reset landing confirmed'], QUIET: [] }
  return {
    schema_version: 1,
    generated_at: iso(at),
    tier,
    reasons: reasons[tier],
    target_time: tier === 'S' || tier === 'C' ? targets[tier] : null,
    probabilities: { mean24: 7.5, mean48: 17.7 },
    whenreset_forecasts: { gemini: { p24: 10.7, p48: 20.1 }, antigravity: { p24: null, p48: null }, claude: null },
    local_quota: {
      '5h': { used_percent: 64, resets_at_utc: iso(at + 2 * HOUR), age_seconds: 480 },
      '7d': { used_percent: 23, resets_at_utc: iso(at + 6 * 24 * HOUR), age_seconds: 480 }
    },
    sources: {
      'codex-reset': { ...ok, probabilities: { p24: 10, p48: 19 } },
      tiboreset: { ...ok, probabilities: { p24: 10, p48: 19 } },
      'tibo-feed': ok,
      'codex-resets': ok,
      'codex-resets-history': ok,
      quotareset: ok,
      whenreset: { ...ok, probabilities: { codex: { p24: 5, p48: 16.5 }, gemini: { p24: 10.7, p48: 20.1 } } },
      'whenreset-feed': ok,
      tweets: ok,
      'openai-status': ok,
      'openai-news': ok
    } as Record<string, unknown>,
    latest_thsottiaux_tweet: { created_at: iso(at - 11 * HOUR), quoted_source_text: 'Second reset landing tomorrow by 4pm PST.', link: tweet(2) },
    recent_resets: [
      { time: iso(at - 19 * HOUR), quoted_source_text: 'Reset landed.', link: tweet(1) },
      { time: iso(at - 7 * 24 * HOUR), quoted_source_text: 'Back to 100%.', link: tweet(3) }
    ],
    reset_talks: [
      { time: iso(at - 11 * HOUR), quoted_source_text: 'Second reset landing tomorrow by 4pm PST.', link: tweet(2) },
      { time: iso(at - 7 * 24 * HOUR), quoted_source_text: 'Back to 100%.', link: tweet(3) }
    ],
    last_precheck_decision: { decision: 'QUIET', tier: 'QUIET', event_id: '', at: iso(at - MIN) },
    past_fired_events: [
      { event_id: 's:1', tier: 'S', fired_at: iso(at - 30 * HOUR), attempts: 1, acked: true, reason: 'scheduled reset' },
      { event_id: 'a:2', tier: 'A', fired_at: iso(at - 10 * HOUR), attempts: 2, acked: false, reason: 'fresh reset talk' }
    ],
    ...patch
  }
}

export function stateOf(value: unknown, patch: Partial<ForecastState> = {}): ForecastState {
  return { view: toView(value), origin: 'precheck', refreshing: false, error: null, ...patch }
}

export const HOSTILE = '<img src=x onerror=alert(1)> [点我](javascript:alert(1)) \u202Egnp.exe\u0007'
