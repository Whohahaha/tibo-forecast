import { percentText, span, TIER_NAMES, TIER_TONES } from './format'
import { STALE_MS } from './model'
import type { View } from './protocol'

const SHORT = { S: 'S 已排期', A: 'A 高概率', B: 'B 前置信号', C: 'C 刚落地', QUIET: '平静' }

/** The status bar item; built from numbers and fixed words, never from fetched text. */
export function statusItem(view: View | null, now: number) {
  if (!view) return { id: 'tier', text: '—', tone: 'neutral' as const, tooltip: 'Codex 重置预测：暂无数据' }
  const stale = now - view.generatedAt > STALE_MS
  const { target, tier } = view
  let text = SHORT[tier]
  if (tier === 'S' && target) {
    const left = target.at - now
    text = left > 0 ? `S ${target.deadline ? '最晚 ' : ''}${span(left)}` : 'S 待确认'
  }
  const used = view.quota.map((row) => `${row.window} 已用 ${percentText(row.used)}`)
  return {
    id: 'tier',
    text: stale ? `${text}（过期）` : text,
    tone: stale || view.allDown ? ('neutral' as const) : TIER_TONES[tier],
    tooltip: [`Codex 重置预测：${TIER_NAMES[tier]}`, ...used, ...(view.allDown ? ['来源全部异常'] : [])].join(' · ')
  }
}
