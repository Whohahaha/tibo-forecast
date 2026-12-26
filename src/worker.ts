import type { OrcaWorkerApi } from 'orca/worker'
import { ENGINE, realIo, type EngineIo } from './engine'
import { TIER_NAMES } from './format'
import { createService } from './service'
import { statusItem } from './status-bar'
import type { ForecastState } from './protocol'

const STATUS_MS = 30_000
let timer: ReturnType<typeof setInterval> | undefined

export function activateWith(orca: OrcaWorkerApi, io: EngineIo): void {
  let shown = ''
  const showStatus = async (state: ForecastState): Promise<void> => {
    const item = statusItem(state.view, io.now())
    const next = JSON.stringify(item)
    if (next === shown) return
    try {
      await orca.host.call('statusBar.update', item)
      shown = next
    } catch (reason) {
      orca.log('status bar update failed: ' + String(reason).slice(0, 200))
    }
  }
  const service = createService(
    io,
    (state) => {
      orca.panels.post('forecast.changed', state)
      void showStatus(state)
    },
    (message) => orca.log(message)
  )
  orca.panels.handle('forecast.get', () => service.get())
  orca.panels.handle('forecast.refresh', () => service.refresh())
  orca.commands.register('refresh', async () => {
    const { view, error } = await service.refresh()
    return error ? `刷新失败：${error}` : view ? `已刷新：${TIER_NAMES[view.tier]}` : '暂无数据'
  })
  orca.commands.register('open', async () => {
    try {
      await io.openPanel()
      return '已打开 Codex 重置预测'
    } catch (reason) {
      orca.log('open failed: ' + String(reason).slice(0, 300))
      return '无法打开面板：需要 Orca 桌面窗口，也可以从右侧栏的日历图标打开'
    }
  })
  const tick = () => void service.get().then(showStatus)
  clearInterval(timer)
  timer = setInterval(tick, STATUS_MS)
  tick()
}

export function deactivate(): void {
  clearInterval(timer)
}

export default function activate(orca: OrcaWorkerApi): void {
  orca.log('engine: ' + ENGINE)
  activateWith(orca, realIo)
}
