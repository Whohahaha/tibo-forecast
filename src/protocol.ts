// The panel <-> worker contract and the view the worker builds from an engine snapshot.
export type Tier = 'S' | 'A' | 'B' | 'C' | 'QUIET'
export type Chance = { p24: number | null; p48: number | null }
export type Source = Chance & { id: string; name: string; state: 'ok' | 'partial' | 'down'; problem: string | null }
export type Quota = { window: '5h' | '7d'; used: number; resetsAt: number | null; observedAt: number }
export type TimelineItem = { key: string; at: number; kind: 'reset' | 'talk'; text: string; link: string | null }
export type FiredEvent = {
  key: string
  tier: string
  reason: string
  firedAt: number | null
  attempts: number
  acked: boolean
}

/** All times are epoch milliseconds. Every `text` and `label` is untrusted: draw it as plain text. */
export type View = {
  generatedAt: number
  tier: Tier
  reasons: string[]
  target: { at: number; deadline: boolean; label: string } | null
  mean: Chance
  /** No web source answered, so the tier says nothing. */
  allDown: boolean
  tweet: { at: number | null; text: string; link: string | null } | null
  sources: Source[]
  quota: Quota[]
  others: (Chance & { id: string; name: string })[]
  timeline: TimelineItem[]
  precheck: { decision: string; tier: string; at: number | null } | null
  history: FiredEvent[]
}
export type ForecastState = {
  view: View | null
  /** `precheck`: read from latest.json; `direct`: this plugin ran the engine with --json. */
  origin: 'precheck' | 'direct' | null
  refreshing: boolean
  error: string | null
}

declare module 'orca' {
  interface PluginRequests {
    /** The newest snapshot; starts a background refresh when it is missing or old. */
    'forecast.get': { output: ForecastState }
    /** Runs the engine now and answers when it is done. */
    'forecast.refresh': { output: ForecastState }
  }
  interface PluginPanelEvents {
    'forecast.changed': ForecastState
  }
}
