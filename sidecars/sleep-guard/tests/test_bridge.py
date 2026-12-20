#!/usr/bin/env python3
"""Self-tests for telegram_bridge and its modular subsystems."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from telegram_bridge import (  # noqa: E402
    _STATE_LOCK,
    _V_ACKS,
    _V_ACTION_ANNOTATE,
    _V_ACTION_CANCEL,
    _V_ACTION_NEW,
    _V_ACTION_RENAME,
    _V_ACTION_SEND,
    _V_ACT_NO,
    _V_BRIEF_OPEN,
    _V_CANCEL_PROMPT,
    _V_COMPACTED,
    _V_COMP_DONE,
    _V_COMP_ERR,
    _V_COMP_WAIT_SUB,
    _V_COMP_WAIT_TASK,
    _V_DESKTOP_PERM_WAIT,
    _V_DESKTOP_WAIT_OPEN,
    _V_GREETINGS,
    _V_HIGH_CONTEXT,
    _V_LONG_RUNNING,
    _V_LOW_BATTERY,
    _V_LOW_QUOTA,
    _V_MORNING_CATCHUP,
    _V_NATIVE_WAIT,
    _V_NUDGE_ACK,
    _V_PARTIAL_SAVE,
    _V_PERM_ALLOW,
    _V_PERM_DENY,
    _V_PICK_MULTI_HEAD,
    _V_PICK_SINGLE,
    _V_QOTHER_ASK,
    _V_REMIND_FIRE,
    _V_REMIND_SET,
    _V_STALE_PROMPT,
    _V_STALLED,
    _V_WATCH_FIRE,
    _V_WATCH_SET,
    _build_cascade_items,
    _desktop_q_req_id,
    _extract_jules_action,
    _format_collected_answers,
    _format_oxford_list,
    _is_explicit_action_instruction,
    _is_meta_ops_or_session_cmd,
    _is_safe_public_url,
    _mentions_foreign_project_query,
    _parse_numbered_question_answers,
    _pick_variant,
    _run_jules_chat_with_feedback,
    _set_last_active_session,
    _should_dispatch_async,
    _smart_prose_excerpt,
    _split_html_chunks,
    atomic_write_json,
    dispatch_pending_tg_requests,
    execute_project_action,
    format_memory_prompt,
    handle_telegram_update,
    load_jules_memory,
    load_telegram_state,
    markdown_to_telegram_html,
    process_pending_notifications,
    read_json_safe,
    safe_child_path,
    save_jules_memory,
    save_telegram_state,
)
from voice_variants import SCAN_GLYPHS_BY_TABLE  # noqa: E402


def assert_glyph_and_variation_contracts() -> None:
    """Verify every non-chat variation table has >= 10 entries, zero em dashes, and column-0 scan glyphs."""
    for t_name, (glyph, tbl) in SCAN_GLYPHS_BY_TABLE.items():
        assert len(tbl) >= 10, f"{t_name} has fewer than 10 variants"
        for item in tbl:
            assert "\u2014" not in item, f"{t_name} contains an em dash: {item!r}"
            assert item.startswith(f"{glyph} "), f"{t_name} item missing leading {glyph!r}: {item!r}"


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        plugin_dir = Path(tmp) / "plugin_data"
        app_dir = Path(tmp) / "app_data"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        app_dir.mkdir(parents=True, exist_ok=True)

        # 1. Path containment checks.
        assert safe_child_path(plugin_dir / "tg_requests", "req_123") is not None
        assert safe_child_path(plugin_dir / "tg_requests", "../evil") is None
        assert safe_child_path(plugin_dir / "tg_requests", "a\\b") is None

        # 2. Constant-time /start pairing rejects wrong code, accepts exact code.
        cfg = {
            "enabled": True,
            "botToken": "12345:TEST_TOKEN_DO_NOT_LOG",
            "chatId": "",
            "pairCode": "ab12cd",
            "notifyDelaySeconds": 120,
            "askWaitSeconds": 240,
            "silentOvernight": True,
        }
        state = load_telegram_state(plugin_dir)
        sent: list[tuple] = []

        def fake_send(token, chat_id, text, buttons=None, disable_notification=False):
            sent.append((chat_id, text, buttons, disable_notification))
            return {"message_id": 77}

        cfg, changed = handle_telegram_update(
            {"message": {"chat": {"id": 999}, "text": "/start wrong"}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            send_fn=fake_send,
        )
        assert not changed and cfg["chatId"] == ""

        cfg, changed = handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "text": "/start ab12cd"}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            send_fn=fake_send,
        )
        assert changed and cfg["chatId"] == "55501" and cfg["pairCode"] == ""

        # 3. Unauthorized callback ignored; authorized callback writes atomic tg_responses file.
        now_ms = int(time.time() * 1000)
        req_path = safe_child_path(plugin_dir / "tg_requests", "req_01")
        assert req_path is not None
        atomic_write_json(
            req_path,
            {
                "reqId": "req_01",
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 60_000,
                "flatOptions": ["Merge branch", "Keep iterating"],
            },
        )
        cb_msgs: list[str] = []
        handle_telegram_update(
            {"callback_query": {"id": "cb0", "data": "ans:req_01:0", "message": {"chat": {"id": 999}}}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            answer_cb_fn=lambda _id, m: cb_msgs.append(m),
        )
        assert not (plugin_dir / "tg_responses" / "req_01.json").exists()

        handle_telegram_update(
            {"callback_query": {"id": "cb1", "data": "ans:req_01:0", "message": {"chat": {"id": 55501}}}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            answer_cb_fn=lambda _id, m: cb_msgs.append(m),
        )
        resp_data = read_json_safe(plugin_dir / "tg_responses" / "req_01.json")
        assert resp_data and resp_data["answerText"] == "Merge branch"

        # 4. Delayed notification skips active desk users and notifies AFK users cleanly.
        atomic_write_json(plugin_dir / "telegram_config.json", cfg)
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {
                    "q1": {"project": "demo", "summary": "Pick deploy target", "createdAtMs": now_ms - 180_000}
                },
                "pendingCompletions": {
                    "c1": {"project": "demo", "summary": "Build API", "reason": "NO_TOOL_CALL", "stoppedAtMs": now_ms - 180_000}
                },
            },
        )
        empty_t = Path(tmp) / "empty_telemetry"
        empty_t.mkdir(parents=True, exist_ok=True)
        sent.clear()
        day_tm = time.struct_time((2026, 12, 3, 14, 0, 0, 3, 337, 0))
        # At desk (idle 5s) -> completion gets dismissed, question not alerted.
        assert (
            process_pending_notifications(
                plugin_dir,
                idle_seconds=5.0,
                now_ms=now_ms,
                local_tm=day_tm,
                send_fn=fake_send,
                app_data_dir=app_dir,
                telemetry_dir=empty_t,
            )
            == 0
        )
        # Fresh completion + AFK 180s -> sends both pending question reminder and completion notice.
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {
                    "q2": {
                        "project": "demo",
                        "subagentLabel": "Campaign Conductor",
                        "summary": "Deploy now?",
                        "createdAtMs": now_ms - 180_000,
                    }
                },
                "pendingCompletions": {
                    "c2": {"project": "demo", "summary": "Fix auth", "reason": "NO_TOOL_CALL", "stoppedAtMs": now_ms - 180_000}
                },
            },
        )
        count = process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=empty_t,
        )
        assert count == 2 and len(sent) == 2

        # 5. Zero-token /quota & /chats plus casual Jules narration and free-text reply interpretation.
        t_dir = Path(tmp) / "telemetry"
        t_dir.mkdir(parents=True, exist_ok=True)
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
                            "savedAtMs": now_ms,
                            "groups": [
                                {
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"window": "5h", "remainingPct": 75, "resetAtMs": now_ms + 3600_000},
                                        {"window": "weekly", "remainingPct": 60, "resetAtMs": now_ms + 86400_000},
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        class FakeJules:
            last_skip_reason = None

            def chat(self, text, ctx, on_delta=None):
                if callable(on_delta):
                    on_delta("Alpha pool is active ")
                    time.sleep(0.06)
                    on_delta(f"hey all chill on {ctx.get('activeAccount')}")
                return f"hey all chill on {ctx.get('activeAccount')}"

            def narrate_completion(self, details, ctx):
                return f"yo {details['project']} just wrapped!"

            def narrate_clarification(self, proj, q, opts):
                return f"hey quick question on {proj}: {q}"

            def interpret_reply(self, q, opts, text):
                return ("gotcha, merging now", "Option 1: Merge now")

            def reap_if_idle(self):
                return False

            def close(self):
                pass

        fake_jules = FakeJules()
        typing_calls: list[str] = []
        draft_calls: list[tuple] = []

        def fake_action(_t, _c, act):
            typing_calls.append(act)
            return True

        def fake_draft(_t, _c, did, txt):
            draft_calls.append((did, txt))
            return True, 200

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "text": "/quota"}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=fake_jules,
            telemetry_dir=t_dir,
        )
        assert len(sent) == 1 and "alpha" in sent[0][1]

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 42, "text": "yo jules how are accounts looking"}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=fake_jules,
            telemetry_dir=t_dir,
            action_fn=fake_action,
            draft_fn=fake_draft,
        )
        assert sent[-1][1] == "hey all chill on alpha"
        assert "typing" in typing_calls
        assert len(draft_calls) >= 1 and draft_calls[0][0] > 0

        sent.clear()
        req2 = safe_child_path(plugin_dir / "tg_requests", "req_02")
        assert req2 is not None
        atomic_write_json(
            req2,
            {
                "reqId": "req_02",
                "project": "demo",
                "questionSummary": "Merge now?",
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 60_000,
                "flatOptions": ["Merge now", "Keep open"],
                "telegramText": "Clarification: Merge now?",
                "dispatchBySidecar": True,
            },
        )
        assert dispatch_pending_tg_requests(plugin_dir, now_ms=now_ms, send_fn=fake_send, jules_worker_obj=fake_jules) == 1
        assert "hey quick question on demo" in sent[-1][1]

        sent.clear()
        req2_sub = safe_child_path(plugin_dir / "tg_requests", "req_02_sub")
        assert req2_sub is not None
        atomic_write_json(
            req2_sub,
            {
                "reqId": "req_02_sub",
                "project": "demo",
                "subagentLabel": "Campaign Conductor",
                "questionSummary": "Proceed with M2?",
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 60_000,
                "flatOptions": ["Yes", "No"],
                "telegramText": "From Campaign Conductor in demo needs your input:\nProceed with M2?",
                "dispatchBySidecar": True,
            },
        )
        assert dispatch_pending_tg_requests(plugin_dir, now_ms=now_ms, send_fn=fake_send, jules_worker_obj=fake_jules) == 1
        assert "From Campaign Conductor:" in sent[-1][1]
        req2_sub.unlink(missing_ok=True)

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "text": "yeah just merge it"}},
            cfg,
            state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=fake_jules,
            telemetry_dir=t_dir,
        )
        resp2 = read_json_safe(plugin_dir / "tg_responses" / "req_02.json")
        assert resp2 and resp2["answerText"] == "Option 1: Merge now" and sent[-1][1] == "gotcha, merging now"

        # 6. Markdown -> Telegram HTML conversion (fenced code blocks, inline code, links, nested bullets, quotes) + HTML chunk splitter.
        md_sample = (
            "### Report\n"
            "Status **ok** for [sleep_guard.py](file:///C:/Users/demo/sleep_guard.py) and [Docs](https://example.com/a_b):\n"
            "* First item with `foo_bar`\n"
            "  - Nested sub-item\n"
            "- Second item with <angle> & ampersand\n"
            "---\n"
            "> Quoted alert line\n"
            "```python\n"
            "print('a < b & c')\n"
            "```"
        )
        converted = markdown_to_telegram_html(md_sample)
        assert "<b>Report</b>" in converted
        assert "<code>sleep_guard.py</code>" in converted and "file:///" not in converted
        assert '<a href="https://example.com/a_b">Docs</a>' in converted
        assert "\u2022 First item with <code>foo_bar</code>" in converted
        assert "\u2003\u25e6 Nested sub-item" in converted
        assert "&lt;angle&gt; &amp; ampersand" in converted
        assert "<blockquote>Quoted alert line</blockquote>" in converted
        assert '<pre><code class="language-python">print(\'a &lt; b &amp; c\')</code></pre>' in converted
        assert "* First" not in converted

        long_html = "<pre><code>" + ("line_of_code();\n" * 400) + "</code></pre>"
        chunks = _split_html_chunks(long_html, max_len=1500)
        assert len(chunks) >= 3
        assert all(len(ch) <= 1550 for ch in chunks)
        assert chunks[0].endswith("</code></pre>") and chunks[1].startswith("<pre><code>")

        # 7. QoL compaction detection fires notification and /brief renders it cleanly.
        (t_dir / "chat-metrics.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "chats": [
                        {
                            "conversationId": "c999",
                            "savedAtMs": now_ms,
                            "context": {"usedTokens": 110_000, "maxTokens": 512_000, "usedFraction": 0.21},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        state["ctxSnapshots"] = {"c999": {"usedTokens": 420_000, "usedFraction": 0.82, "savedAtMs": now_ms - 5000}}
        save_telegram_state(plugin_dir, state, now_ms)
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=120.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
        )
        assert any(
            "c999" in s[1] and "82%" in s[1] and "21%" in s[1] and "LOW" in s[1] and "[██░░░░░░░░]" in s[1]
            for s in sent
        )
        for bad_emo in ("🟢", "🟡", "🔴"):
            assert bad_emo not in sent[-1][1]

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "text": "/brief"}},
            cfg,
            load_telegram_state(plugin_dir),
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=fake_jules,
            telemetry_dir=t_dir,
        )
        assert any("compacted" in s[1] and "1h left" in s[1] and "[████████░░]" in s[1] for s in sent)

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "text": "/status"}},
            cfg,
            load_telegram_state(plugin_dir),
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert any("› Quota · <b>alpha</b> (HIGH)" in s[1] and "1h left" in s[1] and "1d left" in s[1] and "[████████░░]" in s[1] for s in sent)

        # 8. Completion notice uses structured header + full translated Markdown output and records messageToMeta; swipe-reply passes replyToSession.
        long_output = (
            "### Summary\n"
            "Updated [hook_runner.mjs](file:///C:/repo/hook_runner.mjs) cleanly.\n\n"
            "- Verified `node --test`\n"
            "  - Nested detail `x_y`\n\n"
            + ("More verified output line.\n" * 20)
        )
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {},
                "pendingCompletions": {
                    "abcd1234-5555-6666-7777-888899990000": {
                        "convId": "abcd1234-5555-6666-7777-888899990000",
                        "title": "Dis Chem Smoke Eval",
                        "project": "dis-chem",
                        "reason": "NO_TOOL_CALL",
                        "summary": "continue",
                        "responsePreview": long_output,
                        "stoppedAtMs": now_ms - 180_000,
                    }
                },
            },
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        comp_msg = sent[-1][1]
        assert comp_msg.startswith("✓") and "Dis Chem Smoke Eval" in comp_msg and "dis-chem" in comp_msg and "waiting on subagents" not in comp_msg
        assert "<code>abcd1234</code>" in comp_msg
        assert "<b>alpha</b> (HIGH)" in comp_msg
        assert "5h   75% [████████░░] 1h left" in comp_msg and "wk   60% [██████░░░░] 1d left" in comp_msg
        for bad_emo in ("🟢", "🟡", "🔴"):
            assert bad_emo not in comp_msg
        assert "<b>Summary</b>" in comp_msg and "<code>hook_runner.mjs</code>" in comp_msg
        assert "file:///" not in comp_msg and "NO_TOOL_CALL" not in comp_msg
        assert "More verified output line." in comp_msg
        loaded_after_comp = load_telegram_state(plugin_dir)
        assert any(a.get("type") == "completion" and "Dis Chem Smoke Eval" in a.get("text", "") for a in loaded_after_comp["recentAlerts"])
        assert loaded_after_comp["messageToMeta"].get("77", {}).get("convId") == "abcd1234-5555-6666-7777-888899990000"

        # Pending clarification req_03 should NOT be hijacked by "whats that for?" or swipe-reply to message 77; replyToSession is populated.
        req3 = safe_child_path(plugin_dir / "tg_requests", "req_03")
        assert req3 is not None
        atomic_write_json(
            req3,
            {
                "reqId": "req_03",
                "project": "dis-chem",
                "questionSummary": "Continue run?",
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 60_000,
                "flatOptions": ["Yes", "No"],
            },
        )
        seen_replies: list[tuple] = []

        class ActionJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                seen_replies.append((reply_to_text, reply_to_meta))
                return 'Dis Chem Smoke Eval (abcd1234) finished.\n[[ACTION:{"type":"new","target":"dis-chem","text":"check logs"}]]'

        cfg_dir = Path(tmp) / "cfg"
        (cfg_dir / "projects").mkdir(parents=True, exist_ok=True)
        (cfg_dir / "projects" / "p-dischem.json").write_text(
            json.dumps({"id": "p-dischem", "name": "dis-chem", "projectResources": {"resources": [{"gitFolder": {"folderUri": "file:///C:/work/dis-chem"}}]}}),
            encoding="utf-8",
        )
        import sqlite3 as _sq
        _c = _sq.connect(str(app_dir / "conversation_summaries.db"))
        _c.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id text PRIMARY KEY, title text, project_id text, workspace_uris text, status text, nesting_depth integer, last_modified_time text)")
        _c.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)", ("abcd1234-5555-6666-7777-888899990000", "Dis Chem Smoke Eval", "p-dischem", "", "CASCADE_RUN_STATUS_IDLE", 0, "2026-12-03T12:00:00Z"))
        _c.commit()
        _c.close()

        rpc_calls: list[tuple] = []

        def fake_rpc(svc, method, body):
            rpc_calls.append((svc, method, body))
            return {"conversation": {"id": "new998877-0000"}}, None

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 88, "text": "yo jules, whats that for?", "reply_to_message": {"message_id": 77, "text": "Your task just finished!"}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=ActionJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert not (plugin_dir / "tg_responses" / "req_03.json").exists()
        assert seen_replies[0][0] == "Your task just finished!"
        assert seen_replies[0][1] and seen_replies[0][1]["convId"] == "abcd1234-5555-6666-7777-888899990000"
        assert "[[ACTION:" not in sent[-1][1]
        assert sent[-1][2] and sent[-1][2][0][0]["callback_data"].startswith("act:")
        act_cb = sent[-1][2][0][0]["callback_data"]

        # Confirm button executes CreateConversation cleanly.
        handle_telegram_update(
            {"callback_query": {"id": "cb_act", "data": act_cb, "message": {"chat": {"id": 55501}, "message_id": 90}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _id, m: cb_msgs.append(m),
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert any(m == "CreateConversation" and b.get("projectId") == "p-dischem" for _, m, b in rpc_calls)

        # Deterministic /projects, /tasks, /inspect, /send, /archive commands work.
        sent.clear()
        for cmd in ["/projects", "/tasks dis-chem", "/inspect abcd1234", "/send abcd1234 check results", "/archive abcd1234"]:
            handle_telegram_update(
                {"message": {"chat": {"id": 55501}, "text": cmd}},
                cfg,
                state,
                plugin_dir,
                app_dir,
                now_ms=now_ms,
                send_fn=fake_send,
                telemetry_dir=t_dir,
                live_hubs_fn=lambda _d: [],
                config_dir=cfg_dir,
                hub_rpc_fn=fake_rpc,
            )
        assert len(sent) == 5
        assert any(m == "SendUserCascadeMessage" and b.get("cascadeId") == "abcd1234-5555-6666-7777-888899990000" for _, m, b in rpc_calls)
        assert any(m == "UpdateConversation" and b.get("annotations", {}).get("archived") is True for _, m, b in rpc_calls)

        # 9. Waiting / timer session emits checkpoint headline instead of "Your task just finished!" and shows in /runs.
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [
                    {
                        "convId": "abcd1234-5555-6666-7777-888899990000",
                        "expiresAt": now_ms + 900_000,
                        "prompt": "Check smoke status",
                    }
                ],
                "pendingQuestions": {},
                "pendingCompletions": {
                    "abcd1234-5555-6666-7777-888899990000": {
                        "convId": "abcd1234-5555-6666-7777-888899990000",
                        "title": "Dis Chem Smoke Eval",
                        "project": "dis-chem",
                        "reason": "NO_TOOL_CALL",
                        "fullyIdle": False,
                        "summary": "wait",
                        "responsePreview": "Queued for GPU allocation.",
                        "stoppedAtMs": now_ms - 120_000,
                    }
                },
            },
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        wait_msg = sent[-1][1]
        assert wait_msg.startswith("◈") and "Dis Chem Smoke Eval" in wait_msg and "dis-chem" in wait_msg and "is done." not in wait_msg
        assert "waiting 15m on timer" in wait_msg and "Queued for GPU allocation." in wait_msg

        # 10. Table + nested indent converter, non-blocking draft streamer, Full Output inspect button, and last_error visibility.
        md_sample = (
            "| Mode | Cost |\n"
            "| :--- | :--- |\n"
            "| Warm agent | Low |\n\n"
            "1. Top item\n"
            "   - Sub bullet `a_b`\n"
            "     - Deep item"
        )
        converted = markdown_to_telegram_html(md_sample)
        assert "|" not in converted and "<b>Warm agent</b>: Cost: Low" in converted
        assert "\u2003\u25e6 Sub bullet <code>a_b</code>" in converted and "\u2003\u2003\u21b3 Deep item" in converted

        class DigestJules(FakeJules):
            last_error = "timeout:45s"

            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                return None

            def summarize_completion_report(self, raw_output, meta=None):
                return "Finished checking hook behavior and everything is passing cleanly."

        # Simulate long completion -> uses warm summarize_completion_report + attaches Full Output button; tapping inspect returns full detail.
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {},
                "pendingCompletions": {
                    "abcd1234-5555-6666-7777-888899990000": {
                        "convId": "abcd1234-5555-6666-7777-888899990000",
                        "title": "Dis Chem Smoke Eval",
                        "project": "dis-chem",
                        "reason": "NO_TOOL_CALL",
                        "summary": "run eval",
                        "responsePreview": ("Detailed sentence with plenty of iteration context. " * 20),
                        "stoppedAtMs": now_ms - 150_000,
                    }
                },
            },
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=DigestJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert "Finished checking hook behavior" in sent[-1][1] and "passed" not in sent[-1][1] or "everything is passing cleanly" in sent[-1][1]
        full_cb_10 = sent[-1][2][0][0]["callback_data"]
        assert full_cb_10.startswith("inspect:abcd1234:")
        sent.clear()

        # Verify _DraftStreamer delivers non-blocking draft updates before final sendMessage.
        drafts_seen: list[str] = []

        class StreamJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                if callable(on_delta):
                    on_delta("Streaming draft answer...")
                    time.sleep(0.08)
                return "Final answer after draft."

        ok_s, rep_s = _run_jules_chat_with_feedback(
            StreamJules(),
            "status?",
            {},
            "123:tok",
            55501,
            95,
            fake_send,
            draft_fn=lambda _t, _c, _d, txt: (drafts_seen.append(txt), (True, 200))[1],
            min_draft_interval_sec=0.01,
        )
        assert ok_s and rep_s == "Final answer after draft." and drafts_seen
        sent.clear()
        handle_telegram_update(
            {"callback_query": {"id": "cb_insp", "data": full_cb_10, "message": {"chat": {"id": 55501}, "message_id": 91}}},
            cfg,
            load_telegram_state(plugin_dir),
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _id, m: cb_msgs.append(m),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert "Dis Chem Smoke Eval" in sent[-1][1] and "Detailed sentence with plenty of iteration context." in sent[-1][1]

        # When Jules chat returns None with last_error, fallback surfaces last_error instead of generic busy.
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 92, "text": "yo jules, why slow?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=DigestJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert "timeout:45s" in sent[-1][1]

        # 11. Explicit user directive executes `send` immediately without Confirm button; proactive suggestion on inquiry attaches quick-action button.
        (plugin_dir / "tg_requests" / "req_03.json").unlink(missing_ok=True)
        class SendActionJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                return 'Sending follow-up now.\n[[ACTION:{"type":"send","target":"abcd1234","text":"run final eval"}]]'

        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 96, "text": "yes, send it"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=SendActionJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert any(m == "SendUserCascadeMessage" and b.get("items", [{}])[0].get("text") == "run final eval\n\nSent through Jules" for _, m, b in rpc_calls)
        assert sent[-1][2] is None and "abcd1234" in sent[-1][1]

        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 97, "text": "yo jules, should I nudge abcd1234?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=SendActionJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert not rpc_calls
        assert sent[-1][2] and sent[-1][2][0][0]["text"].startswith("Send: run final eval")

        # 12. Low-quota QoL alert uses conversational phrasing + traffic-light dot + swap recommendation.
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
                            "savedAtMs": now_ms,
                            "groups": [
                                {
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"window": "5h", "remainingPct": 12, "resetAtMs": now_ms + 3600_000},
                                        {"window": "weekly", "remainingPct": 45, "resetAtMs": now_ms + 86400_000},
                                    ],
                                }
                            ],
                        },
                        {
                            "email": "b@example.com",
                            "name": "beta",
                            "tier": "Google AI Pro",
                            "savedAtMs": now_ms,
                            "groups": [
                                {
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"window": "5h", "remainingPct": 85, "resetAtMs": now_ms + 3600_000},
                                        {"window": "weekly", "remainingPct": 90, "resetAtMs": now_ms + 86400_000},
                                    ],
                                }
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert any(
            "<b>alpha</b>" in s[1]
            and "(LOW)" in s[1]
            and "5h   12% [█░░░░░░░░░] 1h left" in s[1]
            and "» Best backup · <b>beta</b> (Pro) (HIGH)" in s[1]
            and "5h   85% [████████░░] 1h left" in s[1]
            for s in sent
        )
        # Weekly-only Starter accounts omit 5h everywhere in Telegram quota views and never outrank healthy Pro backups.
        starter_pool_file = t_dir / "accounts.json"
        starter_pool_file.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "activeEmail": "free@example.com",
                    "accounts": [
                        {
                            "email": "free@example.com",
                            "name": "starter1",
                            "tier": "Antigravity Starter Quota",
                            "savedAtMs": now_ms,
                            "groups": [
                                {
                                    "shortLabel": "G",
                                    "buckets": [
                                        {"id": "gemini-weekly", "window": "weekly", "remainingPct": 100, "resetAtMs": now_ms + 4 * 86400_000}
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 99, "text": "/pool"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert any("<b>starter1</b> (Starter · Free, active)" in s[1] and "5h " not in s[1] and "wk  100%" in s[1] for s in sent)
        for bad_emo in ("🟢", "🟡", "🔴"):
            assert all(bad_emo not in s[1] for s in sent)

        # 13. Greeting and casual chat avoid telemetry dumps and respect intent routing.
        seen_ctx: list[dict | None] = []

        class IntentJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                seen_ctx.append(ctx)
                return "All chill, ready when you are."

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 98, "text": "yo jules"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=IntentJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert len(seen_ctx) == 0 and sent[-1][1] in _V_GREETINGS

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 99, "text": "yo jules, chill vibes today"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=IntentJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert len(seen_ctx) == 1 and seen_ctx[0] is None and "All chill" in sent[-1][1]

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 100, "text": "whats running?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=IntentJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert len(seen_ctx) == 2 and isinstance(seen_ctx[1], dict) and "activeAccount" in seen_ctx[1]

        # 14. Orchestrator pausing with fullyIdle=False (waiting for subagents) never says "just wrapped up".
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {},
                "pendingCompletions": {
                    "orch5678-5555-6666-7777-888899990000": {
                        "convId": "orch5678-5555-6666-7777-888899990000",
                        "title": "Orchestra Benchmark",
                        "project": "dis-chem",
                        "reason": "NO_TOOL_CALL",
                        "fullyIdle": False,
                        "summary": "run orchestra",
                        "responsePreview": "Scope locked and forwarded to Campaign Conductor. Waiting for subagent.",
                        "stoppedAtMs": now_ms - 110_000,
                    }
                },
            },
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        sub_wait_msg = sent[-1][1]
        assert sub_wait_msg.startswith("◈") and "subagent" in sub_wait_msg.lower() and "is done." not in sub_wait_msg

        # 15. Native /skill tokenization (respecting `/ skill` spaces), reply-to context inheritance, "this chat" expansion, and safe excerpt clipping.
        fake_cmds = {
            "compaction": {"name": "compaction", "type": "SLASH_COMMAND_TYPE_SKILL", "definitionPath": "C:/skills/compaction/SKILL.md"},
            "btw": {"name": "btw", "type": "SLASH_COMMAND_TYPE_SKILL", "definitionPath": "C:/skills/btw/SKILL.md"},
        }
        items_sp = _build_cascade_items("run / compaction and / btw please", slash_cmds=fake_cmds)
        assert len(items_sp) == 1 and "/ compaction and / btw please" in items_sp[0]["text"]

        rpc_calls.clear()
        sent.clear()
        # Swipe-replying to message 77 (abcd1234 in dis-chem) with `/new /compaction this chat` infers project, creates conv, and sends native skill + chat chips.
        import cascade_actions as _ca

        _prev_slash_cache = _ca._SLASH_CACHE.get("default")
        _ca._SLASH_CACHE["default"] = (time.monotonic() + 60.0, fake_cmds)
        try:
            handle_telegram_update(
                {"message": {"chat": {"id": 55501}, "message_id": 101, "text": "/new /compaction this chat", "reply_to_message": {"message_id": 77, "text": "Dis Chem Smoke Eval"}}},
                cfg,
                loaded_after_comp,
                plugin_dir,
                app_dir,
                now_ms=now_ms,
                send_fn=fake_send,
                telemetry_dir=t_dir,
                live_hubs_fn=lambda _d: [],
                config_dir=cfg_dir,
                hub_rpc_fn=fake_rpc,
            )
        finally:
            if _prev_slash_cache is None:
                _ca._SLASH_CACHE.pop("default", None)
            else:
                _ca._SLASH_CACHE["default"] = _prev_slash_cache
        create_new = [b for _, m, b in rpc_calls if m == "CreateConversation"]
        send_new = [b for _, m, b in rpc_calls if m == "SendUserCascadeMessage"]
        assert create_new and create_new[-1].get("projectId") == "p-dischem" and "prompt" not in create_new[-1]
        assert send_new and send_new[-1].get("cascadeId") == "new998877-0000"
        sent_items = send_new[-1].get("items") or []
        assert any((it.get("item") or {}).get("slashCommand", {}).get("info", {}).get("name") == "compaction" for it in sent_items)
        assert any("abcd1234" in it.get("text", "") for it in sent_items)
        assert any((it.get("item") or {}).get("conversation", {}).get("id") == "abcd1234-5555-6666-7777-888899990000" for it in sent_items)

        # Swipe-reply `/send keep going on this` without ID infers session abcd1234.
        rpc_calls.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 102, "text": "/send keep going with / btw", "reply_to_message": {"message_id": 77, "text": "Dis Chem Smoke Eval"}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        send_rep = [b for _, m, b in rpc_calls if m == "SendUserCascadeMessage"]
        assert send_rep and send_rep[-1].get("cascadeId") == "abcd1234-5555-6666-7777-888899990000"
        assert send_rep[-1]["items"][0]["text"].startswith("keep going with / btw")

        # _smart_prose_excerpt never leaves dangling mid-word backticks.
        broken_src = "Updated `evaluateAskQuestionGate` and `readConversationIdentity` cleanly. Plus added `narrate_clarification` propagation across files."
        clipped = _smart_prose_excerpt(broken_src, max_chars=98)
        assert clipped.count("`") % 2 == 0 and "`narra" not in clipped

        # Natural plain-English "can you make a new chat..." auto-executes via Jules ACTION tag with zero confirm button.
        class NaturalNewJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                return 'Starting a new compaction chat now.\n[[ACTION:{"type":"new","target":"this project","text":"/compaction this chat"}]]'

        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 103, "text": "can you make a new chat to /compaction this chat?", "reply_to_message": {"message_id": 77, "text": "Dis Chem Smoke Eval"}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=NaturalNewJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert any(m == "CreateConversation" and b.get("projectId") == "p-dischem" for _, m, b in rpc_calls)
        assert any(m == "SendUserCascadeMessage" and any("abcd1234" in it.get("text", "") for it in (b.get("items") or [])) for _, m, b in rpc_calls)
        assert sent[-1][2] is None and "Starting a new compaction chat" in sent[-1][1]

        # 16. Telegram-triggered turns report immediately even at-desk (idle 2s), and replying to Jules chat hydrates focusedTranscript.
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {},
                "pendingCompletions": {
                    "abcd1234-5555-6666-7777-888899990000": {
                        "convId": "abcd1234-5555-6666-7777-888899990000",
                        "title": "Dis Chem Smoke Eval",
                        "project": "dis-chem",
                        "reason": "NO_TOOL_CALL",
                        "fullyIdle": True,
                        "fromTelegram": True,
                        "summary": "Summarize the latest status",
                        "responsePreview": "M6.1+ passed 72 tests.",
                        "stoppedAtMs": now_ms - 8_000,
                    }
                },
            },
        )
        sent.clear()
        tg_notif_count = process_pending_notifications(
            plugin_dir,
            idle_seconds=2.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert tg_notif_count == 1 and any("Dis Chem Smoke Eval" in s[1] for s in sent)

        tx_abcd = app_dir / "brain" / "abcd1234-5555-6666-7777-888899990000" / ".system_generated" / "logs"
        tx_abcd.mkdir(parents=True, exist_ok=True)
        (tx_abcd / "transcript_full.jsonl").write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "run smoke eval"}) + "\n"
            + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "M6.1+ passed 72 tests and vLLM hit missing cutlass."}) + "\n",
            encoding="utf-8",
        )
        seen_rag_calls: list[tuple[dict | None, dict | None]] = []

        class RagCheckJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None):
                seen_rag_calls.append((ctx, reply_to_meta))
                return "It ran the smoke eval and hit missing cutlass."

        sent.clear()
        handle_telegram_update(
            {
                "message": {
                    "chat": {"id": 55501},
                    "message_id": 104,
                    "text": "yo jules, explain about that last chat and the latest messages",
                    "reply_to_message": {"message_id": 99999, "text": "Latest session in dis-chem is Dis Chem Smoke Eval (abcd1234), idle."},
                }
            },
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=RagCheckJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert seen_rag_calls
        rag_ctx_seen, rag_reply_meta = seen_rag_calls[-1]
        assert rag_reply_meta and "cutlass" in (rag_reply_meta.get("lastResponse") or "")
        assert rag_ctx_seen and rag_ctx_seen.get("focusedTranscript", {}).get("id") == "abcd1234"
        assert any("cutlass" in t["text"] for t in rag_ctx_seen["focusedTranscript"]["turns"])

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 105, "text": "/ask what happened in abcd1234?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=RagCheckJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert "cutlass" in sent[-1][1]

        # 17. Sticky short follow-up retains ops context; declarative complaint does NOT auto-exec; rename & --model work.
        assert _is_explicit_action_instruction("the build broke again") is False
        assert _is_explicit_action_instruction("yes, rename it") is True
        seen_ctx.clear()
        loaded_after_comp["lastOpsTurnAtMs"] = now_ms - 60_000
        loaded_after_comp["lastOpsMeta"] = {"convId": "abcd1234-5555-6666-7777-888899990000", "shortId": "abcd1234", "title": "Dis Chem Smoke Eval", "project": "dis-chem"}
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 106, "text": "yo jules, why?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=IntentJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert seen_ctx and isinstance(seen_ctx[-1], dict) and "gitSummary" in seen_ctx[-1]

        rpc_calls.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 107, "text": "/new --model pro dis-chem audit hooks"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert any(m == "CreateConversation" and b.get("model") == "gemini-4-hydrogen-high" for _, m, b in rpc_calls)

        # 18. Persistent memory (/remember, /memory, /forget) and batch actions.
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 108, "text": "/remember Always run pytest -q"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
        )
        assert "Saved memory" in sent[-1][1] and "pytest -q" in format_memory_prompt(plugin_dir)
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 109, "text": "/memory"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
        )
        assert "Always run pytest -q" in sent[-1][1]
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 110, "text": "/forget pytest"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
        )
        assert format_memory_prompt(plugin_dir) == ""

        # Verify 25-item cap refuses silent eviction + TTL expiry + scope filtering
        save_jules_memory(plugin_dir, [
            {"id": f"m{i:02d}", "text": f"rule {i}", "ts": now_ms, "pinned": (i == 0), "scope": ("alpha" if i == 1 else None)}
            for i in range(25)
        ])
        assert len(load_jules_memory(plugin_dir, now_ms=now_ms)) == 25
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 111, "text": "/remember overflow rule"}},
            cfg, loaded_after_comp, plugin_dir, app_dir, now_ms=now_ms, send_fn=fake_send,
        )
        assert "Memory cap (25 items) reached" in sent[-1][1]
        assert len(load_jules_memory(plugin_dir, now_ms=now_ms)) == 25
        scoped_prompt = format_memory_prompt(plugin_dir, project_scope="other", limit=15, now_ms=now_ms)
        assert "[m00]" in scoped_prompt and "[m01]" not in scoped_prompt
        save_jules_memory(plugin_dir, [])

        clean_b, act_b = _extract_jules_action('Done.\n[[ACTIONS:[{"type":"rename","target":"abcd1234","text":"New Title"},{"type":"pin","target":"abcd1234"}]]]')
        assert clean_b == "Done." and act_b and act_b["type"] == "batch" and len(act_b["actions"]) == 2

        # 19. Sandboxed /web + two-step [[LOOKUP:{"web":...}]] + SSRF block.
        assert _is_safe_public_url("http://127.0.0.1:8080") is False
        assert _is_safe_public_url("http://169.254.169.254/latest") is False
        assert _is_safe_public_url("file:///C:/etc/passwd") is False

        class LookupJules(FakeJules):
            def __init__(self):
                self.calls = 0

            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None, memory_text=""):
                self.calls += 1
                if self.calls == 1:
                    return '[[LOOKUP:{"web":"python 3.13 release"}]]'
                assert ctx and ctx.get("webSnippets")
                return "Python 3.13 shipped free-threaded mode (docs.python.org)."

        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 111, "text": "/ask what is new in python 3.13?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=LookupJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            web_lookup_fn=lambda q: [{"title": "Python 3.13", "url": "https://docs.python.org/3.13/", "snippet": "Free-threaded build"}],
        )
        assert "docs.python.org" in sent[-1][1]

        # 20. /remind and morning catch-up digest + /subagents.
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 112, "text": "/remind 10m check GPU job"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
        )
        assert any(r.get("text") == "check GPU job" for r in loaded_after_comp.get("userReminders") or [])
        loaded_after_comp["userReminders"][-1]["dueAtMs"] = now_ms - 1000
        loaded_after_comp["overnightQueue"] = [{"kind": "done", "shortId": "abcd1234", "project": "dis-chem", "title": "Night Run", "summary": "All green", "ts": now_ms - 60_000}]
        save_telegram_state(plugin_dir, loaded_after_comp, now_ms)
        atomic_write_json(plugin_dir / "sleep_guard_state.json", {"activeTurns": {}, "daemonCommands": [], "activeTimers": [], "pendingQuestions": {}, "pendingCompletions": {}})
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert any("Night Run" in s[1] and "1 overnight item" in s[1] for s in sent)
        assert any("check GPU job" in s[1] for s in sent)

        # 21. Permission tg_requests dispatch + text approval/denial + desktop pendingPermissions alert.
        perm_req = safe_child_path(plugin_dir / "tg_requests", "req_perm_1")
        assert perm_req is not None
        atomic_write_json(
            perm_req,
            {
                "reqId": "req_perm_1",
                "kind": "permission",
                "convId": "11112222-3333-4444-5555-666677778888",
                "title": "Cleanup Branches",
                "project": "DemoProj",
                "questionSummary": "run_command: git branch -D old-feat (Force delete branch)",
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 120_000,
                "flatOptions": ["Allow once", "Deny"],
                "telegramButtons": [[{"text": "Allow once", "callback_data": "ans:req_perm_1:0"}, {"text": "Deny", "callback_data": "ans:req_perm_1:1"}]],
                "telegramText": "Permission needed: git branch -D old-feat",
                "dispatchBySidecar": True,
            },
        )
        sent.clear()
        assert dispatch_pending_tg_requests(plugin_dir, now_ms=now_ms, send_fn=fake_send, jules_worker_obj=FakeJules()) == 1
        assert sent[-1][2][0][0]["text"] == "Allow once"
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 113, "text": "yes"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
        )
        perm_resp = read_json_safe(plugin_dir / "tg_responses" / "req_perm_1.json")
        assert perm_resp and perm_resp["answerText"] == "Allow once" and perm_resp["choiceIndex"] == 0

        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {},
                "pendingPermissions": {
                    "call_p_desk": {
                        "convId": "11112222-3333-4444-5555-666677778888",
                        "project": "DemoProj",
                        "summary": "edit_file: guards.mjs",
                        "createdAtMs": now_ms - 180_000,
                    }
                },
                "pendingCompletions": {},
            },
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert any("permission prompt" in s[1] and "guards.mjs" in s[1] for s in sent)

        # 22. Multi-question /rationalize dispatch keeps all questions + buttons, supports qsel/qother/qsub and numbered text shorthand.
        multi_req = safe_child_path(plugin_dir / "tg_requests", "req_multi_1")
        assert multi_req is not None
        multi_qs = [
            {"question": "Acquire data?", "options": ["(Recommended) Browser", "Manual", "Cookie"], "is_multi_select": False},
            {"question": "External audio?", "options": ["VTUAD", "Self-contained"], "is_multi_select": True},
            {"question": "LaTeX build?", "options": ["(Recommended) Tectonic", "Overleaf only"], "is_multi_select": False},
        ]
        atomic_write_json(
            multi_req,
            {
                "reqId": "req_multi_1",
                "kind": "question",
                "project": "underwater-vessel",
                "subagentLabel": "Campaign Conductor",
                "questionSummary": "Q1) Acquire data? | Q2) External audio? | Q3) LaTeX build?",
                "questions": multi_qs,
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 120_000,
                "flatOptions": [],
                "telegramButtons": [],
                "telegramText": "Fallback text",
                "dispatchBySidecar": True,
            },
        )
        sent.clear()
        assert dispatch_pending_tg_requests(plugin_dir, now_ms=now_ms, send_fn=fake_send, jules_worker_obj=FakeJules()) == 1
        sent_txt, sent_btns = sent[-1][1], sent[-1][2]
        assert "Q1. Acquire data?" in sent_txt and "Q3. LaTeX build?" in sent_txt
        assert "① ★ Browser" in sent_txt and "② Manual" in sent_txt
        assert any(any(b.get("callback_data") == "qsel:req_multi_1:0:0" for b in row) for row in sent_btns)
        assert any(any(b.get("callback_data") == "qother:req_multi_1:2" for b in row) for row in sent_btns)

        # Tap Q1 -> 2, tap Q2 -> 1 & 2 (multi-select), tap Q3 -> Other, then reply custom text for Q3 -> auto-submits!
        handle_telegram_update(
            {"callback_query": {"id": "qm1", "data": "qsel:req_multi_1:0:1", "message": {"chat": {"id": 55501}, "message_id": 401}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, _t: None,
        )
        handle_telegram_update(
            {"callback_query": {"id": "qm2", "data": "qsel:req_multi_1:1:0", "message": {"chat": {"id": 55501}, "message_id": 401}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, _t: None,
        )
        handle_telegram_update(
            {"callback_query": {"id": "qm3", "data": "qsel:req_multi_1:1:1", "message": {"chat": {"id": 55501}, "message_id": 401}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, _t: None,
        )
        handle_telegram_update(
            {"callback_query": {"id": "qm4", "data": "qother:req_multi_1:2", "message": {"chat": {"id": 55501}, "message_id": 401}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, _t: None,
        )
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 402, "text": "Use MiKTeX portable"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=FakeJules(),
        )
        multi_resp = read_json_safe(plugin_dir / "tg_responses" / "req_multi_1.json")
        assert multi_resp and "Q1: Manual" in multi_resp["answerText"]
        assert "Q2: VTUAD, Self-contained" in multi_resp["answerText"]
        assert "Q3: Use MiKTeX portable" in multi_resp["answerText"]
        assert any("Q1 ②" in s[1] and "Q2 ①②" in s[1] and "Use MiKTeX portable" in s[1] for s in sent)

        # Shorthand text reply on a fresh multi-question prompt: "1: 1, 2: 1,2, 3: 2"
        multi_req2 = safe_child_path(plugin_dir / "tg_requests", "req_multi_2")
        assert multi_req2 is not None
        atomic_write_json(
            multi_req2,
            {
                "reqId": "req_multi_2",
                "kind": "question",
                "project": "demo",
                "questions": multi_qs,
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 120_000,
            },
        )
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 403, "text": "1: 1, 2: 1,2, 3: 2"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=FakeJules(),
        )
        multi_resp2 = read_json_safe(plugin_dir / "tg_responses" / "req_multi_2.json")
        assert multi_resp2 and "Q1: (Recommended) Browser" in multi_resp2["answerText"] and "Q3: Overleaf only" in multi_resp2["answerText"]

        # 23. Action callback with slash command runs without deadlocking while _STATE_LOCK is held (run_poller_loop pattern).
        loaded_after_comp.setdefault("pendingActions", {})["act_lock_test"] = {
            "type": "send",
            "target": "abcd1234",
            "text": "/comprehend check symbols",
            "ts": now_ms,
        }
        rpc_calls: list[tuple[str, str, dict]] = []

        def _fake_rpc(svc, method, body):
            rpc_calls.append((svc, method, body))
            if method == "GetSlashCommands":
                return {"commands": []}, None
            return {"ok": True}, None

        cb_act_res: list[str] = []
        with _STATE_LOCK:
            handle_telegram_update(
                {"callback_query": {"id": "cb_act_1", "data": "act:act_lock_test:ok", "message": {"chat": {"id": 55501}, "message_id": 404}}},
                cfg,
                loaded_after_comp,
                plugin_dir,
                app_dir,
                now_ms=now_ms,
                send_fn=fake_send,
                answer_cb_fn=lambda _i, m: cb_act_res.append(m),
                telemetry_dir=t_dir,
                config_dir=cfg_dir,
                hub_rpc_fn=_fake_rpc,
            )
        assert cb_act_res and cb_act_res[-1] == "Executed"
        assert any(m == "SendUserCascadeMessage" for _, m, _ in rpc_calls)

        # 24. Auto-send with prefixes (Complaint #1) and smart Jules vs direct project forwarding (Complaint #2).
        for cmd_phrase in (
            "yo jules, just send it",
            "hey jules tell abcd1234 to run final eval",
            "jules, forward this to abcd1234",
            "just send it",
            "reply saying looks good",
            "ok cool, just send that",
        ):
            assert _is_explicit_action_instruction(cmd_phrase) is True, cmd_phrase
        for non_cmd in ("should I nudge abcd1234?", "jules, should I send this?", "the build broke again"):
            assert _is_explicit_action_instruction(non_cmd) is False, non_cmd

        # Addressing Jules with a send directive auto-executes SendUserCascadeMessage with zero Confirm button.
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 501, "text": "yo jules, just send run final eval to abcd1234"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=SendActionJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert any(m == "SendUserCascadeMessage" and b.get("cascadeId") == "abcd1234-5555-6666-7777-888899990000" for _, m, b in rpc_calls)
        assert sent[-1][2] is None and "abcd1234" in sent[-1][1]

        # Direct project message (no "yo jules", replying to completion card 707) forwards directly without calling Jules LLM!
        loaded_after_comp.setdefault("messageToMeta", {})["707"] = {
            "type": "done",
            "convId": "abcd1234-5555-6666-7777-888899990000",
            "shortId": "abcd1234",
            "title": "Dis Chem Smoke Eval",
            "project": "dis-chem",
            "ts": now_ms,
        }
        jules_calls_24: list[str] = []

        class CountingJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None, memory_text=""):
                jules_calls_24.append(text)
                return "Jules assistant reply."

        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 502, "text": "what was the exact loss on epoch 3?", "reply_to_message": {"message_id": 707, "text": "Dis Chem Smoke Eval is done."}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=CountingJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert not jules_calls_24
        assert any(m == "SendUserCascadeMessage" and b.get("cascadeId") == "abcd1234-5555-6666-7777-888899990000" for _, m, b in rpc_calls)
        assert "abcd1234" in sent[-1][1]

        # Direct project message WITHOUT swipe-reply uses lastActiveSession and forwards directly too.
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 503, "text": "also check the validation accuracy"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=CountingJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert not jules_calls_24
        assert any(m == "SendUserCascadeMessage" and b.get("cascadeId") == "abcd1234-5555-6666-7777-888899990000" for _, m, b in rpc_calls)

        # Replying to a Jules-written message (type == "jules_chat", even if linked to convId) talks back via Jules, NOT forwarded!
        loaded_after_comp.setdefault("messageToMeta", {})["777"] = {
            "type": "jules_chat",
            "convId": "abcd1234-5555-6666-7777-888899990000",
            "shortId": "abcd1234",
            "title": "Dis Chem Smoke Eval",
            "project": "dis-chem",
            "ts": now_ms,
        }
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 504, "text": "explain that simpler please", "reply_to_message": {"message_id": 777, "text": "It ran the eval."}}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=CountingJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert not rpc_calls and len(jules_calls_24) == 1 and "Jules assistant reply." in sent[-1][1]

        # Antigravity meta-ops query ("how is my quota?") without "yo jules" stays with Jules instead of waking up the project agent.
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 505, "text": "how is my quota looking?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=CountingJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert not rpc_calls and len(jules_calls_24) == 2

        # Unaddressed cross-session message fetch ("tell me the latest message from ...") and foreign-project status inquiry stay with Jules.
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 506, "text": "tell me the latest message from dis-chem"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=CountingJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert not rpc_calls and len(jules_calls_24) == 3

        (cfg_dir / "projects" / "proj-other.json").write_text(
            json.dumps({"id": "proj-other", "name": "Rogue AI", "projectResources": {"resources": [{"gitFolder": {"folderUri": "file:///C:/work/Rogue%20AI"}}]}}),
            encoding="utf-8",
        )
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 507, "text": "how is rogue ai looking?"}},
            cfg,
            loaded_after_comp,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            jules_worker_obj=CountingJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_fake_rpc,
        )
        assert not rpc_calls and len(jules_calls_24) == 4
        assert _is_meta_ops_or_session_cmd("please tell me about rogue ai's latest message")
        assert _mentions_foreign_project_query("please tell me about rogue ai's latest message", "dis-chem", config_dir=cfg_dir)

        # 25. Native image attachment passthrough across [[ACTION:...]], /send, /new, document fallback, and media-reject retry.
        img_p = plugin_dir / "tg_uploads" / "sample_diag.jpg"
        img_p.parent.mkdir(parents=True, exist_ok=True)
        img_bytes = b"\xff\xd8\xff\xe0MOCKJPEGDATA"
        img_p.write_bytes(img_bytes)
        media_img = {"kind": "photo", "filename": "screenshot.jpg", "path": str(img_p), "bytes": len(img_bytes)}
        media_calls: list[tuple[str, str, dict]] = []

        def _media_rpc(svc, method, body):
            media_calls.append((svc, method, body))
            if method == "CreateConversation":
                return {"conversation": {"id": "eeee1111-2222-3333-4444-555566667777"}}, None
            if method == "SendUserCascadeMessage":
                return {"cascadeId": body.get("cascadeId")}, None
            return {}, None

        class SendImageJules(FakeJules):
            def chat(self, text, ctx, on_delta=None, reply_to_text="", reply_to_meta=None, memory_text=""):
                assert ctx and ctx.get("attachedMedia") == media_img
                return 'Sending the image with "oh look what they said".\n[[ACTION:{"type":"send","target":"abcd1234","text":"oh look what they said"}]]'

        sent.clear()
        ok_act_img, _ = _run_jules_chat_with_feedback(
            SendImageJules(),
            'jules, can you send this image and say "oh look what they said" to dis-chem?',
            {"attachedMedia": media_img},
            "tok",
            55501,
            601,
            fake_send,
            state=loaded_after_comp,
            now_ms=now_ms,
            app_data_dir=app_dir,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_media_rpc,
        )
        assert ok_act_img
        send_img_reqs = [b for _, m, b in media_calls if m == "SendUserCascadeMessage"]
        assert len(send_img_reqs) == 1
        assert send_img_reqs[0].get("media") and send_img_reqs[0]["media"][0]["mimeType"] == "image/jpeg"
        assert base64.b64decode(send_img_reqs[0]["media"][0]["inlineData"]) == img_bytes
        assert "oh look what they said" in send_img_reqs[0]["items"][0]["text"]
        assert "abcd1234" in sent[-1][1] and "+ photo" in sent[-1][1]

        # `/new` with image creates the conversation cleanly then calls SendUserCascadeMessage with `media`.
        png_p = plugin_dir / "tg_uploads" / "board.png"
        png_p.write_bytes(b"\x89PNG\r\n\x1a\nMOCKPNG")
        media_calls.clear()
        ok_new_img, msg_new_img = execute_project_action(
            app_dir,
            "new",
            "dis-chem",
            text="",
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_media_rpc,
            attached_media={"kind": "photo", "filename": "board.png", "path": str(png_p), "bytes": 16},
        )
        assert ok_new_img and "(+ photo)" in msg_new_img
        assert [m for _, m, _ in media_calls] == ["CreateConversation", "SendUserCascadeMessage"]
        assert media_calls[1][2]["media"][0]["mimeType"] == "image/png"

        # Non-image document attaches `[Attached document: ...]` text instead of `media`.
        doc_p = plugin_dir / "tg_uploads" / "notes.txt"
        doc_p.write_text("hello notes", encoding="utf-8")
        media_calls.clear()
        ok_doc, _ = execute_project_action(
            app_dir,
            "send",
            "abcd1234",
            text="check notes",
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_media_rpc,
            attached_media={"kind": "document", "filename": "notes.txt", "path": str(doc_p), "bytes": 11},
        )
        assert ok_doc and "media" not in media_calls[0][2]
        assert "[Attached document:" in media_calls[0][2]["items"][0]["text"]

        # When hub rejects `media`, fallback retries SendUserCascadeMessage with `[Attached photo: ...]` text.
        fb_calls: list[dict] = []

        def _reject_media_rpc(svc, method, body):
            if method == "SendUserCascadeMessage":
                fb_calls.append(body)
                if "media" in body:
                    return None, "unknown field media"
                return {"cascadeId": body.get("cascadeId")}, None
            return {}, None

        ok_fb, msg_fb = execute_project_action(
            app_dir,
            "send",
            "abcd1234",
            text="look here",
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            hub_rpc_fn=_reject_media_rpc,
            attached_media=media_img,
        )
        assert ok_fb and len(fb_calls) == 2
        assert "media" in fb_calls[0] and "media" not in fb_calls[1]
        assert "[Attached photo:" in fb_calls[1]["items"][0]["text"]
        assert "+ photo" not in msg_fb

        # 26. Snapshot Full Output stays anchored to the completed turn even after a new running prompt starts,
        # dismissedKeys stops disk thrashing on idle polls, and /last without args resolves lastActiveSession.
        snap_cid = "ffff1111-2222-3333-4444-555566667777"
        snap_logs = app_dir / "brain" / snap_cid / ".system_generated" / "logs"
        snap_logs.mkdir(parents=True, exist_ok=True)
        completed_turn_body = "VERIFIED_COMPLETED_TURN_DETAIL_42: " + ("Repository audit metric passed. " * 30)
        (snap_logs / "transcript_full.jsonl").write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "audit the repo"}) + "\n"
            + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": completed_turn_body}) + "\n",
            encoding="utf-8",
        )
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {},
                "pendingCompletions": {
                    snap_cid: {
                        "convId": snap_cid,
                        "title": "Repo Audit Run",
                        "project": "Rogue AI",
                        "reason": "NO_TOOL_CALL",
                        "summary": "audit the repo",
                        "responsePreview": completed_turn_body[:1200],
                        "stoppedAtMs": now_ms + 5_000,
                        "fromTelegram": True,
                    }
                },
            },
        )
        sent.clear()
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms + 6_000,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=DigestJules(),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        comp_btn_cb = sent[-1][2][0][0]["callback_data"]
        assert comp_btn_cb.startswith("inspect:ffff1111:")

        # User now sends a brand-new prompt into snap_cid (transcript HEAD now has no assistant response yet).
        with (snap_logs / "transcript_full.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 3, "type": "USER_INPUT", "content": "whats the best option? hybrid?"}) + "\n")

        sent.clear()
        snap_state = load_telegram_state(plugin_dir)
        handle_telegram_update(
            {"callback_query": {"id": "cb_snap_full", "data": comp_btn_cb, "message": {"chat": {"id": 55501}, "message_id": 901}}},
            cfg,
            snap_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            answer_cb_fn=lambda _id, m: cb_msgs.append(m),
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert "VERIFIED_COMPLETED_TURN_DETAIL_42" in sent[-1][1]
        assert "hybrid?" not in sent[-1][1]

        # /last without args inspects lastActiveSession instead of failing with usage text.
        import sqlite3 as _sqlite3
        _dbc = _sqlite3.connect(str(app_dir / "conversation_summaries.db"))
        try:
            _dbc.execute(
                "INSERT INTO conversation_summaries (conversation_id, title, project_id, workspace_uris, status, nesting_depth, last_modified_time) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (snap_cid, "Repo Audit Run", "proj-other", "", "CASCADE_RUN_STATUS_RUNNING", 0, "2026-12-13T16:50:00Z"),
            )
            _dbc.commit()
        finally:
            _dbc.close()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 602, "text": "/last"}},
            cfg,
            snap_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms,
            send_fn=fake_send,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
        )
        assert "Repo Audit Run" in sent[-1][1] and "Rogue AI" in sent[-1][1] and "Usage:" not in sent[-1][1]

        # Idle poll with existing dismissedKeys does not rewrite telegram_state.json repeatedly.
        snap_state["dismissedKeys"]["stop:old:1"] = now_ms
        save_telegram_state(plugin_dir, snap_state, now_ms)
        st_path = plugin_dir / "telegram_state.json"
        before_mtime = st_path.stat().st_mtime_ns
        process_pending_notifications(
            plugin_dir,
            idle_seconds=180.0,
            now_ms=now_ms + 2000,
            local_tm=day_tm,
            send_fn=fake_send,
            app_data_dir=app_dir,
            jules_worker_obj=False,
            telemetry_dir=t_dir,
            live_hubs_fn=lambda _d: [],
        )
        assert st_path.stat().st_mtime_ns == before_mtime
        assert _should_dispatch_async({"callback_query": {"id": "1", "data": comp_btn_cb}})
        assert not _should_dispatch_async({"callback_query": {"id": "2", "data": "ans:req1:0"}})

        # 26. Desktop ask_question natural/ordinal/MCQ shorthand parsing, AFK interactive card, Cancel button, and direct-forward guard.
        desk_qs = [
            {"question": "Tile style?", "options": ["(Recommended) Black card", "No bg", "Static banner"], "is_multi_select": False},
            {"question": "Centerpiece behavior?", "options": ["(Recommended) Sticky per board", "Board only", "Read-only"], "is_multi_select": False},
        ]
        assert _parse_numbered_question_answers("say 3 for q1, 1 for q2", desk_qs) == ({"0": [2], "1": [0]}, {})
        assert _parse_numbered_question_answers("3rd for q1, 1st for q2", desk_qs) == ({"0": [2], "1": [0]}, {})
        assert _parse_numbered_question_answers("third and first", desk_qs) == ({"0": [2], "1": [0]}, {})
        assert _parse_numbered_question_answers("q1 2nd, q2 last", desk_qs) == ({"0": [1], "1": [2]}, {})
        assert _parse_numbered_question_answers("all rec", desk_qs) == ({"0": [0], "1": [0]}, {})

        mcq_single_q = [{"question": "Pick style?", "options": ["Opt A", "Opt B", "Opt C"], "is_multi_select": False}]
        assert _parse_numbered_question_answers("2nd", mcq_single_q) == ({"0": [1]}, {})
        assert _parse_numbered_question_answers("pick third", mcq_single_q) == ({"0": [2]}, {})

        mcq_multi_qs = [
            {"question": "Pick features?", "options": ["Feat 1", "Feat 2", "Feat 3", "Feat 4"], "is_multi_select": True},
            {"question": "Pick theme?", "options": ["Light", "Dark", "Auto"], "is_multi_select": False},
        ]
        assert _parse_numbered_question_answers("1, 3 for q1, 2nd for q2", mcq_multi_qs) == ({"0": [0, 2], "1": [1]}, {})
        assert _parse_numbered_question_answers("1st and 3rd for q1 and second for q2", mcq_multi_qs) == ({"0": [0, 2], "1": [1]}, {})
        assert _parse_numbered_question_answers("q1: 2 & 4, q2: last", mcq_multi_qs) == ({"0": [1, 3], "1": [2]}, {})
        assert _parse_numbered_question_answers("all", [mcq_multi_qs[0]]) == ({"0": [0, 1, 2, 3]}, {})

        desk_cid = "3479b6a7-9251-4420-9540-d698e9e8e27d"
        desk_call_id = "call_desk_test_01"
        desk_rpcs: list[tuple[str, str, dict]] = []

        def fake_desk_rpc(svc, method, body):
            desk_rpcs.append((svc, method, body))
            if method == "GetCascadeTrajectory":
                return (
                    {
                        "trajectory": {
                            "trajectoryId": "traj-desk-01",
                            "steps": [
                                {
                                    "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
                                    "status": "CORTEX_STEP_STATUS_WAITING",
                                    "metadata": {"sourceTrajectoryStepInfo": {"stepIndex": 684}},
                                    "askQuestion": {
                                        "questions": [
                                            {
                                                "question": "Tile style?",
                                                "options": [{"id": "1", "text": "Black card"}, {"id": "2", "text": "No bg"}, {"id": "3", "text": "Static banner"}],
                                            },
                                            {
                                                "question": "Centerpiece behavior?",
                                                "options": [{"id": "1", "text": "Sticky per board"}, {"id": "2", "text": "Board only"}, {"id": "3", "text": "Read-only"}],
                                            },
                                        ]
                                    },
                                }
                            ],
                        }
                    },
                    None,
                )
            if method == "HandleCascadeUserInteraction":
                return {}, None
            if method == "SendUserCascadeMessage":
                return {}, None
            return None, "unexpected"

        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {
                    desk_call_id: {
                        "convId": desk_cid,
                        "title": "Dithered Lightbox",
                        "project": "pseudo",
                        "summary": "Q1) Tile style? | Q2) Centerpiece behavior?",
                        "questions": desk_qs,
                        "createdAtMs": now_ms - 180_000,
                    }
                },
                "pendingCompletions": {},
            },
        )
        # 26a. Direct-forward guard handles "say 3 for q1, 1 for q2" via HandleCascadeUserInteraction instead of SendUserCascadeMessage.
        desk_now = now_ms + 5000
        desk_state = load_telegram_state(plugin_dir)
        _set_last_active_session(desk_state, desk_cid, "3479b6a7", "Dithered Lightbox", "pseudo", desk_now)
        desk_rpcs.clear()
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 880, "text": "say 3 for q1, 1 for q2"}},
            cfg,
            desk_state,
            plugin_dir,
            app_dir,
            now_ms=desk_now,
            send_fn=fake_send,
            jules_worker_obj=FakeJules(),
            live_hubs_fn=lambda _d: [],
            hub_rpc_fn=fake_desk_rpc,
            telemetry_dir=t_dir,
            config_dir=cfg_dir,
        )
        assert any(m == "HandleCascadeUserInteraction" for _, m, _ in desk_rpcs)
        assert not any(m == "SendUserCascadeMessage" for _, m, _ in desk_rpcs)
        hci_ans = next(b for _, m, b in desk_rpcs if m == "HandleCascadeUserInteraction")
        assert hci_ans["conversationId"] == desk_cid
        assert hci_ans["interaction"]["trajectoryId"] == "traj-desk-01"
        assert hci_ans["interaction"]["stepIndex"] == 684
        assert hci_ans["interaction"]["askQuestion"]["responses"][0]["selectedOptionIds"] == ["3"]
        assert hci_ans["interaction"]["askQuestion"]["responses"][1]["selectedOptionIds"] == ["1"]

        # 26b. AFK reminder produces interactive qcancel/qsel card; tapping qcancel resolves via HandleCascadeUserInteraction(cancelled=True).
        atomic_write_json(
            plugin_dir / "sleep_guard_state.json",
            {
                "activeTurns": {},
                "daemonCommands": [],
                "activeTimers": [],
                "pendingQuestions": {
                    "call_desk_cancel": {
                        "convId": desk_cid,
                        "title": "Dithered Lightbox",
                        "project": "pseudo",
                        "summary": "Q1) Tile style?",
                        "questions": desk_qs,
                        "createdAtMs": now_ms - 180_000,
                    }
                },
                "pendingCompletions": {},
            },
        )
        sent.clear()
        assert (
            process_pending_notifications(
                plugin_dir,
                idle_seconds=180.0,
                now_ms=now_ms,
                local_tm=day_tm,
                send_fn=fake_send,
                app_data_dir=app_dir,
                jules_worker_obj=False,
                telemetry_dir=empty_t,
                live_hubs_fn=lambda _d: [],
            )
            == 1
        )
        dq_id = _desktop_q_req_id("call_desk_cancel")
        dq_btns = sent[-1][2]
        assert any(any(b.get("callback_data") == f"qcancel:{dq_id}" for b in row) for row in dq_btns)
        desk_rpcs.clear()
        handle_telegram_update(
            {"callback_query": {"id": "qc1", "data": f"qcancel:{dq_id}", "message": {"chat": {"id": 55501}, "message_id": 77}}},
            cfg,
            load_telegram_state(plugin_dir),
            plugin_dir,
            app_dir,
            now_ms=now_ms + 1000,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, _t: None,
            live_hubs_fn=lambda _d: [],
            hub_rpc_fn=fake_desk_rpc,
            telemetry_dir=t_dir,
            config_dir=cfg_dir,
        )
        hci_cancel = next(b for _, m, b in desk_rpcs if m == "HandleCascadeUserInteraction")
        assert hci_cancel["interaction"]["askQuestion"] == {"cancelled": True}
        assert (read_json_safe(plugin_dir / "sleep_guard_state.json") or {}).get("pendingQuestions") == {}

        # 27. Stale callback after req_path removal never writes "Option 0"; hookFallbackClaimedAtMs aborts duplicate sidecar send.
        stale_cb_msgs: list[str] = []
        sent.clear()
        handle_telegram_update(
            {"callback_query": {"id": "stale1", "data": "ans:req_gone_123:0", "message": {"chat": {"id": 55501}, "message_id": 78}}},
            cfg,
            load_telegram_state(plugin_dir),
            plugin_dir,
            app_dir,
            now_ms=now_ms + 2000,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, m: stale_cb_msgs.append(m),
        )
        assert not (plugin_dir / "tg_responses" / "req_gone_123.json").exists()
        assert stale_cb_msgs and "already" in stale_cb_msgs[-1].lower()
        assert sent and sent[-1][1] in _V_STALE_PROMPT and "Option 0" not in sent[-1][1]

        race_req = safe_child_path(plugin_dir / "tg_requests", "req_race_1")
        assert race_req is not None
        atomic_write_json(
            race_req,
            {
                "reqId": "req_race_1",
                "kind": "question",
                "project": "demo",
                "questionSummary": "Proceed?",
                "createdAtMs": now_ms,
                "expiresAtMs": now_ms + 120_000,
                "flatOptions": ["Yes", "No"],
                "telegramButtons": [[{"text": "Yes", "callback_data": "ans:req_race_1:0"}]],
                "telegramText": "Proceed?",
                "dispatchBySidecar": True,
            },
        )

        class HookClaimingWorker(FakeJules):
            def narrate_clarification(self, *args, **kwargs):
                cur_r = read_json_safe(race_req) or {}
                cur_r["dispatchBySidecar"] = False
                cur_r["hookFallbackClaimedAtMs"] = now_ms + 500
                atomic_write_json(race_req, cur_r)
                return "Narrated late"

        sent.clear()
        assert dispatch_pending_tg_requests(plugin_dir, now_ms=now_ms, send_fn=fake_send, jules_worker_obj=HookClaimingWorker()) == 0
        assert not sent

        # 28. Oxford comma + 3+ MCQ support, 10+ variations per bucket with zero em dashes and non-repeating picks.
        assert _format_oxford_list(["Q1"]) == "Q1"
        assert _format_oxford_list(["Q1", "Q2"]) == "Q1 and Q2"
        assert _format_oxford_list(["Q1", "Q2", "Q3"]) == "Q1, Q2, and Q3"

        all_variant_tables = (
            _V_PICK_SINGLE, _V_PICK_MULTI_HEAD, _V_PARTIAL_SAVE, _V_QOTHER_ASK, _V_PERM_ALLOW,
            _V_PERM_DENY, _V_CANCEL_PROMPT, _V_STALE_PROMPT, _V_DESKTOP_WAIT_OPEN, _V_NATIVE_WAIT,
            _V_LONG_RUNNING, _V_STALLED, _V_NUDGE_ACK, _V_ACTION_SEND, _V_ACTION_NEW,
            _V_ACTION_CANCEL, _V_GREETINGS, _V_ACKS,
            _V_COMPACTED, _V_HIGH_CONTEXT, _V_COMP_DONE, _V_COMP_WAIT_SUB, _V_COMP_WAIT_TASK,
            _V_COMP_ERR, _V_LOW_QUOTA, _V_LOW_BATTERY, _V_DESKTOP_PERM_WAIT, _V_BRIEF_OPEN,
            _V_MORNING_CATCHUP, _V_ACTION_ANNOTATE, _V_ACTION_RENAME, _V_ACT_NO,
            _V_REMIND_SET, _V_WATCH_SET, _V_REMIND_FIRE, _V_WATCH_FIRE,
        )
        for tbl in all_variant_tables:
            assert len(tbl) >= 10
            assert all("\u2014" not in s for s in tbl)
        p1 = _pick_variant("test_greet_rot", _V_GREETINGS)
        p2 = _pick_variant("test_greet_rot", _V_GREETINGS)
        assert p1 != p2

        mcq4 = [{"question": "Pick flags", "options": ["A", "B", "C", "D"], "is_multi_select": True}]
        assert _parse_numbered_question_answers("1st, 2nd, and 4th", mcq4) == ({"0": [0, 1, 3]}, {})
        ans_mcq4, recap_mcq4, miss_mcq4 = _format_collected_answers({"questions": mcq4, "draftAnswers": {"0": [0, 1, 3]}})
        assert not miss_mcq4 and "①, ②, and ④" in recap_mcq4 and "A, B, and D" in recap_mcq4
        mcq3q = [
            {"question": "Flags?", "options": ["F1", "F2", "F3", "F4"], "is_multi_select": True},
            {"question": "Target?", "options": ["Prod", "Stage"], "is_multi_select": False},
            {"question": "Mode?", "options": ["Fast", "Safe", "Deep"], "is_multi_select": False},
        ]
        assert _parse_numbered_question_answers("1, 2, and 3 for q1, 1st for q2, and 3rd for q3", mcq3q) == (
            {"0": [0, 1, 2], "1": [0], "2": [2]},
            {},
        )
        _, recap_3q, miss_3q = _format_collected_answers(
            {"questions": mcq3q, "draftAnswers": {"0": [0, 1, 2], "1": [0], "2": [2]}}
        )
        assert not miss_3q and "Q1 ①②③, Q2 ①, and Q3 ③" in recap_3q

        # 29. Nudge callback (`nudge:<sid>`) sends a stall reminder into the session and returns humanized ack.
        nudge_state = load_telegram_state(plugin_dir)
        nudge_state["nudgeMeta"]["abcd1234"] = {"cmd": "fastsh: cargo build --release", "mins": 16, "kind": "stalled", "ts": now_ms}
        rpc_calls.clear()
        sent.clear()
        handle_telegram_update(
            {"callback_query": {"id": "nud1", "data": "nudge:abcd1234", "message": {"chat": {"id": 55501}, "message_id": 991}}},
            cfg,
            nudge_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 3000,
            send_fn=fake_send,
            answer_cb_fn=lambda _i, _t: None,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        nudge_sent = [b for _, m, b in rpc_calls if m == "SendUserCascadeMessage"]
        assert nudge_sent and "cargo build --release" in nudge_sent[-1]["items"][0]["text"]
        assert sent and "abcd1234" in sent[-1][1] and _should_dispatch_async({"callback_query": {"id": "n2", "data": "nudge:abcd1234"}})

        # 30. /model, /effort, /new --model --effort, cascadeConfig on SendUserCascadeMessage, and eff bars.
        eff_state = load_telegram_state(plugin_dir)
        eff_state["lastActiveSession"] = {"convId": "abcd1234-5555-6666-7777-888899990000", "shortId": "abcd1234", "title": "Dis Chem Smoke Eval", "project": "dis-chem", "ts": now_ms}
        sent.clear()
        sent_buttons = []

        def fake_send_with_btns(t, cid, txt, buttons=None, **_kw):
            sent.append((cid, txt))
            if buttons:
                sent_buttons.append(buttons)
            return {"message_id": 7700 + len(sent)}

        # /status shows Jules's own eff bar.
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 601, "text": "/status"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4000,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert sent and "eff  30% [███░░░░░░░] LOW · Hydrogen" in sent[-1][1]

        # /model with no args renders model selector buttons.
        sent.clear()
        sent_buttons.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 602, "text": "/model"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4100,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert sent_buttons and any(b["callback_data"].startswith("setmod:abcd1234:") for row in sent_buttons[0] for b in row)

        # /model neon xhigh stores override and shows 100% XHIGH bar.
        sent.clear()
        sent_buttons.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 603, "text": "/model neon xhigh"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4200,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert sent and "Gemini 4 Neon (XHigh)" in sent[-1][1] and "eff 100% [██████████] XHIGH · Neon" in sent[-1][1]
        assert eff_state["sessionModelOverrides"]["abcd1234-5555-6666-7777-888899990000"]["placeholder"] == "MODEL_PLACEHOLDER_M535"

        # /effort invalid on Carbon rejects cleanly with available choices.
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 604, "text": "/model carbon"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4300,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        sent.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 605, "text": "/effort xhigh"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4400,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert sent and "no &#x27;xhigh&#x27; effort" in sent[-1][1]

        # Callback seteff:abcd1234:medium updates override and renders 70% MED on Carbon (3-tier).
        sent.clear()
        handle_telegram_update(
            {"callback_query": {"id": "se1", "data": "seteff:abcd1234:medium", "message": {"chat": {"id": 55501}, "message_id": 606}}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4500,
            send_fn=fake_send_with_btns,
            answer_cb_fn=lambda _i, _t: None,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert sent and "eff  70% [███████░░░] MED · Carbon" in sent[-1][1]
        assert _should_dispatch_async({"callback_query": {"id": "se2", "data": "seteff:abcd1234:high"}})

        # /send passes cascadeConfig.plannerConfig.requestedModel for the overridden session.
        rpc_calls.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 607, "text": "/send abcd1234 run tests now"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4600,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        send_reqs = [b for _, m, b in rpc_calls if m == "SendUserCascadeMessage"]
        assert send_reqs and send_reqs[-1].get("cascadeConfig", {}).get("plannerConfig", {}).get("requestedModel", {}).get("model") == "MODEL_PLACEHOLDER_M437"

        # /new supports --model and --effort in either order, and rejects invalid combos.
        rpc_calls.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 608, "text": "/new --effort xhigh --model neon dis-chem verify effort"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4700,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        create_reqs = [b for _, m, b in rpc_calls if m == "CreateConversation"]
        assert create_reqs and create_reqs[-1]["model"] == "gemini-4-neon-xhigh"

        sent.clear()
        rpc_calls.clear()
        handle_telegram_update(
            {"message": {"chat": {"id": 55501}, "message_id": 609, "text": "/new --model carbon --effort xhigh dis-chem bad combo"}},
            cfg,
            eff_state,
            plugin_dir,
            app_dir,
            now_ms=now_ms + 4800,
            send_fn=fake_send_with_btns,
            live_hubs_fn=lambda _d: [],
            config_dir=cfg_dir,
            telemetry_dir=t_dir,
            hub_rpc_fn=fake_rpc,
        )
        assert not [b for _, m, b in rpc_calls if m == "CreateConversation"]
        assert sent and "no &#x27;xhigh&#x27; effort" in sent[-1][1]

    print("telegram_bridge.py self-test: PASS")
    return 0

if __name__ == "__main__":
    assert_glyph_and_variation_contracts()
    raise SystemExit(run_self_test())
