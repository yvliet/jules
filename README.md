<p align="center">
  <img src="assets/banner.png" alt="Jules" width="640">
</p>

<h1 align="center">Jules</h1>

<p align="center">
  <strong>No Dots? No Grokbot? No problem.</strong><br>
  A local Telegram companion framework for Antigravity, wrapped around a rainbow octopus that manages your sessions as long as Antigravity is running.
</p>

<p align="center">
  <a href="https://github.com/yvliet/jules/releases/tag/v1.0.0"><img src="https://img.shields.io/badge/release-v1.0.0-E5484D.svg?logo=github&logoColor=white" alt="Release v1.0.0"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-F76B15.svg?logo=python&logoColor=white" alt="Python 3.11+"></a>
  <a href="https://github.com/yvliet/jules/actions/workflows/ci.yml"><img src="https://github.com/yvliet/jules/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="docs/USAGE.md"><img src="https://img.shields.io/badge/telegram-bot-0090FF.svg?logo=telegram&logoColor=white" alt="Telegram Bot"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-6E56CF.svg?logo=gnu&logoColor=white" alt="License AGPL-3.0"></a>
</p>

You're vibecoding across sessions and don't want to keep looking back and forth at your laptop while you scroll or step away. Named after Google Jules (and borrowing the octopus mascot), this Jules runs locally on your machine with **zero runtime dependencies**: a two-way Telegram bridge, warm `agy` worker, telemetry reader, and Windows sleep-guard sidecar. You aren't forced into the rainbow octopus or `jules-ops` persona either, though Jules will be sad if you don't keep its natural form.

<p align="center">
  <img src="assets/demo-1-status.png" alt="Jules /status command in Telegram" width="31%">
  <img src="assets/demo-2-chat.png" alt="Natural chat orchestration in Telegram" width="31%">
  <img src="assets/demo-3-card.png" alt="Jules completion card in Telegram" width="31%">
</p>

## Quick setup

Requires Windows, Python 3.11+, and an authenticated `agy` CLI on `PATH`.

```powershell
python scripts/setup.py
```

The wizard checks your environment, links the sidecar to your checkout (`--copy` to copy files), lets you pick a preset (`balanced`, `night-owl`, `always-on-desk`, `battery-saver`) or run **Custom** setup, validates your `@BotFather` token, syncs all 33 Telegram commands, offers to upload [assets/avatar.jpg](assets/avatar.jpg) as your bot's profile picture, waits for `/start <code>` pairing, and sends a test message.

```powershell
python scripts/setup.py --doctor            # verify links, token state, hub, and heartbeat
python scripts/setup.py --reconfigure       # change preset or limits without touching your token
```

Restart Antigravity (or the `sleep-guard` sidecar) after setup or updates so the background poller loads the new code.

## What Jules does while you're away

- **Approve prompts and answer questions from your phone**: Queued permission prompts render `Allow once` / `Deny` buttons and accept plain-text replies. Multi-question clarifications render inline buttons, multi-select toggles, `"Other"` text capture, `★ Defaults`, and shorthand (`1: 2, 2: 1,3`). Native desktop permission dialogs notify you with a direct Remote Control link.
- **Mindful of your time, your sleep, and your laptop's sleep**: Holds Windows awake on Modern Standby (`S0ix`) while active agents or compute jobs run, skips idle dev servers, warns at `<= 25%` unplugged, and releases the lock at `<= 15%`. Dismisses desktop completions when you're at the keyboard, queues overnight notices (`23:00-07:30`) into one morning digest with quick actions, and accepts natural requests like `"im going to bed"` or `"stay awake for 2h"`.
- **Fast orchestration without wasting quota**: Coding messages go straight to your active desktop session with zero extra LLM hop, and local commands read disk state for zero tokens. Use `/focus` to lock unaddressed replies to one project, `/stayawake`, `/allowsleep`, `/bedtime`, `/new`, `/model`, `/effort`, `/subagents`, `/diff`, `/search`, `/remember`, and `/remind`.
- **Safe controls with 1-tap Undo**: Natural-language phrasing goes through Jules directly instead of brittle regexes. Reversible tweaks run immediately with a 10-minute **Undo** button logged to `/history`; destructive actions always ask Confirm/Dismiss. If quota hits the `<= 10%` brake, Jules falls back to 1-tap quick-action buttons.
- **Customize everything**: Adjust quiet hours, delays, alert thresholds, power flags, models, and memory limits via `/settings` in Telegram, `telegram_bridge.py config`, or secret-scrubbed profile export/import.

## At a glance

- **Zero runtime dependencies**: Python 3.11+ stdlib only (`35.5 MB` sidecar RSS).
- **Direct routing**: `< 0.2 s` project follow-ups (no wrapper LLM), `~60 ms` FTS5 transcript search, `~0.03 ms` local message routing.
- **Verified offline**: 5 self-test suites (405 assertions) run on Windows CI. Full methodology and model comparisons live in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

## Documentation

- [docs/USAGE.md](docs/USAGE.md): Full 33-command reference, presets, CLI config, and reply shorthand.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): System diagram, routing internals, safety/security table, all default limits, and module split.
- [docs/BENCHMARKS.md](docs/BENCHMARKS.md): Latency breakdowns, model comparisons, and memory footprint.

## Make it yours

Telegram transport sits behind a single module, so you can swap the mascot, persona (`agents/jules-ops.md`), or chat frontend (Discord, Slack, Matrix). Windows is supported today (`SetThreadExecutionState` and `GetLastInputInfo`); if you're on macOS or Linux and want to port it, fork it and simply ask your Antigravity to do so.

## License

Licensed under the [GNU Affero General Public License v3.0](LICENSE) (`AGPL-3.0-only`). You are free to modify and self-host it; if you distribute or host a modified version for others, keep your changes open under AGPL-3.0 as well.
