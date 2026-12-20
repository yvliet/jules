# Jules Architecture & Internals

This document covers the internal layout, message routing, security boundaries, and configurable limits behind Jules. For setup and daily commands, see [USAGE.md](USAGE.md). For latency and memory measurements, see [BENCHMARKS.md](BENCHMARKS.md).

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

- Coding messages bypass Jules and hit the Antigravity hub directly via `SendUserCascadeMessage` (tagged `Sent through Jules`, honoring `/focus`).
- Zero-token commands read local SQLite (`conversation_summaries.db` FTS5 BM25), JSON state, and hub manifests straight off disk.
- Only ops questions, direct addresses, foreign-project questions, and replies to Jules messages wake the persistent `agy --input-format stream-json` worker (`jules-ops`, defaulting to `gemini-4-hydrogen-low` with `--effort low`).
- Streaming drafts and typing heartbeats (`_DraftStreamer`, `_TypingHeartbeat`) keep Telegram responsive while `JulesWorker` thinks.
- Long responses split past 3,800 characters without breaking HTML tags; completions longer than `alerts.digestMinChars` (default `700`) are summarized with a `Full Output` button.
- `voice_variants.py` holds 42 buckets (426 phrasing lines) so repeated alerts and receipts vary naturally.

## Message routing

Outside `/commands` and active clarification prompts, incoming Telegram messages take one of four paths:

| Message type | Destination | Behavior |
|---|---|---|
| Direct address (`"yo jules..."`, `"hey jules..."`, `"jules,..."`, `"@jules"`) | `JulesWorker` | Persistent `agy --input-format stream-json` worker running `jules-ops` |
| Swipe-reply to a Jules message (`type == "jules_chat"`) | `JulesWorker` | Stays with Jules instead of waking a coding session |
| Greetings, acks, quota/session queries, foreign-project questions, ops commands | `JulesWorker` / local handlers | Handled without waking a coding session |
| Project text/media or reply to a completion/waiting/inspect/alert card | Target hub session | Forwarded straight via `SendUserCascadeMessage` (honoring `/focus`); pushes the turn result back when the desktop agent stops |

If `telegram_state.json` has no active session yet, unaddressed messages fall back to Jules.

## Action safety & LLM-first nuance

Free-text intent (`"im going to bed"`, `"gn jules"`, `"bout to pass out, keep the eval running"`, negations, hypotheticals, or `"tell abcd1234 im going to bed"`) goes through `JulesWorker` (`jules_actions.py` executes the structured tag). When the quota brake (`<= alerts.llmBrakePct`, default `10%`) blocks LLM calls, Jules displays 1-tap inline buttons (`Stay Awake 4h`, `Allow Sleep`, `Bedtime`, `Mute 2h`, `Resume`) next to slash commands instead of guessing intent with brittle regexes.

- **Auto-executed with 10-minute Undo**: `send`, `new`, `pin`, `unpin`, `rename`, `sleep_guard`, `mute`, `unmute`, `bedtime`, `set_pref`, `apply_preset`, `focus`, `remind`, `remember` (all logged to `/history`).
- **Always Confirm/Dismiss**: `cancel`, `cancel_subagents`, `archive`, `unarchive`, `forget`, `reset_prefs`, `power.enabled=false`.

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

Every value below is editable via `python scripts/setup.py --reconfigure`, `telegram_bridge.py config set <key> <val>`, or Telegram `/settings set <key> <val>`:

| Key | Default | Behavior |
|---|---|---|
| `quiet.enabled` | `true` | Queue non-urgent notices during quiet hours |
| `quiet.start` / `quiet.end` | `23:00` / `07:30` | Overnight quiet window (24h `HH:MM`) |
| `quiet.silentOvernight` | `true` | Deliver overnight alerts silently |
| `quiet.morningDigest` | `true` | Send one catch-up digest after quiet hours |
| `timing.notifyDelaySec` | `60` | Delay before desktop completions/prompts ping your phone |
| `timing.askWaitSec` | `240` | Hook clarification wait timeout (s) |
| `timing.activeDismissIdleSec` | `15` | Auto-dismiss desktop completions if active within (s) |
| `timing.desktopDeferIdleSec` | `60` | Minimum idle time before desktop alerts ping phone (s) |
| `alerts.highContextPct` | `85` | Context fill warning threshold (%) |
| `alerts.lowQuotaPct` / `backupQuotaMinPct` | `15` / `20` | Quota alert and backup candidate threshold (%) |
| `alerts.llmBrakePct` | `10` | Pause `JulesWorker` LLM calls at or below (%) |
| `alerts.lowBatteryPct` | `25` | Unplugged battery warning (%) |
| `alerts.longRunSec` / `stalledSec` | `300` / `900` | Long-run (`5m`) and stalled (`15m`) session alerts |
| `alerts.digestMinChars` / `diffAttachChars` | `700` / `2200` | Digest summary threshold and `.diff` attachment threshold |
| `power.enabled` / `keepDisplayOn` / `ignoreDevServers` | `true` / `true` / `true` | Sleep guard toggles (`ES_DISPLAY_REQUIRED` for Modern Standby S0ix) |
| `power.batteryCutoffPct` | `15` | Release wake lock unplugged at or below (%) |
| `power.pollIntervalSec` / `maxTimerHoldHours` | `5` / `4` | Sleep-guard poll interval (s) and max timer hold (h) |
| `worker.julesVoice` | `true` | Use Jules AI persona replies and digests |
| `worker.defaultModel` / `defaultEffort` | `gemini-4-hydrogen-low` / `low` | Default ops chat model and effort |
| `worker.deepModel` / `deepEffort` | `gemini-4-hydrogen-medium` / `medium` | `/deep` model and effort |
| `worker.idleUnloadSec` | `2700` | Close idle warm worker after 45 min |
| `worker.turnTimeoutSec` / `deepTimeoutSec` / `maxTurns` | `45` / `60` / `16` | Turn timeouts (s) and max turns per warm worker session |
| `memory.maxItems` / `promptLimit` | `25` / `15` | Saved `/remember` cap and per-turn prompt injection cap |

## Offline self-tests

5 offline self-test suites totaling **405 `assert` statements** (run automatically on Windows CI):

```powershell
python sidecars/sleep-guard/jules_worker.py                     # 23 asserts
python sidecars/sleep-guard/telemetry_reader.py                 # 77 asserts
python sidecars/sleep-guard/telegram_bridge.py self-test        # 226 asserts
python sidecars/sleep-guard/sleep_guard.py --self-test          # 24 asserts
python sidecars/sleep-guard/tests/test_config_and_actions.py    # 55 asserts
```

## Module split for forks

Telegram transport lives behind `sidecars/sleep-guard/tg_transport.py`, while telemetry, session detection, transcript search, `jules_config.py`, `jules_actions.py`, `jules_worker.py`, `cascade_actions.py`, and `sleep_guard.py` talk to Antigravity and Windows directly. Swapping to Discord, Slack, or Matrix means replacing `tg_transport.py` and the formatting/callback edges in `tg_handlers.py` and `tg_notifications.py`.
