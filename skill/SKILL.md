---
name: tibo-forecast
description: Aggregate public Codex quota-reset forecasts and wake Burnerd only for actionable reset signals.
---

# Tibo Forecast

Run `python3 ~/.agents/skills/tibo-forecast/scripts/tibo_forecast.py --summary` for a compact Chinese summary, or `--json` for the full read-only snapshot. Orca prechecks should run `python3 ~/.agents/skills/tibo-forecast/scripts/tibo_forecast.py --precheck`; it is silent when no event is due and exits 0 only when Burnerd should wake. Acknowledge handled events with `--ack EVENT_ID`.

`--json` prints schema version 1. Every precheck atomically refreshes the same schema at `latest.json`; `snapshot.json` is retained as the most recent precheck that fired an event. The snapshot contains the current tier and wake decision, source health/probabilities, UTC/Berlin target countdown, local 5h/7d quota ages, Gemini/Antigravity/Claude forecasts, quoted tweet/reset text with safe links, precheck decision, and bounded fired-event history.

Tier order: **S** scheduled/announced reset with a future target within 36 hours; **C** confirmed reset landing; **A** high probability or fresh tease/reset talk. **B** reports major incidents or flagship/Codex model announcements for context only and never wakes the bot.

Exit codes: `0` event due (precheck), `1` quiet/error (precheck), `0` successful summary/JSON/ack, `2` invalid arguments.
