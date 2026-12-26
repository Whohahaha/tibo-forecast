import {
  atom, Badge, Box, Button, Callout, Collapsible, EmptyState, Heading, IconButton, KeyValue, Link,
  plugin, Progress, read, Row, Separator, set, Skeleton, Stack, Text, type PanelContext, type Tone
} from 'orca'
import { ago, countdown, percentText, reasonName, span, stamp, TIER_NAMES } from './format'
import { STALE_MS } from './model'
import type { FiredEvent, ForecastState, Quota, Tier, TimelineItem, View } from './protocol'

const EMPTY: ForecastState = { view: null, origin: null, refreshing: true, error: null }
const state = atom<ForecastState>(EMPTY)
const now = atom(Date.now())
const TIER_TONES: Record<Tier, Tone> = { S: 'danger', A: 'warning', B: 'accent', C: 'success', QUIET: 'neutral' }
const TIMELINE_SHOWN = 4

async function load(name: 'forecast.get' | 'forecast.refresh'): Promise<void> {
  try {
    set(state, await plugin.request(name, undefined, { timeoutMs: 70_000 }))
  } catch {
    set(state, { ...read(state), refreshing: false, error: '无法连接插件后台' })
  }
  set(now, Date.now())
}

function refresh(): Promise<void> {
  set(state, { ...read(state), refreshing: true })
  return load('forecast.refresh')
}

/** Every second while a countdown runs, else twice a minute; reloads the snapshot each minute. */
export function setup(ctx: PanelContext): () => void {
  let loadedAt = Date.now()
  const timer = setInterval(() => {
    if (!read(ctx.visible)) return
    const at = Date.now()
    const target = read(state).view?.target
    if ((target && target.at > read(now)) || at - read(now) >= 30_000) set(now, at)
    if (at - loadedAt >= 60_000) {
      loadedAt = at
      void load('forecast.get')
    }
  }, 1000)
  ctx.subscriptions.push(
    plugin.on('forecast.changed', (next) => {
      set(state, next)
      set(now, Date.now())
    })
  )
  void load('forecast.get')
  return () => clearInterval(timer)
}

/** Names the host, so a link never hides where it goes. */
function SourceLink({ href }: { href: string }) {
  return <Link href={href}>{new URL(href).hostname}</Link>
}

function Target({ view, at }: { view: View; at: number }) {
  const target = view.target
  if (!target) return <Text muted>暂无明确时间</Text>
  if (view.tier === 'C') return <Text weight="semibold">{`落地于 ${stamp(target.at)}（${ago(target.at, at)}）`}</Text>
  const left = target.at - at
  return (
    <Stack gap="xs">
      {left > 0 ? (
        <Heading level={1}>{`${target.deadline ? '最晚' : '倒计时'} ${countdown(left)}`}</Heading>
      ) : (
        <Text tone="warning" weight="semibold">
          {`${target.deadline ? '最晚期限已过' : '目标时间已过'}，等待下次检查确认`}
        </Text>
      )}
      <Text muted size="xs">{`${stamp(target.at)} 本地时间${target.label ? ` · ${target.label}` : ''}`}</Text>
    </Stack>
  )
}

function Status({ view, at, current }: { view: View; at: number; current: ForecastState }) {
  return (
    <Box border background="card" radius="md" padding="md" gap="sm">
      <Row justify="between" align="center">
        <Badge tone={TIER_TONES[view.tier]}>{TIER_NAMES[view.tier]}</Badge>
        <Row gap="xs" align="center">
          <Text muted size="xs">{ago(view.generatedAt, at)}</Text>
          <IconButton icon="refresh" label="刷新" size="xs" variant="ghost" disabled={current.refreshing} onPress={refresh} />
        </Row>
      </Row>
      <Target view={view} at={at} />
      <Text size="xs" muted>
        {[...view.reasons.map(reasonName), `平均概率 24h ${percentText(view.mean.p24)} / 48h ${percentText(view.mean.p48)}`].join(' · ')}
      </Text>
      {view.tweet ? (
        <Box background="muted" radius="sm" padding="sm" gap="xs">
          <Text size="sm">{view.tweet.text}</Text>
          <Text size="xs" muted>
            @thsottiaux{view.tweet.at === null ? '' : ` · ${ago(view.tweet.at, at)}`}
            {view.tweet.link ? ' · ' : ''}
            {view.tweet.link ? <SourceLink href={view.tweet.link} /> : null}
          </Text>
        </Box>
      ) : (
        <Text size="xs" muted>暂无 @thsottiaux 推文</Text>
      )}
    </Box>
  )
}

const STATE_NAMES = { ok: '正常', partial: '部分', down: '异常' }

/** Fixed columns rather than a Table, which cuts names and scrolls sideways in a narrow sidebar. */
function SourceCells({ cells, muted, tone }: { cells: [string, string, string, string]; muted?: boolean; tone?: Tone }) {
  const [name, p24, p48, status] = cells
  return (
    <Box direction="row" gap="xs" align="center">
      <Box grow minWidth={0}><Text size="xs" muted={muted} truncate>{name}</Text></Box>
      <Box width={30} shrink={false} align="end"><Text size="xs" muted={muted}>{p24}</Text></Box>
      <Box width={30} shrink={false} align="end"><Text size="xs" muted={muted}>{p48}</Text></Box>
      <Box width={30} shrink={false} align="end"><Text size="xs" muted={!tone} tone={tone}>{status}</Text></Box>
    </Box>
  )
}

function Sources({ view }: { view: View }) {
  return (
    <Stack gap="xs">
      <Heading level={2}>公开来源</Heading>
      <Box border radius="md" padding="sm" gap="xs">
        <SourceCells muted cells={['重置概率', '24h', '48h', '状态']} />
        <Separator />
        {view.sources.map((source) => (
          <Stack key={source.id} gap="none">
            <SourceCells
              cells={[source.name, percentText(source.p24), percentText(source.p48), STATE_NAMES[source.state]]}
              tone={source.state === 'ok' ? undefined : 'warning'}
            />
            {source.problem && !view.allDown ? <Text size="xs" tone="warning">{source.problem}</Text> : null}
          </Stack>
        ))}
      </Box>
    </Stack>
  )
}

function QuotaRow({ quota, at }: { quota: Quota; at: number }) {
  const name = quota.window === '5h' ? '5 小时窗口' : '7 天窗口'
  const reset =
    quota.resetsAt === null ? '重置时间未知'
    : quota.resetsAt <= at ? `已于 ${stamp(quota.resetsAt)} 重置，读数过期`
    : `${stamp(quota.resetsAt)} 重置（${span(quota.resetsAt - at)}后）`
  return (
    <Stack gap="xs">
      <Row justify="between">
        <Text size="sm">{name}</Text>
        <Text size="sm" weight="semibold">{`已用 ${percentText(quota.used)}`}</Text>
      </Row>
      <Progress label={`${name}已用`} labelHidden value={quota.used} />
      <Text size="xs" muted>{reset}</Text>
    </Stack>
  )
}

function LocalQuota({ view, at }: { view: View; at: number }) {
  return (
    <Stack gap="sm">
      <Heading level={2}>本机 Codex 用量</Heading>
      {view.quota.map((quota) => <QuotaRow key={quota.window} quota={quota} at={at} />)}
      <Text size="xs" muted>
        {view.quota.length ? `百分比为已用份额，不是剩余 · ${ago(view.quota[0].observedAt, at)}读数` : '暂无本机用量记录'}
      </Text>
    </Stack>
  )
}

function Others({ view }: { view: View }) {
  return (
    <Stack gap="xs">
      <Heading level={2}>其他平台</Heading>
      <KeyValue
        label="其他平台重置概率"
        items={view.others.map((item) => ({
          label: item.name,
          value:
            item.p24 === null && item.p48 === null
              ? '暂无'
              : `24h ${percentText(item.p24)} · 48h ${percentText(item.p48)}`
        }))}
      />
    </Stack>
  )
}

function TimelineRow({ item, at }: { item: TimelineItem; at: number }) {
  return (
    <Stack gap="xs">
      <Row gap="xs" align="center" wrap>
        <Badge tone={item.kind === 'reset' ? 'success' : 'neutral'}>{item.kind === 'reset' ? '重置' : '讨论'}</Badge>
        <Text size="xs" muted>
          {stamp(item.at)} · {ago(item.at, at)}{item.link ? ' · ' : ''}
          {item.link ? <SourceLink href={item.link} /> : null}
        </Text>
      </Row>
      <Text size="sm">{item.text}</Text>
    </Stack>
  )
}

function Timeline({ view, at }: { view: View; at: number }) {
  const rows = view.timeline.map((item) => <TimelineRow key={item.key} item={item} at={at} />)
  return (
    <Stack gap="sm">
      <Heading level={2}>重置与讨论</Heading>
      {rows.length ? rows.slice(0, TIMELINE_SHOWN) : <Text size="xs" muted>暂无记录</Text>}
      {rows.length > TIMELINE_SHOWN ? (
        <Collapsible title={`更早 ${rows.length - TIMELINE_SHOWN} 条`}>
          <Stack gap="sm">{rows.slice(TIMELINE_SHOWN)}</Stack>
        </Collapsible>
      ) : null}
    </Stack>
  )
}

const DECISIONS: Record<string, string> = { FIRED: '已触发', QUIET: '未触发', ERROR: '出错，全部来源不可用' }

function HistoryRow({ event, at }: { event: FiredEvent; at: number }) {
  return (
    <Row justify="between" align="center" gap="sm">
      <Text size="xs">
        {event.tier} · {reasonName(event.reason)}
        {event.firedAt === null ? '' : ` · ${ago(event.firedAt, at)}`}
        {event.attempts > 1 ? ` · 第 ${event.attempts} 次` : ''}
      </Text>
      <Badge tone={event.acked ? 'success' : 'warning'}>{event.acked ? '已处理' : '未处理'}</Badge>
    </Row>
  )
}

function Trigger({ view, at, current }: { view: View; at: number; current: ForecastState }) {
  const check = view.precheck
  return (
    <Stack gap="sm">
      <Heading level={2}>Burnerd 触发</Heading>
      <Text size="sm">
        {check
          ? `上次预检：${DECISIONS[check.decision] ?? check.decision}${check.decision === 'FIRED' ? `（${check.tier}）` : ''}${check.at === null ? '' : ` · ${ago(check.at, at)}`}`
          : '还没有预检记录'}
      </Text>
      {view.history.length ? (
        view.history.slice(0, 8).map((event) => <HistoryRow key={event.key} event={event} at={at} />)
      ) : (
        <Text size="xs" muted>还没有触发过</Text>
      )}
      <Button size="sm" variant="outline" icon="refresh" disabled={current.refreshing} onPress={refresh}>
        {current.refreshing ? '正在刷新…' : '立即刷新'}
      </Button>
      <Text size="xs" muted>
        {`${current.origin === 'direct' ? '当前数据由面板直接运行引擎取得' : '当前数据来自自动预检'}；刷新不会改变触发状态`}
      </Text>
    </Stack>
  )
}

export default function Panel() {
  const current = read(state)
  const at = read(now)
  const { view, error } = current
  if (!view) {
    return current.refreshing ? (
      <Skeleton shape="block" lines={4} label="正在读取预测" />
    ) : (
      <EmptyState title="暂无预测数据" description={error ?? '引擎还没有产生快照'} icon="gauge">
        <Button onPress={refresh}>重试</Button>
      </EmptyState>
    )
  }
  const stale = at - view.generatedAt > STALE_MS
  return (
    <Stack gap="lg">
      <Stack gap="sm">
        <Status view={view} at={at} current={current} />
        {stale ? (
          <Callout tone="warning" title="数据已过期">
            {`最后更新于 ${span(at - view.generatedAt)}前，等级和概率可能已变`}
          </Callout>
        ) : null}
        {view.allDown ? <Callout tone="danger" title="公开来源全部异常">等级不可信，请稍后刷新</Callout> : null}
        {error ? <Callout tone="danger" title="刷新失败">{error}</Callout> : null}
      </Stack>
      <Sources view={view} />
      <LocalQuota view={view} at={at} />
      <Others view={view} />
      <Timeline view={view} at={at} />
      <Trigger view={view} at={at} current={current} />
    </Stack>
  )
}
