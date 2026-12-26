# Tibo Forecast（Orca 侧边栏插件）

在 Orca 右侧栏显示 Codex 额度重置预测。等级、目标时间和概率都由唤醒 Burnerd 的同一个引擎算出，插件只负责显示。

底边栏（状态栏）另有一个条目，显示等级和倒计时，每 30 秒更新，点击显示或隐藏右侧栏。

## 数据

- 平时读取自动预检写入的 `~/.local/state/tibo-forecast/latest.json`。
- 文件缺失或超过 20 分钟、以及手动刷新时，运行
  `/usr/bin/python3 -I -B ~/.agents/skills/tibo-forecast/scripts/tibo_forecast.py --json`。
  参数固定，不经过 shell，不改变触发状态。自动运行两次之间至少隔 5 分钟。
- 插件从不使用 `--precheck` 或 `--ack`，也不写状态目录。

## 权限

`trusted-worker`：面板本身不能读文件或启动进程，所以需要一个后台进程。没有申请任何 Orca capability。
后台进程只启动两样东西：上面的引擎，以及「打开面板」命令用的 `orca plugin open local.tibo-forecast`。

推文和标题一律按纯文本显示，只有 `https` 链接可以点开。

没有「唤醒 Burnerd」按钮：Orca 1.4.323 的插件 API 能列出和修改自动化，但不能运行它。

## 加载与开发

```sh
orca plugin dev load ./plugin     # 按提示用 --approve 批准
orca plugin test ./plugin
orca plugin check ./plugin        # 各等级、过期、全部异常、恶意文本等场景见 src/panel.check.ts
```

「打开面板」命令假定插件以开发文件夹方式加载，即键名为 `local.tibo-forecast`。

![深色](docs/dark.png) ![浅色](docs/light.png) ![窄栏](docs/narrow.png)
