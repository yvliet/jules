<p align="center">
  <img src="assets/banner.png" alt="Jules" width="640">
</p>

<h1 align="center">Jules</h1>

<p align="center">
  <strong>No Dots? No Grokbot? No problem.</strong><br>
  A local Telegram companion framework for Antigravity, wrapped around a rainbow octopus that manages your sessions as long as Antigravity is running.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-1.0.0-ff5a36?style=flat-square" alt="Version 1.0.0">
  <img src="https://img.shields.io/badge/python-3.11%2B-f5a623?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib)-8ac926?style=flat-square" alt="Zero runtime dependencies">
  <img src="https://img.shields.io/badge/platform-Windows-2d8cf0?style=flat-square&logo=windows&logoColor=white" alt="Platform Windows">
  <img src="https://img.shields.io/badge/bridge-Telegram-26a5e4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram bridge">
  <img src="https://img.shields.io/badge/tests-405%20asserts%20passing-1f9d8b?style=flat-square" alt="405 assertions passing">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-4f5d95?style=flat-square" alt="AGPL-3.0 License"></a>
</p>

You're vibecoding across sessions and don't want to keep bouncing your eyes back and forth to your laptop while you scroll or walk away. Named after Google Jules (and borrowing the octopus mascot), this Jules runs locally on your machine as a customizable framework for any agentic assistant instead of a separate cloud coding agent: a two-way bridge, warm `agy` CLI worker (`jules-ops`), telemetry reader, and Windows sleep-guard sidecar with zero runtime dependencies (`pyproject.toml`). You aren't locked into the rainbow octopus or `jules-ops` persona either, though Jules will be sad if you don't keep its natural form.

> [!NOTE]
> `v1.0.0` targets Windows (`SetThreadExecutionState` and `GetLastInputInfo`) and Python 3.11+ with an authenticated `agy` CLI on `PATH`. If you're on macOS or Linux, simply ask your Antigravity to port the power and idle hooks (for example with `caffeinate` or `systemd-inhibit`).

## How it fits together

```mermaid
flowchart LR
    TG["Telegram (Phone)"] <-->|"Bot API + Drafts"| BR["telegram_bridge.py"]
    BR -->|"0-token commands"| DB["SQLite FTS5 + JSON State"]
    BR -->|"Direct project msg / media"| HUB["Antigravity Hub RPC"]
    BR -->|"Ops chat / @jules"| WK["JulesWorker (agy stream-json)"]
    BR <-->|"IPC questions & perms"| IPC["tg_requests / tg_responses"]
    CFG["jules_config.py"] -->|"prefs & presets"| BR
    CFG -->|"power & cutoff"| SG["sleep_guard.py"]
    SG -->|"SetThreadExecutionState"| WIN["Windows Power + Idle API"]
    SG -->|"Hub / process / battery state"| BR
    HUB <-->|"Sessions & transcripts"| DB
```

Your coding messages bypass Jules and hit the Antigravity hub directly via `SendUserCascadeMessage`. Zero-token commands read local SQLite, JSON, and hub state straight off disk. Only questions meant for Jules wake the warm `agy` worker.

## Quick setup

Run the interactive setup wizard from the repo root:

```powershell
python scripts/setup.py
```

The wizard checks Python, Windows, and `agy`, links the sidecar forwarders to your real checkout path (`--copy` to copy files instead), lets you pick a preset (`balanced`, `night-owl`, `always-on-desk`, `battery-saver`) or run **Custom** setup (and save it as a named preset), validates your `@BotFather` token, syncs all 33 Telegram commands, offers to upload [assets/avatar.jpg](assets/avatar.jpg) as your bot's profile picture via `setMyProfilePhoto` (with `@BotFather` `/setuserpic` fallback), waits for `/start <code>` pairing, and sends a test message.

```powershell
python scripts/setup.py --doctor            # check links, token state, hub, and heartbeat
python scripts/setup.py --reconfigure       # change preset/prefs without touching your token
python scripts/setup.py --preset night-owl  # apply a preset directly
```

Restart Antigravity (or the `sleep-guard` sidecar) after setup or code edits so the background poller loads the updated files. For scripted or step-by-step setup (`install_plugin.py` + `telegram_bridge.py init` / `config`), see [docs/USAGE.md](docs/USAGE.md).

## What Jules handles while you're away

### Approve prompts and answer questions from your phone
- **IPC permission gates**: Queued permission requests render `Allow once` and `Deny` buttons and accept plain-text replies (`yes`, `allow`, `no`, `deny`).
- **Multi-question clarifications**: `ask_question` prompts (including desktop prompts bridged via `HandleCascadeUserInteraction`) render inline choice buttons, multi-select toggles, custom `"Other"` text capture, `★ Defaults`, and `✕ Cancel Prompt`. Reply in one message with shorthand (`2`, `1,3`, `1 2 1`, or `1: 2, 2: 1,3, 3: use SQLite`).
- **Desktop permission waits**: Native UI confirmation prompts and desktop permission queues ping your phone after you've stepped away (`timing.notifyDelaySec`, default `60s`) with an `Open Antigravity Remote Control` button.
- **Long-running and stalled sessions**: Commands running `>= 5m` and `RUNNING` sessions idle for `>= 15m` with no progress send alerts with `Inspect`, `Nudge`, `Snooze 15m` (`Snooze 1h` on stalled), and `Cancel` buttons.

### Mindful of your time, your sleep, and your laptop's sleep
- **Modern Standby sleep guard**: `sidecars/sleep-guard/sleep_guard.py` holds `ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED` (needed on S0ix laptops so display blanking does not suspend active agents) while root sessions, subagents, hook turns, non-daemon compute processes, or one-shot timers are active.
- **Manual holds & bedtime mode**: Tell Jules `"don't make my computer sleep"`, `"stay awake for 2h"`, `"keep awake but screen off"`, `"let it sleep now"`, or `"im going to bed"`. Or use `/stayawake`, `/allowsleep`, and `/bedtime`. Bare wake holds default to 4 hours and still release at your unplugged battery cutoff.
- **Ignores idle dev servers**: Filters out dev servers and watchers (`npm run dev`, `pnpm dev`, `astro dev`, `uvicorn --reload`, and Antigravity infra processes) when `power.ignoreDevServers` is on.
- **Battery safety**: Warns on Telegram at `<= 25%` unplugged while holding a wake lock, then releases the lock at `<= 15%` unplugged (both configurable).
- **Idle-aware notifications**: Reads Windows user idle time (`get_user_idle_seconds()`) so desktop completions dismiss quietly if you're at the keyboard (`idle < 15s`) and wait until you've stepped away before buzzing your phone. Telegram-sent turns skip the delay and return as soon as the turn stops.
- **Overnight quiet hours & morning digest**: Notices during `23:00-07:30` (minute-accurate start/end, or disabled via `quiet.enabled`) queue quietly into one morning catch-up digest with `Inspect` and `Archive` buttons.

### Fast orchestration and LLM-first natural language
- **Direct project routing & focus lock**: Unaddressed project messages (plus photos or documents saved to `tg_uploads`) forward straight to `SendUserCascadeMessage` tagged `Sent through Jules`. Run `/focus <project>` (or ask Jules `"focus on <project>"`) so another session finishing never hijacks your thread.
- **LLM-first nuance, zero brittle regex guessing**: Free-text intent (`"im going to bed"`, `"gn jules"`, `"bout to pass out, keep the eval running"`, negations, hypotheticals, or `"tell abcd1234 im going to bed"`) goes through `JulesWorker` so phrasing nuance stays intact. When the quota brake (`<= 10%`) blocks LLM calls, Jules shows 1-tap inline buttons (`Stay Awake 4h`, `Allow Sleep`, `Bedtime`, `Mute 2h`, `Resume`) next to slash commands.
- **Safe auto-execution with 1-tap Undo**: Reversible requests (`send`, `new`, `pin`, `unpin`, `rename`, `sleep_guard`, `mute`, `unmute`, `bedtime`, `set_pref`, `apply_preset`, `focus`, `remind`, `remember`) run immediately with a 10-minute **Undo** button and log to `/history`. Destructive or permanent-off actions (`cancel`, `archive`, `unarchive`, `forget`, `reset_prefs`, `power.enabled=false`) always ask Confirm/Dismiss.
- **Remote session controls**: Start chats with `/new [--model name] [--effort lvl] <project> <prompt>`, swap models or effort with `/model` and `/effort` buttons, cancel subagents with `/subagents`, pull `.diff` attachments when `/diff` exceeds `alerts.diffAttachChars` (`2,200`), or swipe-reply on any card to inspect or follow up.

### Telegram UX that reads like a chat, not a log dump
- **Streaming drafts and HTML-safe chunking**: Uses Telegram message drafts and typing heartbeats (`_DraftStreamer`, `_TypingHeartbeat`) while `JulesWorker` thinks, splits replies past 3,800 chars without breaking HTML tags, and summarizes long completions (`> 700` chars) with a `Full Output` button.
- **Varied voice**: `voice_variants.py` holds 42 buckets (426 phrasing lines) so repeated alerts and receipts don't repeat the same robotic template.
- **Plan-aware quota and session bars**: Formats stacked 10-block bars for `5h`, `wk`, `ctx`, and `eff`, distinguishing `Starter · Free` (weekly-only), `Pro · Trial`, `Pro`, and `Ultra`. Alerts at `<= 15%` quota with the best backup account, brakes `JulesWorker` model calls at `<= 10%`, and restarts the warm worker when your active account changes.

Example card format (illustrative layout matching `agents/jules-ops.md`):

```text
5h   30% [███░░░░░░░] 2h left
wk   72% [███████░░░] 4d 3h left
ctx  42% [████░░░░░░] LOW
eff  80% [████████░░] HIGH
```

- **Fully customizable via `/settings` or CLI**: View and tweak quiet hours, delays, alert thresholds, power flags, worker models/timeouts, and memory limits with `/settings`, `/settings set <key> <val>`, `/settings preset <name>`, `/settings save-preset <name>`, or `python sidecars/sleep-guard/telegram_bridge.py config export|import <file>` (secret-scrubbed JSON).
- **33 registered commands** (`/last` aliases `/inspect`): `/status`, `/pool`, `/chats`, `/runs`, `/projects`, `/tasks`, `/inspect`, `/diff`, `/files`, `/subagents`, `/search`, `/brief`, `/remind`, `/remember`, `/memory`, `/forget`, `/new`, `/model`, `/effort`, `/send`, `/ask`, `/deep`, `/web`, `/pause`, `/resume`, `/jules`, `/settings`, `/bedtime`, `/stayawake`, `/allowsleep`, `/focus`, `/history`, and `/help`. Full syntax lives in [docs/USAGE.md](docs/USAGE.md).

## Message routing

Outside `/commands` and active clarification prompts, incoming Telegram messages follow one of four paths:

| Message type | Destination | Behavior |
|---|---|---|
| Direct address (`"yo jules..."`, `"hey jules..."`, `"jules,..."`, `"@jules"`) | `JulesWorker` | Persistent `agy --input-format stream-json` worker running `jules-ops` (`gemini-4-hydrogen-low`, `--effort low`) |
| Swipe-reply to a Jules message (`type == "jules_chat"`) | `JulesWorker` | Stays with Jules instead of waking a coding session |
| Greetings, acks, quota/session queries, foreign-project questions, ops commands | `JulesWorker` / local handlers | Handled without waking a coding session |
| Project text/media or reply to a completion/waiting/inspect/alert card | Target hub session | Forwarded straight via `SendUserCascadeMessage` (tagged `Sent through Jules`, honoring `/focus`); pushes the turn result back when the desktop agent stops |

If `telegram_state.json` has no active session yet, unaddressed messages fall back to Jules.

## Performance and footprint

Local paths measured on Windows 11, Python 3.13.3, 1 live `language_server.exe` hub, 117 `hub_*.json` files, and a 61.4 MB `conversation_summaries.db` (1,475 conversation summaries, 905 FTS5 chunks) on `2026-12-20`. Full breakdown in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

| Path | p50 | p95 | What it does |
|---|---:|---:|---|
| User idle probe | 0.001 ms | 0.005 ms | Win32 `GetLastInputInfo` check |
| Message routing (6 messages) | 0.027 ms | 0.029 ms | ~4.5 us/message local classification |
| Multi-question shorthand parse | 0.029 ms | 0.033 ms | Parses `1: 1, 2: 1,3, 3: ...` answers |
| Dev-server filter (8 commands) | 0.061 ms | 0.123 ms | ~7.6 us/command daemon classification |
| HTML-safe chunking (14.7 KB) | 0.173 ms | 0.266 ms | Splits into 4 chunks preserving open tags |
| Project registry scan | 4.98 ms | 8.39 ms | Reads local project definitions |
| Process tree snapshot | 9.01 ms | 10.20 ms | Win32 Toolhelp child scan |
| Live hub discovery (117 files) | 17.06 ms | 25.88 ms | Scans newest 12 `hub_*.json` manifests |
| Transcript FTS5 search | 60.40 ms | 95.80 ms | Read-only SQLite BM25 over 905 chunks |
| Context assembly (warm / cold) | 120.51 ms | 152.61 ms | 384.99 ms single cold sample |

- **End-to-end turn speed** (`2026-12-09`, `agy --sandbox --disable-slash-commands --agent jules-ops`): direct project follow-up `< 0.2 s` (zero LLM hop), structured clarification card dispatch `< 50 ms`, warm `JulesWorker` Turn 2 on `gemini-4-hydrogen-low` `7.35-7.83 s` with full `[STATE]` (`6.55 s` without `[STATE]`). Use `/deep` (`gemini-4-hydrogen-medium`) only for tracebacks or design questions.
- **Footprint**: `35.5 MB` RSS (imported sidecar), `0` runtime dependencies, `635.8 ms` cold `sleep_guard` import.

## Reliability and security

| Guarantee | Mechanism |
|---|---|
| Zero runtime dependencies | Python 3.11+ stdlib only (`dependencies = []` in `pyproject.toml`); optional `scrapling` fallback for `/web` |
| Crash-safe state files | Atomic temp-file writes + `os.replace` in `sleep_guard.py` and `tg_state.py` |
| Pairing & path safety | Single-use `pairCode` checked with `hmac.compare_digest`; `safe_child_path` + `SAFE_REQ_ID_RE` restrict IPC paths |
| Config boundary | `jules_config.py` blocks edits to `botToken`, `chatId`, and `pairCode`; `config export` scrubs all credentials |
| SSRF protection | `/web` rejects private, loopback, link-local, reserved, multicast, and unspecified IPs |
| Proxy & console isolation | `_NO_PROXY_OPENER` keeps `127.0.0.1` hub RPCs off system proxies; `CREATE_NO_WINDOW` prevents flashing console windows |
| Auto-recovery | `sidecar.json` sets `"restart_policy": "always"`; `JulesWorker` resets on active account changes and unloads after `worker.idleUnloadSec` |
| Quota & power brakes | Halts `JulesWorker` LLM calls at `<= alerts.llmBrakePct` (`10%`); releases sleep lock at `<= power.batteryCutoffPct` (`15%`) unplugged |

## Default limits

Every value below is editable via `python scripts/setup.py --reconfigure`, `telegram_bridge.py config set`, or `/settings set`:

| Key | Default | Behavior |
|---|---|---|
| `quiet.start` / `quiet.end` | `23:00` / `07:30` | Overnight quiet window (toggle with `quiet.enabled`) |
| `timing.notifyDelaySec` | `60` | Delay before desktop completions/prompts ping your phone |
| `alerts.highContextPct` | `85` | Context fill warning threshold (%) |
| `alerts.lowQuotaPct` / `llmBrakePct` | `15` / `10` | Quota alert and LLM call brake (%) |
| `alerts.lowBatteryPct` / `power.batteryCutoffPct` | `25` / `15` | Unplugged battery warning vs wake-lock release (%) |
| `alerts.longRunSec` / `stalledSec` | `300` / `900` | Long-run (`5m`) and stalled (`15m`) session alerts |
| `worker.idleUnloadSec` | `2700` | Closes the warm `agy` process after 45 min idle |
| `memory.maxItems` / `promptLimit` | `25` / `15` | Saved `/remember` cap and per-turn prompt injection cap |

## Tests

5 offline self-test suites totaling **405 `assert` statements** (all PASS on `2026-12-20`):

```powershell
python sidecars/sleep-guard/jules_worker.py                     # 23 asserts
python sidecars/sleep-guard/telemetry_reader.py                 # 77 asserts
python sidecars/sleep-guard/telegram_bridge.py self-test        # 226 asserts
python sidecars/sleep-guard/sleep_guard.py --self-test          # 24 asserts
python sidecars/sleep-guard/tests/test_config_and_actions.py    # 55 asserts
```

## Limitations

- **Antigravity must be running**: Jules is a local sidecar, not a hosted server. Close Antigravity and the bridge stops.
- **Windows only today**: `SetThreadExecutionState` and `GetLastInputInfo` target Windows. On macOS or Linux, ask your Antigravity to port the power and idle layer (`caffeinate`, `pmset`, `systemd-inhibit`).
- **Native desktop permission dialogs**: IPC-queued permissions accept `Allow once` / `Deny` directly in Telegram. Native Antigravity modal permissions notify your phone with an `Open Antigravity Remote Control` link instead of clicking inside the desktop UI.

## Make it yours

Telegram transport lives behind `sidecars/sleep-guard/tg_transport.py`, while telemetry, session detection, transcript search, `jules_config.py`, `jules_actions.py`, `jules_worker.py`, `cascade_actions.py`, and `sleep_guard.py` talk to Antigravity and Windows directly. Use [assets/avatar.jpg](assets/avatar.jpg) for the default rainbow octopus avatar, or swap the mascot, persona (`agents/jules-ops.md`), preset, or even the chat frontend (Discord, Slack, Matrix). If you want to customize it or port it off Windows, fork it and simply ask your Antigravity to do so.

## License

Licensed under the [GNU Affero General Public License v3.0](LICENSE) (`AGPL-3.0-only`). You are free to modify and self-host it; if you distribute or host a modified version for others, keep your changes open under AGPL-3.0 as well.
