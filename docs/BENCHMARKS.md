# Jules Performance Benchmarks

All measurements below were collected on the same machine under identical local state unless noted otherwise:

- **Host**: Windows 11, Python 3.13
- **Hub**: 1 live `language_server.exe` process (`127.0.0.1:59021`), 82 `hub_*.json` files in `~/.gemini/antigravity/daemon/`
- **CLI invocation**: `agy --input-format stream-json --output-format stream-json --disable-slash-commands --sandbox --agent jules-ops`
- **Date**: 2026-12-09

## 1. Why Jules got slow

Profiling the live pipeline turned up three distinct bottlenecks before the user even saw a first token:

1. **Hub `ListConversations` payload cliff**: `get_conversations_snapshot` asked for `pageSize = limit + 6` (`18` on `build_compact_jules_context`, `30` on `get_running_conversations`). On the live hub, `ListConversations` latency jumped nonlinearly between 6 and 18 items:

   | `pageSize` | Response size | Measured latency |
   |---:|---:|---:|
   | `6` | 3,577 B | **33.7 ms** |
   | `12` | 6,582 B | **335.6 ms** |
   | `18` | 9,360 B | **1,607.4 ms** |

   That single RPC accounted for most of the **2,538.5-2,559.1 ms** spent inside `get_conversations_snapshot`.

2. **Unconditional synchronous subprocesses in context assembly**: `build_compact_jules_context` ran `get_projected_account_pool` (164.7 ms), `list_projects` (12.8 ms), `inspect_active_session_tasks` (38.0 ms), `get_conversations_snapshot` (2,559.1 ms), `git status -sb` + `git diff --stat` on up to 2 projects (470.4 ms), and `search_transcripts_rag` (76.8 ms) sequentially, totaling **2,976.6 ms** before writing a byte to `agy`.

3. **Prompt bloat, 3.5 s background timeouts, and unnecessary LLM hops**:
   - Repeating full instructions in `JULES_SYSTEM_PREAMBLE` and sending empty/unused JSON keys in `[STATE]` pushed `gemini-4-hydrogen-low` warm turns to **342-706 thinking tokens** (`12.98-22.15 s` total).
   - `narrate_clarification` used `timeout=3.5`s, which repeatedly expired (`jules_worker timeout after 3s` in `sleep_guard.err.log`) and called `self.close()`, killing the warm background worker.
   - Non-Jules project messages still paid the full context + `agy` round-trip plus a Confirm button click.

## 2. Before vs after optimization

| Component | Before | After | Change |
|---|---:|---:|---|
| `discover_live_hubs` | 32.8-183.8 ms | **15.8 ms** | Read newest 12 `hub_*.json` files sorted by mtime instead of all 82 |
| `build_compact_jules_context` (cold cache) | 2,976.6 ms | **490.3 ms** | Thread pool for pool/projects/tasks, `limit=8` (`pageSize=10`), conditional git check |
| `build_compact_jules_context` (warm cache) | 2,976.6 ms | **145.6 ms** | Extended `_CONVS_CACHE` TTL from 12 s to 20 s |
| `JulesWorker` warm Turn 2 (`hydrogen-low`) | 12.98-22.15 s | **7.35-7.83 s** | Slimmed `[STATE]` (dropped empty fields) and shorter preamble |
| Structured clarification dispatch | >= 3.5 s (timed out) | **< 50 ms** | Skip LLM intro on structured multi-question cards; raise fallback timeout to 12 s |
| Unaddressed project follow-up | 16-25 s + button tap | **< 0.2 s** | Direct `SendUserCascadeMessage` RPC, bypassing Jules LLM |

## 3. Model comparison (`agy stream-json`, `--effort low`)

Short 2-turn benchmark with `jules-ops` (no `[STATE]` payload, `task-120` and `task-86`):

| Model | Turn 1 (cold `init`) | Turn 2 (warm cache) | Notes |
|---|---:|---:|---|
| `gemini-4-hydrogen-low` | **10.38 s** (`init` 4.41 s) | **6.55 s** | Default; lowest latency on Gemini quota |
| `claude-sonnet-5-5-low` | 12.83 s (`init` 5.55 s) | **6.02 s** | Fast warm turn (0 thinking tokens), consumes Claude quota |
| `gemini-4-neon-low` | 20.54 s (`init` 9.09 s) | 8.66 s | Slower cold init and higher turn latency |
| `gemini-4-carbon-low` | 56.26 s (`init` 27.15 s) | 30.09 s | Too slow for interactive Telegram chat |

With full ops `[STATE]` (`~4.1-5.2 KB`), `gemini-4-hydrogen-low` Turn 1 still takes **17-22.6 s** (dominated by `agy` first-turn `init` of 4.4-8.9 s plus cold prompt cache), and warm Turn 2 takes **7.35-7.83 s**.

## 4. Dead ends tested and rejected

- **`--settings` disabling `mcpServers`, `hooks`, or `plugins`**: `agy --settings` only accepts `userSettings` schema keys. Passing `"hooks"`, `"mcpServers"`, or `"plugins"` causes `agy` to exit immediately with `Error: --settings: unknown setting "..."`.
- **`--effort none` or `--effort minimal` on `gemini-4-hydrogen-low`**: Rejected at CLI execution (`usage` all zeros, no `init`/`text` emitted); `low` is the minimum supported effort level.
- **Warming `init` via `prewarm()` `subprocess.Popen` alone**: Spawning the process takes ~22 ms, but `agy --input-format stream-json` defers session initialization until the first `{"event":"user"}` NDJSON line arrives, so Turn 1 still pays the 4.4-8.9 s `init` cost without spending warmup tokens. Keeping the worker warm across turns (`IDLE_UNLOAD_SEC = 2700`) and preventing 3.5 s clarification timeouts from killing it matters more than spawning early.

## 5. Local subsystem latency & footprint (`2026-12-20`)

Measured on Windows 11, Python 3.13.3, 1 live `language_server.exe` hub, 117 `hub_*.json` files, 61.4 MB `conversation_summaries.db` (1,475 conversation summaries, 905 FTS5 chunks):

| Operation | Runs | p50 | p95 | Max | Notes |
|---|---:|---:|---:|---:|---|
| `get_user_idle_seconds` | 100 | 0.001 ms | 0.005 ms | 0.039 ms | Win32 `GetLastInputInfo` |
| `_classify_jules_message` (6 msgs) | 500 | 0.027 ms | 0.029 ms | 0.140 ms | ~4.5 us/message |
| `_parse_numbered_question_answers` | 500 | 0.029 ms | 0.033 ms | 0.123 ms | 3-question shorthand |
| `is_ignored_or_daemon_command` (8 cmds) | 200 | 0.061 ms | 0.123 ms | 0.181 ms | ~7.6 us/command |
| `_split_html_chunks` (14.7 KB -> 4 chunks) | 100 | 0.173 ms | 0.266 ms | 0.810 ms | Tag-safe HTML chunking |
| `list_projects` | 20 | 4.98 ms | 8.39 ms | 8.39 ms | Local project registry |
| `get_process_tree` | 15 | 9.01 ms | 10.20 ms | 10.20 ms | Win32 Toolhelp snapshot |
| `discover_live_hubs` | 15 | 17.06 ms | 25.88 ms | 25.88 ms | Scans newest 12 of 117 files |
| `search_transcripts_rag` | 10 | 60.40 ms | 95.80 ms | 95.80 ms | Read-only SQLite FTS5 BM25 |
| `get_projected_account_pool` | 10 | 103.54 ms | 131.36 ms | 131.36 ms | Quota & reset projections |
| `build_compact_jules_context` (cold) | 1 | 384.99 ms | - | 384.99 ms | Single cold sample |
| `build_compact_jules_context` (warm) | 8 | 120.51 ms | 152.61 ms | 152.61 ms | Snapshot cache hit |

Footprint and offline self-test runtimes:
- Imported sidecar RSS (`sleep_guard` + `telegram_bridge`): **35.5 MB** (peak **35.5 MB**)
- Cold import (`sleep_guard`): **635.8 ms**
- Offline suites (405 `assert` statements total, all PASS): `jules_worker.py` **1.55 s** (23 asserts), `sleep_guard.py` **1.43 s** (24 asserts), `telemetry_reader.py` **2.82 s** (77 asserts), `telegram_bridge.py self-test` **7.21 s** (226 asserts), `tests/test_config_and_actions.py` **1.71 s** (55 asserts); **7.21 s** longest single suite
