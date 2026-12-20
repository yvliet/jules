# Using Jules

## Talking to Jules vs talking to your project

Every message you send in Telegram (outside `/commands` and pending clarification prompts) hits one of three paths:

1. **Address Jules directly** when you want status, session actions, or ops help:
   - `"yo jules what's running?"`
   - `"hey jules, just send run pytest -q to abcd1234"`
   - `"jules, should I swap accounts?"`
   - `"explain that simpler, jules"`
2. **Swipe-reply to a Jules message** when you want to keep chatting with Jules like a normal assistant. Any reply where the parent message was authored by Jules (`type == "jules_chat"`) stays with Jules, even if that reply referenced a session ID for context.
3. **Just type normally** (or swipe-reply to a completion, waiting, inspect, or alert card) when you are talking to the project itself. The bridge forwards your text (and any attached image or document path) straight to that session via `SendUserCascadeMessage` and pushes the desktop agent's finished response back to Telegram as soon as its turn stops.

Greetings (`"yo"`, `"hey"`), acknowledgments (`"thanks"`, `"ok"`, `"cool"`), and explicit Antigravity meta questions (`"how is quota?"`, `"what's running?"`) stay with Jules even without `"yo jules"`, so saying `"thanks"` never wakes up a coding agent for a wasted turn.

## Auto-executed actions vs confirmation buttons

When Jules emits a `[[ACTION:...]]` tag:

- **Auto-executed immediately**: Direct imperatives (`"yo jules, send..."`, `"just send it"`, `"reply saying..."`, `"forward this to..."`, `"can you make a new chat..."`, `"yes, rename it"`) run `send`, `new`, `pin`, `unpin`, or `rename` right away with a receipt. Reversible control tweaks (`sleep_guard`, `mute`, `unmute`, `bedtime`, `set_pref`, `apply_preset`, `focus`, `remind`, `remember`) run immediately with a 10-minute **Undo** button logged to `/history`.
- **1-tap Confirm/Dismiss buttons**: Questions (`"should I nudge abcd1234?"`) or destructive/permanent/bulk operations (`cancel`, `cancel_subagents`, `archive`, `unarchive`, `forget`, `reset_prefs`, `power.enabled=false`) attach inline buttons instead of acting unilaterally.

## Telegram commands

### Live state & telemetry (0 tokens)

| Command | Purpose |
|---|---|
| `/status` | Active sessions, compute jobs, AC/battery power, and current account quota |
| `/projects` | Registered projects in `~/.gemini/config/projects` with active/recent counts |
| `/tasks [project]` | Running, waiting, and recent sessions (filterable by project name) |
| `/inspect <id>` | Last prompt, response, and metrics for a session (also works as a swipe-reply) |
| `/diff [project]` | Git diff summary; sends a `.diff` file attachment when output exceeds 2,200 chars |
| `/files [project]` | Git working-tree status and 5 most recent commits |
| `/subagents` | Currently running subagent sessions with inline Cancel buttons |
| `/pool` or `/quota` | Saved account pool quotas, reset timers, and best swap candidate |
| `/chats` | Live and recent `tok/s`, cache hit %, and context window fill |
| `/runs` | Sleep guard lock state, tracked child processes, and active timers |
| `/brief` | Quick recap of recent completions, alerts, and open clarifications |
| `/search <query>` | Search past conversation transcripts |

### Session control & AI chat

| Command | Purpose |
|---|---|
| `/new [--model name] [--effort lvl] <project> <prompt>` | Start a new desktop session (supports native `/skill` chips and `"this chat"`) |
| `/model [name] [effort] [id]` | Inspect or switch a desktop session's model (with 1-tap buttons) |
| `/effort [level] [id]` | Inspect or switch a desktop session's effort level (filtered to what its model supports) |
| `/send <id> <message>` | Send a follow-up prompt directly to a session (or swipe-reply without ID) |
| `/ask <query>` | Force a query through `JulesWorker` (`gemini-4-hydrogen-low`) |
| `/deep <query>` | Escalate to `gemini-4-hydrogen-medium` (`--effort medium`) with deeper transcript context |
| `/web <query>` | Run a sandboxed live web lookup (blocks localhost, private IPv4/IPv6, and metadata hosts) |

### Memory, reminders & notifications

| Command | Purpose |
|---|---|
| `/remember [--pin] [--scope proj] [--ttl days] <rule>` | Save a persistent fact for Jules (default cap 25, configurable via `memory.maxItems`) |
| `/memory` | List saved memory entries |
| `/forget <id\|keyword>` | Delete matching memory entries |
| `/remind <15m\|2h\|HH:MM\|watch id> <msg>` | Schedule a time-based reminder or a completion watch on a session |
| `/pause [mins]` / `/resume` | Mute non-urgent alerts for `N` minutes (default 60); clarifications still get through |
| `/bedtime [nodisplay\|allow]` | Quiet alerts until `quiet.end`, enable morning digest, and preserve active builds |
| `/stayawake [4h] [nodisplay]` / `/allowsleep` | Temporarily hold PC awake (with optional screen-off) or clear the hold |
| `/focus <project\|off> [dur]` | Pin unaddressed replies to one project until cleared |
| `/history` | View recent autonomous Jules actions and setting changes |
| `/settings [keys\|set k v\|preset name\|save-preset name\|reset [k]]` | View or update defaults, quiet hours, thresholds, presets, and toggles |
| `/jules [on\|off\|reset]` | Pause AI voice (commands still work), turn it back on, or reset the warm worker |

## Setup wizard & CLI configuration

```powershell
python scripts/setup.py                                          # guided wizard (presets or custom + avatar upload)
python scripts/setup.py --doctor                                 # check Python, agy, links, config, hub, heartbeat
python scripts/setup.py --reconfigure --preset night-owl         # switch preset without touching token/chatId
python sidecars/sleep-guard/telegram_bridge.py config show       # print effective prefs
python sidecars/sleep-guard/telegram_bridge.py config set alerts.highContextPct 90
python sidecars/sleep-guard/telegram_bridge.py config save-preset weekday
python sidecars/sleep-guard/telegram_bridge.py config export profile.json   # secret-scrubbed
python sidecars/sleep-guard/telegram_bridge.py config import profile.json
```

Built-in presets: `balanced`, `night-owl`, `always-on-desk`, and `battery-saver`. Every auto-executed control tweak (`sleep_guard`, `mute`, `unmute`, `bedtime`, `set_pref`, `apply_preset`, `focus`, `remind`, `remember`) attaches a 10-minute **Undo** button; destructive or permanent changes (`cancel`, `archive`, `unarchive`, `forget`, `reset_prefs`, `power.enabled=false`) ask Confirm/Dismiss first.

## Answering multi-question prompts

When an agent hits `ask_question` while you are away:
- Tap the numbered choice buttons (`①`, `②`, etc.) to draft answers per question, tap **Other** to enter custom text for a question, or tap **Defaults** to fill recommended picks.
- Or reply with compact shorthand in one message:
  - Single question: `2` or `1,3`
  - Vector matching question count: `1 2 1` or `1, *, 2`
  - Keyed answers: `1: 2, 2: 1,3, 3: use SQLite`
