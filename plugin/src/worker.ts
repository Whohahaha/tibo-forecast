import type { OrcaWorkerApi } from 'orca/worker'
import { realIo, type EngineIo } from './engine'
import { TIER_NAMES } from './format'
import { createService } from './service'

export function activateWith(orca: OrcaWorkerApi, io: EngineIo): void {
  const service = createService(
    io,
    (state) => orca.panels.post('forecast.changed', state),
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
      return '无法打开面板：需要 Orca 桌面窗口，也可以从右侧栏的仪表图标打开'
    }
  })
}

export default function activate(orca: OrcaWorkerApi): void {
  activateWith(orca, realIo)
}
