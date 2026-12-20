#!/usr/bin/env python3
"""Self-tests for telemetry_reader modules."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from telemetry_reader import (  # noqa: E402
    _CONVS_CACHE,
    _V_INSPECT_CAPTURED,
    _V_INSPECT_STATE,
    _V_PROJECTS_OPEN,
    _V_SUBAGENTS_EMPTY,
    _V_SUBAGENTS_OPEN,
    _V_TASKS_OPEN,
    _V_TASKS_PROJ_OPEN,
    _read_last_transcript_turns,
    _read_recent_transcript_turns,
    build_compact_jules_context,
    build_model_catalog,
    detect_context_events,
    detect_native_waiting_prompts,
    detect_stalled_running_sessions,
    effort_bar_pct,
    format_chats_metrics_text,
    format_count,
    format_ctx_line,
    format_eff_line,
    format_git_diff_html,
    format_inspect_html,
    format_projects_html,
    format_quota_pool_html,
    format_quota_pool_text,
    format_search_html,
    format_session_bars_html,
    format_subagents_html,
    format_tasks_html,
    get_active_account_name,
    get_active_quota_floor,
    get_projected_account_pool,
    get_recent_chat_metrics,
    inspect_active_session_tasks,
    list_projects,
    resolve_model_selection,
)


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        t_dir = Path(tmp)
        now_ms = 2_000_000_000_000
        (t_dir / "accounts.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "activeEmail": "a@example.com",
                    "accounts": [
                        {
                            "email": "a@example.com",
                            "name": "alpha",
                            "tier": "Google AI Pro",
                            "savedAtMs": now_ms - 10_000,
                            "groups": [
                                {
                                    "id": "g",
                                    "displayName": "Gemini Models",
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"id": "5h", "window": "5h", "remainingPct": 20, "resetAtMs": now_ms + 3600_000},
                                        {"id": "weekly", "window": "weekly", "remainingPct": 18, "resetAtMs": now_ms + 86400_000},
                                    ],
                                }
                            ],
                        },
                        {
                            "email": "b@example.com",
                            "name": "beta",
                            "tier": "Google AI Pro",
                            "savedAtMs": now_ms - 500_000,
                            "groups": [
                                {
                                    "id": "g",
                                    "displayName": "Gemini Models",
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"id": "5h", "window": "5h", "remainingPct": 40, "resetAtMs": now_ms - 1000},
                                        {"id": "weekly", "window": "weekly", "remainingPct": 90, "resetAtMs": now_ms + 86400_000},
                                    ],
                                }
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        (t_dir / "chat-metrics.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "chats": [
                        {
                            "conversationId": "11112222-3333-4444-5555-666677778888",
                            "model": "gemini-4-hydrogen-medium",
                            "savedAtMs": now_ms,
                            "speed": {"latestTps": 65.4},
                            "cache": {"hitRate": 0.91},
                            "context": {"usedFraction": 0.42, "usedTokens": 215000, "maxTokens": 512000},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        pool = get_projected_account_pool(telemetry_dir=t_dir, now_ms=now_ms)
        assert pool["activeAccount"] == "alpha"
        beta = next(x for x in pool["items"] if x["name"] == "beta")
        # Elapsed 5h timer on logged-out beta projects back to 100%.
        assert beta["pct5h"] == 100
        # Raw email never leaks into formatted text.
        txt = format_quota_pool_text(pool, now_ms=now_ms)
        assert "@example.com" not in txt
        assert "Best backup right now: beta" in txt
        html_txt = format_quota_pool_html(pool, now_ms=now_ms)
        assert "(LOW)" in html_txt and "(HIGH)" in html_txt and "<b>alpha</b>" in html_txt and "<b>beta</b>" in html_txt
        assert "1h left" in html_txt and "1d left" in html_txt and "» Best swap · <b>beta</b> (Pro) (HIGH)" in html_txt
        assert format_ctx_line(42) == "ctx  42% [████░░░░░░] LOW"
        for bad_emo in ("🟢", "🟡", "🔴"):
            assert bad_emo not in html_txt

        # Plan differentiation: Starter (weekly-only free tier) vs Pro · Trial vs Pro (+3P).
        p_dir = t_dir / "plans"
        p_dir.mkdir(exist_ok=True)
        (p_dir / "accounts.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "activeEmail": "trial@example.com",
                    "accounts": [
                        {
                            "email": "trial@example.com",
                            "name": "crift",
                            "tier": "Google AI Pro · Trial",
                            "savedAtMs": now_ms - 5_000,
                            "groups": [
                                {
                                    "id": "gemini-5h",
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"id": "gemini-5h", "window": "5h", "remainingPct": 98, "resetAtMs": now_ms + 3600_000},
                                        {"id": "gemini-weekly", "window": "weekly", "remainingPct": 3, "resetAtMs": now_ms + 86400_000},
                                    ],
                                }
                            ],
                        },
                        {
                            "email": "starter@example.com",
                            "name": "lumen",
                            "tier": "Antigravity Starter Quota",
                            "savedAtMs": now_ms - 5_000,
                            "groups": [
                                {
                                    "id": "gemini-weekly",
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"id": "gemini-weekly", "window": "weekly", "remainingPct": 100, "resetAtMs": now_ms + 4 * 86400_000},
                                    ],
                                }
                            ],
                        },
                        {
                            "email": "pro@example.com",
                            "name": "vendetta",
                            "tier": "Google AI Pro",
                            "savedAtMs": now_ms - 5_000,
                            "groups": [
                                {
                                    "id": "gemini-5h",
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"id": "gemini-5h", "window": "5h", "remainingPct": 100, "resetAtMs": now_ms - 1000},
                                        {"id": "gemini-weekly", "window": "weekly", "remainingPct": 48, "resetAtMs": now_ms + 3 * 86400_000},
                                    ],
                                },
                                {
                                    "id": "3p-5h",
                                    "displayName": "3P Models",
                                    "shortLabel": "3P",
                                    "buckets": [
                                        {"id": "3p-5h", "window": "5h", "remainingPct": 100, "resetAtMs": None},
                                        {"id": "3p-weekly", "window": "weekly", "remainingPct": 99, "resetAtMs": now_ms + 4 * 86400_000},
                                    ],
                                },
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        p_pool = get_projected_account_pool(telemetry_dir=p_dir, now_ms=now_ms)
        lumen = next(x for x in p_pool["items"] if x["name"] == "lumen")
        vendetta = next(x for x in p_pool["items"] if x["name"] == "vendetta")
        assert lumen["pct5h"] is None and lumen["reset5hAtMs"] is None and lumen["has5h"] is False
        assert lumen["pctWeekly"] == 100 and lumen["plan"] == "starter"
        assert vendetta["has3p"] is True and vendetta["pct3pWeekly"] == 99
        p_html = format_quota_pool_html(p_pool, now_ms=now_ms)
        # Lumen's weekly-only block must not include a 5h line, and vendetta (Pro · +3P) must win Best swap over Starter.
        lumen_block = p_html.split("<b>lumen</b>", 1)[1].split("</pre>", 1)[0]
        assert "5h " not in lumen_block and "wk  100%" in lumen_block
        assert "» Best swap · <b>vendetta</b> (Pro · +3P) (MED)" in p_html
        p_txt = format_quota_pool_text(p_pool, now_ms=now_ms)
        assert "lumen (Starter · Free): wk 100%" in p_txt and "Best backup right now: vendetta" in p_txt

        # Context compaction & high-context detection test.
        (t_dir / "chat-metrics.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "chats": [
                        {
                            "conversationId": "11112222-3333-4444-5555-666677778888",
                            "model": "gemini-4-hydrogen-medium",
                            "savedAtMs": now_ms,
                            "speed": {"latestTps": 65.4},
                            "cache": {"hitRate": 0.91},
                            "context": {"usedFraction": 0.25, "usedTokens": 128000, "maxTokens": 512000},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        evs, updated_snaps = detect_context_events(
            t_dir,
            {"11112222-3333-4444-5555-666677778888": {"usedTokens": 420000, "usedFraction": 0.82, "savedAtMs": now_ms - 5000}},
        )
        assert len(evs) == 1 and evs[0]["type"] == "compacted" and evs[0]["prevPct"] == 82 and evs[0]["newPct"] == 25
        assert updated_snaps["11112222-3333-4444-5555-666677778888"]["usedTokens"] == 128000
        recent = get_recent_chat_metrics(telemetry_dir=t_dir, limit=2)
        assert len(recent) == 1 and recent[0]["tps"] == 65.4 and recent[0]["cacheHitPct"] == 91
        assert get_active_quota_floor(telemetry_dir=t_dir) == 18
        assert get_active_account_name(telemetry_dir=t_dir) == "alpha"

        # Projects, SQLite idle conversation title resolution, and compact Jules context.
        cfg_dir = t_dir / "cfg"
        (cfg_dir / "projects").mkdir(parents=True, exist_ok=True)
        (cfg_dir / "projects" / "proj-1.json").write_text(
            json.dumps({"id": "proj-1", "name": "DemoProj", "projectResources": {"resources": [{"gitFolder": {"folderUri": "file:///C:/work/DemoProj"}}]}}),
            encoding="utf-8",
        )
        (cfg_dir / "projects" / "sidecar-1.json").write_text(
            json.dumps({"id": "sidecar-1", "name": "skip/sidecar", "sidecar": {"sidecarId": "skip/sidecar"}}),
            encoding="utf-8",
        )
        projs = list_projects(config_dir=cfg_dir)
        assert len(projs) == 1 and projs[0]["name"] == "DemoProj"

        app_dir = t_dir / "app"
        app_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text, project_id text, workspace_uris text, status text, nesting_depth integer, last_modified_time text)"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("11112222-3333-4444-5555-666677778888", "Build Auth Flow", "proj-1", "", "CASCADE_RUN_STATUS_IDLE", 0, "2026-12-03T12:00:00Z"),
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("cli00000-1111-2222-3333-444455556666", "", "default-cli-project", '["file:///C:/app/plugin_data/developer-standards/jules_cwd"]', "CASCADE_RUN_STATUS_IDLE", 0, "2026-12-03T12:01:00Z"),
        )
        conn.commit()
        conn.close()

        evs_titled, _ = detect_context_events(
            t_dir,
            {"11112222-3333-4444-5555-666677778888": {"usedTokens": 420000, "usedFraction": 0.82, "savedAtMs": now_ms - 5000}},
            app_data_dir=app_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert evs_titled and "Build Auth Flow" in evs_titled[0]["label"]

        p_data = t_dir / "plugin_data"
        p_data.mkdir(parents=True, exist_ok=True)
        (p_data / "sleep_guard_state.json").write_text(
            json.dumps(
                {
                    "activeTimers": [
                        {
                            "convId": "11112222-3333-4444-5555-666677778888",
                            "expiresAt": int(time.time() * 1000) + 900_000,
                            "prompt": "Check smoke run",
                            "stepIdx": 5,
                        }
                    ],
                    "activeTasks": {
                        "11112222-3333-4444-5555-666677778888/task-6": {
                            "taskId": "11112222-3333-4444-5555-666677778888/task-6",
                            "convId": "11112222-3333-4444-5555-666677778888",
                            "kind": "script",
                            "label": "py -3 eval.py",
                            "stepIdx": 6,
                            "startedAtMs": int(time.time() * 1000) - 30_000,
                        }
                    },
                    "pendingCompletions": {
                        "c1": {
                            "convId": "11112222-3333",
                            "title": "Build Auth Flow",
                            "project": "DemoProj",
                            "reason": "NO_TOOL_CALL",
                            "summary": "fix",
                            "responsePreview": "All tests pass.",
                            "stoppedAtMs": now_ms,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        # Step 6 stayed RUNNING on its launch line, then completed via SYSTEM_MESSAGE step 7, so only Step 5 timer stays active.
        tx_dir = app_dir / "brain" / "11112222-3333-4444-5555-666677778888" / ".system_generated" / "logs"
        tx_dir.mkdir(parents=True, exist_ok=True)
        (tx_dir / "transcript.jsonl").write_text(
            json.dumps({"step_index": 5, "type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: 11112222-3333-4444-5555-666677778888/task-5\nTask Description: Timer: 15m"}) + "\n"
            + json.dumps({"step_index": 6, "type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: 11112222-3333-4444-5555-666677778888/task-6\nTask Description: py -3 eval.py"}) + "\n"
            + json.dumps({"step_index": 7, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": 'sender=11112222-3333-4444-5555-666677778888/task-6 content=Task id "11112222-3333-4444-5555-666677778888/task-6" finished with result: ok'}) + "\n",
            encoding="utf-8",
        )
        (p_data / "telegram_state.json").write_text(
            json.dumps({"recentAlerts": [{"type": "completion", "ts": now_ms, "text": "<b>Finished</b> Build Auth Flow"}]}),
            encoding="utf-8",
        )
        jctx = build_compact_jules_context(app_dir, p_data, telemetry_dir=t_dir, live_hubs_fn=lambda _d: [], config_dir=cfg_dir)
        assert jctx["projects"] == ["DemoProj"]
        assert jctx["recentCompletions"][0]["title"] == "Build Auth Flow"
        assert jctx["recentAlerts"][0]["type"] == "completion"
        assert len(jctx["waitingSessions"]) == 1 and jctx["waitingSessions"][0]["kind"] == "timer"
        assert jctx["waitingSessions"][0]["title"] == "Build Auth Flow"
        tasks_out = format_tasks_html(app_dir, telemetry_dir=t_dir, live_hubs_fn=lambda _d: [], config_dir=cfg_dir, plugin_data_dir=p_data)
        assert "waiting" in tasks_out and "Build Auth Flow" in tasks_out
        assert "cli00000" not in tasks_out
        for bad_emo in ("🟢", "🟡", "🔴"):
            assert bad_emo not in tasks_out

        # Nested depth-2 subagent rolls up via parent_conversation_id to depth-0 root; pnpm dev scripts are ignored.
        conn2 = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        conn2.execute("ALTER TABLE conversation_summaries ADD COLUMN parent_conversation_id text")
        conn2.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("cond1111-0000-0000-0000-000000000000", "Conductor", "proj-1", "", "CASCADE_RUN_STATUS_IDLE", 1, "2026-12-03T12:02:00Z", "11112222-3333-4444-5555-666677778888"),
        )
        conn2.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("work2222-0000-0000-0000-000000000000", "Worker M1", "proj-1", "", "CASCADE_RUN_STATUS_RUNNING", 2, "2026-12-03T12:03:00Z", "cond1111-0000-0000-0000-000000000000"),
        )
        conn2.commit()
        conn2.close()
        with (tx_dir / "transcript.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 8, "type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: 11112222-3333-4444-5555-666677778888/task-8\nTask Description: pnpm dev"}) + "\n")
        nested_snap = inspect_active_session_tasks(app_dir, plugin_data_dir=p_data, config_dir=cfg_dir)
        root_tasks = nested_snap["byConv"].get("11112222-3333-4444-5555-666677778888") or []
        assert any(t.get("kind") == "subagent" and t.get("subagentId") == "work2222" for t in root_tasks)
        assert not any(t.get("kind") == "script" and "pnpm dev" in t.get("label", "") for t in root_tasks)

        # Multi-turn transcript reader and FTS5 RAG search hydrate focusedTranscript and transcriptHits.
        with (tx_dir / "transcript_full.jsonl").open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nFix JWT refresh race condition\n</USER_REQUEST>\n\nSent through Jules"}) + "\n")
            fh.write(json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Patched token mutex in auth.py and verified 14 tests."}) + "\n")
            fh.write(json.dumps({"step_index": 3, "type": "USER_INPUT", "content": "check vllm cutlass smoke run"}) + "\n")
            fh.write(json.dumps({"step_index": 4, "type": "PLANNER_RESPONSE", "content": "vLLM failed with missing cutlass module on T4."}) + "\n")

        turns = _read_recent_transcript_turns(app_dir, "11112222-3333-4444-5555-666677778888", max_turns=4)
        assert len(turns) == 4 and turns[0]["role"] == "user" and "Sent through Jules" not in turns[0]["text"]
        assert turns[-1]["role"] == "assistant" and "cutlass" in turns[-1]["text"]

        # Multi-part assistant replies separated by SYSTEM_MESSAGE (e.g. Stop hook verification) keep all parts up to USER_INPUT.
        mp_cid = "dddd1111-2222-3333-4444-555566667777"
        mp_logs = app_dir / "brain" / mp_cid / ".system_generated" / "logs"
        mp_logs.mkdir(parents=True, exist_ok=True)
        (mp_logs / "transcript_full.jsonl").write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "check rogue ai and fix routing"}) + "\n"
            + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "Rogue AI sprint starts at 07:00 WIB. Fixed routing."}) + "\n"
            + json.dumps({"step_index": 3, "type": "SYSTEM_MESSAGE", "content": "Stop hook blocked termination: Run verification."}) + "\n"
            + json.dumps({"step_index": 4, "type": "PLANNER_RESPONSE", "content": "All tests passed: PASS"}) + "\n",
            encoding="utf-8",
        )
        mp_u, mp_r = _read_last_transcript_turns(app_dir, mp_cid)
        assert mp_u == "check rogue ai and fix routing"
        assert "Rogue AI sprint starts at 07:00 WIB." in mp_r and "All tests passed: PASS" in mp_r

        # DB fallback resolves older projects outside top-N snapshot and keeps full latest turn (>1500 chars) after compacting file links.
        old_cid = "cccc9999-1111-2222-3333-444455556666"
        old_logs = app_dir / "brain" / old_cid / ".system_generated" / "logs"
        old_logs.mkdir(parents=True, exist_ok=True)
        long_tail = "TAIL_MARKER_SCHEDULE_DEADLINE_OK"
        long_reply = (
            "Sprint window open per [apart_agent_attribution_2026.txt](file:///c:/work/Rogue%20AI/scratch/deep/path/apart_agent_attribution_2026.txt#L624-L652). "
            + ("Schedule line item detail; " * 55)
            + long_tail
        )
        (old_logs / "transcript_full.jsonl").write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "when does it start?"}) + "\n"
            + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": long_reply}) + "\n",
            encoding="utf-8",
        )
        (cfg_dir / "projects" / "proj-rogue.json").write_text(
            json.dumps({"id": "proj-rogue", "name": "Rogue AI", "projectResources": {"resources": [{"gitFolder": {"folderUri": "file:///C:/work/Rogue%20AI"}}]}}),
            encoding="utf-8",
        )
        conn_r = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        conn_r.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (old_cid, "Rogue AI Pre-Sprint", "proj-rogue", "file:///C:/work/Rogue%20AI", "CASCADE_RUN_STATUS_IDLE", 0, "2026-12-03T10:30:00Z", ""),
        )
        conn_r.commit()
        conn_r.close()
        rogue_ctx = build_compact_jules_context(
            app_dir,
            p_data,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            query_text="tell me the latest message from rogue ai",
        )
        ft_rogue = rogue_ctx.get("focusedTranscript") or {}
        assert ft_rogue.get("id") == "cccc9999" and ft_rogue.get("project") == "Rogue AI"
        assert long_tail in ft_rogue["turns"][-1]["text"]
        assert "file:///" not in ft_rogue["turns"][-1]["text"] and "`apart_agent_attribution_2026.txt`" in ft_rogue["turns"][-1]["text"]

        conn3 = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        conn3.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("aaaa9999-0000-0000-0000-000000000000", "Zindi Baseline", "proj-1", "", "CASCADE_RUN_STATUS_IDLE", 0, "2026-12-03T11:00:00Z", ""),
        )
        conn3.execute(
            "CREATE VIRTUAL TABLE conversations_fts USING fts5("
            "conversation_id, chunk_index, chunk_first_step, chunk_last_step, last_modified_time, step_count, "
            "last_step_created_at, archived, user_step_byte_offsets, agent_step_byte_offsets, title, workspace, project, user_body, agent_body)"
        )
        conn3.execute(
            "INSERT INTO conversations_fts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aaaa9999-0000-0000-0000-000000000000", 0, 1, 10, 0, 10, 0, 0, "", "", "", "", "", "check zindi rank", "Public LB score is 0.52546 at rank 243."),
        )
        conn3.execute(
            "INSERT INTO conversations_fts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("cli00000-1111-2222-3333-444455556666", 0, 1, 2, 0, 2, 0, 0, "", "", "", "", "", "zindi", "internal cli leak"),
        )
        conn3.commit()
        conn3.close()

        rag_ctx = build_compact_jules_context(
            app_dir,
            p_data,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            query_text='explain DemoProj latest messages and what was my zindi rank? "OR" (test)',
        )
        assert rag_ctx.get("focusedTranscript", {}).get("id") == "11112222"
        assert len(rag_ctx["focusedTranscript"]["turns"]) == 4
        assert rag_ctx.get("transcriptHits") and rag_ctx["transcriptHits"][0]["id"] == "aaaa9999"
        assert all(h["id"] != "cli00000" for h in rag_ctx["transcriptHits"])
        search_html = format_search_html(app_dir, "zindi rank", config_dir=cfg_dir)
        assert "Zindi Baseline" in search_html and "0.52546" in search_html

        # Subagent listing & formatting + deep context mode + git diff check on missing dir.
        subs_html, subs_list = format_subagents_html(app_dir, config_dir=cfg_dir)
        assert "Worker M1" in subs_html and subs_list and subs_list[0]["shortId"] == "work2222"
        deep_ctx = build_compact_jules_context(
            app_dir, p_data, telemetry_dir=t_dir, live_hubs_fn=lambda _d: [], config_dir=cfg_dir, query_text="why", deep=True
        )
        assert "gitSummary" in deep_ctx
        missing_diff_html, _, _ = format_git_diff_html(app_dir, "DemoProj", config_dir=cfg_dir)
        assert "no readable local directory" in missing_diff_html

        # pendingPermissions and native waiting tool-call detection.
        sg_perm_path = p_data / "sleep_guard_state.json"
        sg_perm = json.loads(sg_perm_path.read_text(encoding="utf-8"))
        sg_perm["pendingPermissions"] = {
            "perm_1": {
                "convId": "11112222-3333-4444-5555-666677778888",
                "title": "Build Auth Flow",
                "project": "DemoProj",
                "toolName": "run_command",
                "summary": "run_command: git branch -D old-feat",
                "createdAtMs": now_ms - 180_000,
            }
        }
        sg_perm_path.write_text(json.dumps(sg_perm), encoding="utf-8")
        perm_snap = inspect_active_session_tasks(app_dir, plugin_data_dir=p_data, config_dir=cfg_dir, now_ms=now_ms)
        assert len(perm_snap["permissions"]) == 1 and "git branch -D" in perm_snap["permissions"][0]["label"]

        # Native WAITING/tool_call stall detected when no hook pendingPermissions/active tasks exist.
        sg_perm["pendingPermissions"] = {}
        sg_perm_path.write_text(json.dumps(sg_perm), encoding="utf-8")
        native_cid = "bbbb1111-2222-3333-4444-555566667777"
        conn4 = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        conn4.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (native_cid, "Native Wait Test", "proj-1", "", "CASCADE_RUN_STATUS_RUNNING", 0, "2026-12-03T12:00:00Z", ""),
        )
        conn4.commit()
        conn4.close()
        _CONVS_CACHE.clear()
        ntx_dir = app_dir / "brain" / native_cid / ".system_generated" / "logs"
        ntx_dir.mkdir(parents=True, exist_ok=True)
        old_iso = datetime.fromtimestamp((now_ms - 180_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (ntx_dir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 9,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": old_iso,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "rm -rf build/"}}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        native_waits = detect_native_waiting_prompts(
            app_dir, plugin_data_dir=p_data, wait_sec=120, now_ms=now_ms, live_hubs_fn=lambda _d: []
        )
        assert len(native_waits) == 1 and native_waits[0]["id"] == native_cid and "rm -rf build/" in native_waits[0]["summary"]

        # fastsh call_mcp_tool unwrapping + live RUNNING build threshold separation (suppressed at 180s, flagged at 360s)
        (ntx_dir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 11,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": old_iso,
                    "tool_calls": [
                        {"name": "update_steps", "args": {"steps": "[]"}},
                        {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "fastsh",
                                "ToolName": "run",
                                "Arguments": json.dumps({"cmd": "cargo build --release"}),
                            },
                        },
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        running_traj = {
            "steps": [
                {
                    "status": "CORTEX_STEP_STATUS_RUNNING",
                    "metadata": {"toolCall": {"name": "call_mcp_tool"}},
                }
            ]
        }
        assert (
            detect_native_waiting_prompts(
                app_dir,
                plugin_data_dir=p_data,
                wait_sec=120,
                long_run_sec=300,
                now_ms=now_ms,
                live_hubs_fn=lambda _d: [],
                live_traj_fn=lambda _cid: running_traj,
            )
            == []
        )
        old_run_iso = datetime.fromtimestamp((now_ms - 360_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (ntx_dir / "transcript.jsonl").write_text(
            (ntx_dir / "transcript.jsonl").read_text(encoding="utf-8").replace(old_iso, old_run_iso),
            encoding="utf-8",
        )
        long_runs = detect_native_waiting_prompts(
            app_dir,
            plugin_data_dir=p_data,
            wait_sec=120,
            long_run_sec=300,
            now_ms=now_ms,
            live_hubs_fn=lambda _d: [],
            live_traj_fn=lambda _cid: running_traj,
        )
        assert len(long_runs) == 1 and long_runs[0]["kind"] == "running" and "cargo build --release" in long_runs[0]["summary"]
        old_stall_iso = datetime.fromtimestamp((now_ms - 1_200_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (ntx_dir / "transcript.jsonl").write_text(
            (ntx_dir / "transcript.jsonl").read_text(encoding="utf-8").replace(old_run_iso, old_stall_iso),
            encoding="utf-8",
        )
        stalled_list = detect_stalled_running_sessions(app_dir, plugin_data_dir=p_data, stale_sec=900, now_ms=now_ms, live_hubs_fn=lambda _d: [])
        assert len(stalled_list) == 1 and "cargo build --release" in stalled_list[0]["lastCmd"]

        # Daemon commands (e.g. `rtk npm run app` or recorded `daemonCommands`) & >6h stale scripts allow sleep.
        daemon_cid = "cccc9999-2222-3333-4444-555566667777"
        conn5 = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        conn5.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (daemon_cid, "Noether PKM App", "proj-1", "", "CASCADE_RUN_STATUS_IDLE", 0, "2026-12-15T22:00:00Z", ""),
        )
        conn5.commit()
        conn5.close()
        dtx_dir = app_dir / "brain" / daemon_cid / ".system_generated" / "logs"
        dtx_dir.mkdir(parents=True, exist_ok=True)
        recent_iso = datetime.fromtimestamp((now_ms - 60_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_iso = datetime.fromtimestamp((now_ms - 7 * 3600_000) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        (dtx_dir / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 21,
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "created_at": recent_iso,
                    "content": 'Tool is running as a background task with task id: cccc9999/task-21.\nTask Description: rtk npm run app\n',
                }
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 22,
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "created_at": recent_iso,
                    "content": 'Tool is running as a background task with task id: cccc9999/task-22.\nTask Description: rtk python my_custom_server.py\n',
                }
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 23,
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "created_at": stale_iso,
                    "content": 'Tool is running as a background task with task id: cccc9999/task-23.\nTask Description: cargo test --workspace\n',
                }
            )
            + "\n",
            encoding="utf-8",
        )
        sg_perm["daemonCommands"] = [{"cmd": "rtk python my_custom_server.py", "ts": now_ms - 60_000}]
        sg_perm_path.write_text(json.dumps(sg_perm), encoding="utf-8")
        daemon_tasks = inspect_active_session_tasks(app_dir, plugin_data_dir=p_data, config_dir=cfg_dir, now_ms=now_ms)
        assert not [s for s in daemon_tasks["scripts"] if s["convId"] == daemon_cid], daemon_tasks["scripts"]

        # Count formatting and telemetry report variations (10+ variants, zero em dashes).
        assert format_count(1, "active turn") == "1 active turn"
        assert format_count(3, "active turn") == "3 active turns"
        assert format_count(2, "local compute process", "local compute processes") == "2 local compute processes"
        tr_tables = (
            _V_SUBAGENTS_EMPTY, _V_SUBAGENTS_OPEN, _V_PROJECTS_OPEN,
            _V_TASKS_OPEN, _V_TASKS_PROJ_OPEN, _V_INSPECT_CAPTURED,
            *_V_INSPECT_STATE.values(),
        )
        for tbl in tr_tables:
            assert len(tbl) >= 10
            assert all("\u2014" not in s for s in tbl)

        # Model catalog, effort scaling per model selection, and eff bar rendering.
        assert format_eff_line("Gemini 4 Carbon (Low)") == "eff  30% [███░░░░░░░] LOW"
        assert format_eff_line("Gemini 4 Carbon (Medium)") == "eff  70% [███████░░░] MED"
        assert format_eff_line("Gemini 4 Carbon (High)") == "eff 100% [██████████] HIGH"
        assert format_eff_line("Gemini 4 Hydrogen (Low)") == "eff  30% [███░░░░░░░] LOW"
        assert format_eff_line("Gemini 4 Hydrogen (Medium)") == "eff  50% [█████░░░░░] MED"
        assert format_eff_line("Gemini 4 Hydrogen (High)") == "eff  80% [████████░░] HIGH"
        assert format_eff_line("Gemini 4 Hydrogen (XHigh)") == "eff 100% [██████████] XHIGH"
        assert format_eff_line("Orchestrator (Neon)") == "eff 100% [██████████] XHIGH · fixed"
        assert format_eff_line("Orchestrator (Carbon)") == "eff 100% [██████████] HIGH · fixed"

        # 5-tier model with max from live GetCascadeModelConfigData payload.
        cat_5 = build_model_catalog(
            {
                "groupedModels": {
                    "claude-opus-5-5": {
                        "displayName": "Claude Opus 5.5",
                        "supportedThinkingLevels": [
                            {"thinkingSuffix": "low"},
                            {"thinkingSuffix": "medium"},
                            {"thinkingSuffix": "high"},
                            {"thinkingSuffix": "xhigh"},
                            {"thinkingSuffix": "max"},
                        ],
                    }
                },
                "clientModelConfigs": [
                    {
                        "label": "Claude Opus 5.5 (Max)",
                        "modelId": "claude-opus-5-5-max",
                        "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M499"},
                    },
                    {
                        "label": "Claude Opus 5.5 (XHigh)",
                        "modelId": "claude-opus-5-5-xhigh",
                        "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M498"},
                    },
                ],
            }
        )
        assert effort_bar_pct("low", ["low", "medium", "high", "xhigh", "max"]) == 20
        assert effort_bar_pct("high", ["low", "medium", "high", "xhigh", "max"]) == 60
        assert format_eff_line("claude-opus-5-5-max", catalog=cat_5) == "eff 100% [██████████] MAX"
        assert format_eff_line("claude-opus-5-5-xhigh", catalog=cat_5) == "eff  80% [████████░░] XHIGH"

        sel_err_1, err_1 = resolve_model_selection("carbon", raw_effort="xhigh")
        assert sel_err_1 is None and err_1 and "low, medium, high" in err_1
        sel_err_2, err_2 = resolve_model_selection("orchestrator", raw_effort="low")
        assert sel_err_2 is None and err_2 and "fixed effort" in err_2
        sel_clamp, err_clamp = resolve_model_selection("carbon", current_effort="xhigh")
        assert err_clamp is None and sel_clamp and sel_clamp["modelId"] == "gemini-4-carbon-high"

        bars_combined = format_session_bars_html(42, "Gemini 4 Hydrogen (High)")
        assert "ctx  42% [████░░░░░░] LOW" in bars_combined
        assert "eff  80% [████████░░] HIGH · Hydrogen" in bars_combined

        chats_html = format_chats_metrics_text(app_dir, telemetry_dir=t_dir, live_hubs_fn=lambda _d: [], plugin_data_dir=p_data)
        assert "eff  50% [█████░░░░░] MED · Hydrogen" in chats_html
        insp_html = format_inspect_html(app_dir, "11112222", telemetry_dir=t_dir, live_hubs_fn=lambda _d: [], config_dir=cfg_dir, plugin_data_dir=p_data)
        assert "eff  50% [█████░░░░░] MED · Hydrogen" in insp_html

    print("telemetry_reader.py self-test: PASS")
    return 0

if __name__ == "__main__":
    raise SystemExit(run_self_test())
