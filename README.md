# Tibo Forecast

在 [Orca](https://www.onorca.dev) 的右侧栏和状态栏显示 Codex 额度重置预测。

*An Orca plugin that forecasts Codex quota resets from public sources. The interface is in Chinese.*

<p>
  <img src="docs/dark.png" alt="深色主题的面板" width="260">
  <img src="docs/light.png" alt="浅色主题的面板" width="260">
  <img src="docs/narrow.png" alt="窄侧栏中的面板" width="190">
</p>

> 非官方项目，与 OpenAI、Orca 和 @thsottiaux 无关。预测来自公开信息，不保证准确。

## 安装

需要 Orca 1.4.248 或更新版本，以及 `/usr/bin/python3`（3.9+，只用标准库）。在 macOS 上测试过；Linux 未测试；不支持 Windows。

```sh
orca plugin install Whohahaha/tibo-forecast
```

Orca 会先列出权限并要求批准。装好后点右侧栏的日历图标。

## 显示什么

- **等级和倒计时**：S 已排期/官宣、A 高概率/预告、B 前置信号、C 刚落地、平静。目标是截止时间时写「最晚」。
- **八个公开来源**的 24h/48h 概率和状态：codex-reset.com、tiboreset.com、whenreset.online、codex-resets.com、quotareset.net、@thsottiaux 推文（经 [follow-builders](https://github.com/zarazhangrui/follow-builders)）、OpenAI Status、OpenAI News。
- **本机 Codex 用量**：5 小时和 7 天窗口，数字是已用份额。
- Gemini、Antigravity、Claude 的预测，以及最近的重置和讨论。
- **状态栏条目**：等级和倒计时，点击显示或隐藏右侧栏。

## 隐私和权限

- 插件以 `trusted-worker` 运行，因为面板本身不能读文件或启动 Python。这意味着后台进程有你账户的普通权限。没有申请任何 Orca capability。
- 后台只启动两样东西，都不经过 shell：预测引擎，以及打开面板用的 `orca plugin open`。
- 引擎读取 `~/.codex/sessions` 里的额度百分比和重置时间，只在本机显示。对上述来源只发普通的 GET 请求，不上传任何数据。
- 推文和标题一律按纯文本显示，只能打开 `https` 链接。

## 更新方式

数据超过 20 分钟时，插件运行 `tibo_forecast.py --json`，自动运行之间至少隔 5 分钟。`--json` 不改变任何触发状态。

### 可选：用它触发自动化

引擎也可以单独作为 Orca 自动化的预检使用。`--precheck` 只在有值得处理的事件时以 0 退出，并把快照写到 `~/.local/state/tibo-forecast/`，面板会直接读取它，并显示触发历史。用法见 [`skill/SKILL.md`](skill/SKILL.md)（其中的 Burnerd 是作者自己的 bot）。

如果存在 `~/.agents/skills/tibo-forecast`，插件会优先使用那一份引擎，让面板和触发器结果一致；否则使用自带的 `skill/scripts/tibo_forecast.py`。

## 开发

```sh
orca plugin dev load .
orca plugin test .
orca plugin check .
python3 -m unittest discover -s tests
```
