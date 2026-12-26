// Turns the engine's schema-1 snapshot into what the panel draws. It never decides a tier.
import type { Chance, FiredEvent, Source, Tier, TimelineItem, View } from './protocol'

export const STALE_MS = 20 * 60_000

type Dict = Record<string, unknown>
const dict = (value: unknown): Dict =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Dict) : {}
const list = (value: unknown): unknown[] => (Array.isArray(value) ? value : [])

/** Web text: control, bidi and zero-width characters out, whitespace folded, length capped. */
export function plain(value: unknown, limit = 280): string {
  if (typeof value !== 'string') return ''
  return value.replace(/\s+/g, ' ').replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Co}]/gu, '').trim().slice(0, limit)
}

export function httpsLink(value: unknown): string | null {
  if (typeof value !== 'string' || value.length > 1000) return null
  try {
    const url = new URL(value)
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : null
  } catch {
    return null
  }
}

function time(value: unknown): number | null {
  const at = typeof value === 'string' ? Date.parse(value) : NaN
  return Number.isFinite(at) ? at : null
}

function percent(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100 ? value : null
}

function chance(value: unknown): Chance {
  const row = dict(value)
  return { p24: percent(row.p24), p48: percent(row.p48) }
}

/** The eight public sites; the engine reads some of them through two feeds. */
const SITES: { id: string; name: string; feeds: string[]; probability?: string }[] = [
  { id: 'codex-reset', name: 'codex-reset.com', feeds: ['codex-reset'], probability: 'codex-reset' },
  { id: 'tiboreset', name: 'tiboreset.com', feeds: ['tiboreset', 'tibo-feed'], probability: 'tiboreset' },
  { id: 'whenreset', name: 'whenreset.online', feeds: ['whenreset', 'whenreset-feed'], probability: 'whenreset' },
  { id: 'codex-resets', name: 'codex-resets.com', feeds: ['codex-resets', 'codex-resets-history'] },
  { id: 'quotareset', name: 'quotareset.net', feeds: ['quotareset'] },
  { id: 'tweets', name: '@thsottiaux 推文', feeds: ['tweets'] },
  { id: 'openai-status', name: 'OpenAI Status', feeds: ['openai-status'] },
  { id: 'openai-news', name: 'OpenAI News', feeds: ['openai-news'] }
]

function toSource(site: (typeof SITES)[number], statuses: Dict): Source {
  const bad = site.feeds.filter((feed) => dict(statuses[feed]).status !== 'ok')
  const raw = site.probability ? dict(dict(statuses[site.probability]).probabilities) : {}
  return {
    id: site.id,
    name: site.name,
    ...chance(site.id === 'whenreset' ? raw.codex : raw),
    state: bad.length === 0 ? 'ok' : bad.length === site.feeds.length ? 'down' : 'partial',
    problem: bad.length
      ? bad.map((feed) => (site.feeds.length > 1 ? `${feed}: ` : '') + (plain(dict(statuses[feed]).reason, 100) || '无数据')).join('；')
      : null
  }
}

function toTimeline(snapshot: Dict): TimelineItem[] {
  const rows = new Map<string, TimelineItem>()
  for (const [field, kind] of [['recent_resets', 'reset'], ['reset_talks', 'talk']] as const) {
    for (const value of list(snapshot[field])) {
      const row = dict(value)
      const at = time(row.time)
      const text = plain(row.quoted_source_text)
      if (at === null || !text) continue
      const link = httpsLink(row.link)
      // The engine lists one tweet as both a reset and reset talk; keep the reset.
      const key = link ?? `${at}:${text}`
      if (!rows.has(key)) rows.set(key, { key, at, kind, text, link })
    }
  }
  return [...rows.values()].sort((a, b) => b.at - a.at)
}

const TIERS = ['S', 'A', 'B', 'C', 'QUIET']

/** Null when the value is not a snapshot this panel understands. */
export function toView(value: unknown): View | null {
  const snapshot = dict(value)
  const generatedAt = time(snapshot.generated_at)
  if (snapshot.schema_version !== 1 || generatedAt === null || !TIERS.includes(String(snapshot.tier))) return null
  const target = dict(snapshot.target_time)
  const targetAt = time(target.utc)
  const probabilities = dict(snapshot.probabilities)
  const statuses = dict(snapshot.sources)
  const sources = SITES.map((site) => toSource(site, statuses))
  const tweet = dict(snapshot.latest_thsottiaux_tweet)
  const tweetText = plain(tweet.quoted_source_text)
  const quota = dict(snapshot.local_quota)
  const forecasts = dict(snapshot.whenreset_forecasts)
  const decision = dict(snapshot.last_precheck_decision)
  return {
    generatedAt,
    tier: snapshot.tier as Tier,
    reasons: list(snapshot.reasons).map((reason) => plain(reason, 80)).filter(Boolean),
    target:
      targetAt === null
        ? null
        : { at: targetAt, deadline: target.target_kind === 'deadline', label: plain(target.label, 120) },
    mean: { p24: percent(probabilities.mean24), p48: percent(probabilities.mean48) },
    allDown: sources.every((source) => source.state === 'down'),
    tweet: tweetText ? { at: time(tweet.created_at), text: tweetText, link: httpsLink(tweet.link) } : null,
    sources,
    quota: (['5h', '7d'] as const).flatMap((window) => {
      const row = dict(quota[window])
      const used = percent(row.used_percent)
      const age = typeof row.age_seconds === 'number' ? row.age_seconds : 0
      return used === null
        ? []
        : [{ window, used, resetsAt: time(row.resets_at_utc), observedAt: generatedAt - age * 1000 }]
    }),
    others: [['gemini', 'Gemini'], ['antigravity', 'Antigravity'], ['claude', 'Claude']].map(([id, name]) => ({
      id,
      name,
      ...chance(forecasts[id])
    })),
    timeline: toTimeline(snapshot),
    precheck: decision.decision
      ? { decision: plain(decision.decision, 12), tier: plain(decision.tier, 8), at: time(decision.at) }
      : null,
    history: list(snapshot.past_fired_events)
      .map((value, index): FiredEvent => {
        const row = dict(value)
        return {
          key: `${index}:${plain(row.event_id, 120)}`,
          tier: plain(row.tier, 8),
          reason: plain(row.reason, 80),
          firedAt: time(row.fired_at),
          attempts: typeof row.attempts === 'number' ? row.attempts : 1,
          acked: row.acked === true
        }
      })
      .reverse()
  }
}
