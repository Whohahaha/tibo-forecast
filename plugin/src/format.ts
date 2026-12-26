import type { Tier } from './protocol'

export const TIER_NAMES: Record<Tier, string> = {
  S: 'S 已排期/官宣',
  A: 'A 高概率/预告',
  B: 'B 前置信号',
  C: 'C 刚落地',
  QUIET: '平静'
}
export const TIER_TONES = { S: 'danger', A: 'warning', B: 'accent', C: 'success', QUIET: 'neutral' } as const
const REASONS: Record<string, string> = {
  'scheduled reset': '重置已排期',
  'reset under 3 hours': '3 小时内重置',
  'reset landing confirmed': '重置已确认落地',
  'high forecast probability': '预测概率较高',
  'fresh reset talk': '24 小时内有新的重置讨论',
  'active tease': '有预告',
  'undated commitment': '已宣布，时间未定',
  'leading signal': '故障或新模型信号，仅供参考'
}
export const reasonName = (reason: string): string => REASONS[reason] ?? reason

const two = (value: number): string => String(value).padStart(2, '0')

export function countdown(ms: number): string {
  const seconds = Math.max(0, Math.ceil(ms / 1000))
  const days = Math.floor(seconds / 86400)
  const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60].map(two).join(':')
  return days ? `${days} 天 ${clock}` : clock
}

export function span(ms: number): string {
  const minutes = Math.floor(Math.abs(ms) / 60_000)
  if (minutes < 1) return '不到 1 分钟'
  if (minutes < 60) return `${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return minutes % 60 && hours < 6 ? `${hours} 小时 ${minutes % 60} 分` : `${hours} 小时`
  return `${Math.floor(hours / 24)} 天`
}
export const ago = (at: number, now: number): string => (now - at < 60_000 ? '刚刚' : `${span(now - at)}前`)

export function stamp(at: number): string {
  const date = new Date(at)
  return `${date.getMonth() + 1}/${date.getDate()} ${two(date.getHours())}:${two(date.getMinutes())}`
}
export const percentText = (value: number | null): string => (value === null ? '—' : `${Math.round(value)}%`)
