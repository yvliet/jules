#!/usr/bin/env python3
"""Telegram update routing: callbacks, slash commands, pending clarification replies, and Jules chat."""

from __future__ import annotations

import hmac
import html
import json
import re
import secrets
import time
from pathlib import Path

import jules_worker
import jules_actions
import jules_config
import telemetry_reader
from cascade_actions import (
    _DEEP_ESCALATE_RE,
    _FOLLOWUP_REF_RE,
    _INLINE_DIRECTIVE_RE,
    _OPS_CHAT_RE,
    _SESSION_CARD_TYPES,
    _DraftStreamer,
    _build_reply_to_meta,
    _classify_jules_message,
    _extract_jules_action,
    _extract_jules_lookup,
    _extract_reply_context,
    _is_addressing_jules,
    _is_explicit_action_instruction,
    _is_meta_ops_or_session_cmd,
    _looks_like_inquiry,
    _matches_project_token,
    _mentions_foreign_project_query,
    execute_project_action,
)
from tg_interactions import (
    _clear_pending_question_entry,
    _complete_question_request,
    _desktop_q_req_id,
    _find_waiting_ask_step,
    _format_collected_answers,
    _is_cancel_question_reply,
    _parse_numbered_question_answers,
    _rebuild_question_buttons,
    _spec_to_simple_questions,
    _submit_desktop_ask_interaction,
    list_active_pending_requests,
    resolve_request_response,
)
from tg_state import (
    BOT_COMMANDS,
    _set_last_active_session,
    _set_session_model_override,
    atomic_write_json,
    format_memory_prompt,
    get_shared_deep_jules_worker,
    get_shared_jules_worker,
    load_jules_memory,
    read_json_safe,
    reset_chat_workers,
    safe_child_path,
    save_jules_memory,
)
from tg_transport import (
    _TypingHeartbeat,
    _download_telegram_attachment,
    _send_html,
    _send_reply,
    call_telegram_api,
    edit_telegram_reply_markup,
    markdown_to_telegram_html,
    perform_web_lookup,
    send_chat_action,
    send_message_draft,
    send_telegram_document,
    send_telegram_message,
)
from voice_variants import (
    _V_ACKS,
    _V_ACT_NO,
    _V_BRIEF_OPEN,
    _V_CANCEL_PROMPT,
    _V_GREETINGS,
    _V_NUDGE_ACK,
    _V_PARTIAL_SAVE,
    _V_PERM_ALLOW,
    _V_PERM_DENY,
    _V_QOTHER_ASK,
    _V_REMIND_SET,
    _V_STALE_PROMPT,
    _V_WATCH_SET,
    _circled_num,
    _clip_action_preview,
    _format_oxford_list,
    _pick_variant,
    _strip_rec_tag,
    format_single_pick_html as _format_single_pick_html,
)


def _record_session_meta(state: dict, msg_ids: list[int], det: dict | None, now: int, kind: str = "inspect") -> None:
    if not msg_ids or not det:
        return
    m_map = state.setdefault("messageToMeta", {})
    for mid in msg_ids:
        m_map[str(mid)] = {
            "type": kind,
            "convId": det["id"],
            "shortId": det["shortId"],
            "title": (det.get("title") or det["shortId"])[:80],
            "project": det.get("project") or "general",
            "ts": now,
        }


def format_live_status_text(
    app_data_dir: Path,
    plugin_data_dir: Path,
    live_hubs_fn=None,
    telemetry_dir: Path | None = None,
    now_ms: int | None = None,
    jules_worker_obj=None,
) -> str:
    sg = read_json_safe(plugin_data_dir / "sleep_guard_status.json") or {}
    task_info = telemetry_reader.inspect_active_session_tasks(app_data_dir, plugin_data_dir=plugin_data_dir)
    running = telemetry_reader.get_running_conversations(app_data_dir, live_hubs_fn=live_hubs_fn)
    waiting = [t for t in (task_info.get("all") or []) if t.get("kind") in ("timer", "cron", "script", "subagent")]
    human_reasons = telemetry_reader._humanize_lock_reasons(sg.get("reasons") or [])

    if sg.get("acOnline") is True:
        pwr = "on AC"
    elif sg.get("batteryPercent") is not None:
        bp = int(sg["batteryPercent"])
        pwr = f"on battery ({bp}% {telemetry_reader.battery_level(bp)})"
    else:
        pwr = ""

    if sg.get("preventSleep"):
        why = f" · {', '.join(human_reasons)}" if human_reasons else ""
        head = f"▸ <b>Awake</b> {pwr}{html.escape(why)}".replace("  ", " ").strip()
    else:
        head = f"· <b>Idle</b> {pwr} · Windows can sleep".replace("  ", " ").strip()

    lines = [head]
    idle_s = sg.get("userIdleSeconds")
    if isinstance(idle_s, (int, float)):
        lines.append(f"› Desk idle: <code>{round(idle_s / 60.0, 1)}m</code>")

    if running:
        lines.append(f"▸ Running ({len(running)}): " + ", ".join(html.escape(c["title"][:40]) for c in running[:4]))
    if waiting:
        lines.append(f"◈ Waiting ({len(waiting)}): " + ", ".join(html.escape(t["title"][:35]) for t in waiting[:4]))
    if not running and not waiting:
        lines.append("· Sessions: none active")

    try:
        pool = telemetry_reader.get_projected_account_pool(telemetry_dir=telemetry_dir, now_ms=now_ms)
        active = next((x for x in (pool.get("items") or []) if x.get("active")), None)
        if active:
            lines.append(telemetry_reader.format_quota_block_html(active, now_ms=now_ms))
    except Exception:
        pass

    j_model = getattr(jules_worker_obj, "model", None) or jules_worker.DEFAULT_MODEL
    j_effort = getattr(jules_worker_obj, "effort", None) or jules_worker.DEFAULT_EFFORT
    j_eff_line = telemetry_reader.format_eff_line(j_model, effort_override=j_effort, include_model=True)
    if j_eff_line:
        lines.append(f"› Jules:\n<pre>{html.escape(j_eff_line)}</pre>")

    req_dir = plugin_data_dir / "tg_requests"
    pending_cnt = len(list(req_dir.glob("*.json"))) if req_dir.exists() else 0
    if pending_cnt:
        lines.append(f"◈ Pending input: <code>{pending_cnt}</code>")
    return "\n".join(lines)


def _run_jules_chat_with_feedback(
    worker,
    query_text: str,
    ctx: dict | None,
    token: str,
    chat_id: str | int,
    user_msg_id: int | None,
    send_fn,
    state: dict | None = None,
    now_ms: int | None = None,
    reply_to_text: str = "",
    reply_to_meta: dict | None = None,
    action_fn=None,
    draft_fn=None,
    min_draft_interval_sec: float = 0.85,
    app_data_dir: Path | None = None,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
    hub_rpc_fn=None,
    memory_text: str = "",
    web_lookup_fn=None,
    cfg: dict | None = None,
    plugin_data_dir: Path | None = None,
) -> tuple[bool, str | None]:
    live_mode = send_fn is send_telegram_message
    act_fn = action_fn or (send_chat_action if live_mode else None)
    drf_fn = draft_fn or (send_message_draft if live_mode else None)

    draft_id = ((int(time.time() * 1000) ^ int(user_msg_id or 1)) & 0x7FFFFFFF) or 1
    streamer = (
        _DraftStreamer(drf_fn, token, chat_id, draft_id, min_interval_sec=min_draft_interval_sec)
        if drf_fn
        else None
    )
    on_delta = streamer.push if streamer else None

    def _call_chat(q_txt: str, c_obj: dict | None) -> str | None:
        try:
            return worker.chat(
                q_txt,
                c_obj,
                on_delta=on_delta,
                reply_to_text=reply_to_text,
                reply_to_meta=reply_to_meta,
                memory_text=memory_text,
            )
        except TypeError:
            try:
                return worker.chat(
                    q_txt,
                    c_obj,
                    on_delta=on_delta,
                    reply_to_text=reply_to_text,
                    reply_to_meta=reply_to_meta,
                )
            except TypeError:
                try:
                    return worker.chat(q_txt, c_obj, on_delta=on_delta, reply_to_text=reply_to_text)
                except TypeError:
                    return worker.chat(q_txt, c_obj, on_delta=on_delta)

    try:
        if act_fn:
            with _TypingHeartbeat(act_fn, token, chat_id):
                reply = _call_chat(query_text, ctx)
                if reply:
                    _, web_q = _extract_jules_lookup(reply)
                    if web_q:
                        lookup_fn = web_lookup_fn or perform_web_lookup
                        hits = lookup_fn(web_q)
                        enriched = dict(ctx or {})
                        enriched["webSnippets"] = hits
                        reply = _call_chat(
                            f"{query_text}\n\n[Live web results attached in `webSnippets`. Answer directly with source domains/links and do not emit [[LOOKUP:...]].]",
                            enriched,
                        )
        else:
            reply = _call_chat(query_text, ctx)
            if reply:
                _, web_q = _extract_jules_lookup(reply)
                if web_q:
                    lookup_fn = web_lookup_fn or perform_web_lookup
                    hits = lookup_fn(web_q)
                    enriched = dict(ctx or {})
                    enriched["webSnippets"] = hits
                    reply = _call_chat(
                        f"{query_text}\n\n[Live web results attached in `webSnippets`. Answer directly with source domains/links and do not emit [[LOOKUP:...]].]",
                        enriched,
                    )
    finally:
        if streamer:
            streamer.stop(wait_sec=2.0)

    if reply:
        reply_no_lookup, _ = _extract_jules_lookup(reply)
        clean_reply, proposed_action = _extract_jules_action(reply_no_lookup)
        buttons = None
        auto_receipt_html = ""
        if proposed_action:
            act_type = proposed_action.get("type", "")
            batch_list = proposed_action.get("actions") if act_type == "batch" else None
            can_auto_batch = (
                act_type == "batch"
                and isinstance(batch_list, list)
                and all(a.get("type") in ("pin", "unpin") for a in batch_list)
                and app_data_dir is not None
                and _is_explicit_action_instruction(query_text)
            )
            can_auto_single = (
                act_type in ("send", "new", "pin", "unpin", "rename")
                and app_data_dir is not None
                and _is_explicit_action_instruction(query_text)
            )
            attached_media = ctx.get("attachedMedia") if isinstance(ctx, dict) and isinstance(ctx.get("attachedMedia"), dict) else None
            is_control = act_type in jules_actions.CONTROL_ACTION_TYPES
            if is_control and cfg is not None and plugin_data_dir is not None and state is not None:
                if not jules_actions.requires_confirmation(proposed_action):
                    now_v = int(now_ms if now_ms is not None else time.time() * 1000)
                    c_ok, c_html, _cfg_ch, undo_id = jules_actions.execute_control_action(
                        proposed_action, cfg, state, plugin_data_dir, now_ms=now_v
                    )
                    if c_ok:
                        auto_receipt_html = f"\n\n{c_html}"
                        if undo_id:
                            buttons = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]]
                    else:
                        auto_receipt_html = f"\n\nCouldn't apply that: {c_html}"
            elif can_auto_single or can_auto_batch:
                act_ok, res_html = execute_project_action(
                    app_data_dir,
                    act_type,
                    proposed_action.get("target", ""),
                    text=proposed_action.get("text", ""),
                    telemetry_dir=telemetry_dir,
                    live_hubs_fn=live_hubs_fn,
                    config_dir=config_dir,
                    hub_rpc_fn=hub_rpc_fn,
                    ref_ctx=reply_to_meta or (state.get("lastActiveSession") if isinstance(state, dict) and isinstance(state.get("lastActiveSession"), dict) else None) or (state.get("lastOpsMeta") if isinstance(state, dict) and isinstance(state.get("lastOpsMeta"), dict) else None),
                    state=state,
                    now_ms=now_ms,
                    model=proposed_action.get("model"),
                    actions_batch=batch_list,
                    attached_media=attached_media,
                )
                if act_ok:
                    auto_receipt_html = f"\n\n{res_html}"
                else:
                    auto_receipt_html = f"\n\nCouldn't run that automatically: {res_html}"
            if not auto_receipt_html and state is not None:
                act_id = f"act_{secrets.token_hex(4)}"
                now_v = int(now_ms if now_ms is not None else time.time() * 1000)
                pending_entry = {**proposed_action, "ts": now_v}
                if attached_media:
                    pending_entry["attachedMedia"] = attached_media
                state.setdefault("pendingActions", {})[act_id] = pending_entry
                if act_type == "batch" and isinstance(batch_list, list):
                    btn_label = f"Confirm {len(batch_list)} actions"
                    cancel_label = "Cancel"
                elif act_type in ("send", "new") and proposed_action.get("text"):
                    preview = _clip_action_preview(proposed_action["text"], max_len=34)
                    btn_label = f"{act_type.title()}: {preview}"
                    cancel_label = "Dismiss"
                else:
                    lbl = f"{act_type} {proposed_action['target']}"[:36]
                    btn_label = f"Confirm: {lbl}"
                    cancel_label = "Cancel"
                buttons = [
                    [
                        {"text": btn_label[:48], "callback_data": f"act:{act_id}:ok"},
                        {"text": cancel_label, "callback_data": f"act:{act_id}:no"},
                    ]
                ]
        body_text = clean_reply or reply_no_lookup
        sent_ids: list[int] = []
        if auto_receipt_html:
            html_msg = f"{markdown_to_telegram_html(body_text)}{auto_receipt_html}"
            sent = _send_html(
                send_fn,
                token,
                chat_id,
                html_msg,
                buttons=buttons,
                reply_to_message_id=user_msg_id,
                sent_ids_out=sent_ids,
            )
        else:
            sent = _send_reply(
                send_fn,
                token,
                chat_id,
                body_text,
                reply_to_message_id=user_msg_id,
                buttons=buttons,
                sent_ids_out=sent_ids,
            )
        if state is not None:
            now_v = int(now_ms if now_ms is not None else time.time() * 1000)
            meta_ref = None
            if isinstance(reply_to_meta, dict) and reply_to_meta.get("convId"):
                meta_ref = reply_to_meta
            elif isinstance(ctx, dict) and isinstance(ctx.get("focusedTranscript"), dict) and ctx["focusedTranscript"].get("convId"):
                ft = ctx["focusedTranscript"]
                meta_ref = {"convId": ft["convId"], "shortId": ft.get("id") or ft["convId"][:8], "title": ft.get("title"), "project": ft.get("project")}
            elif app_data_dir is not None:
                ids_found = list(dict.fromkeys(re.findall(r"\b([0-9a-f]{8})\b", body_text, re.IGNORECASE)))
                if len(ids_found) == 1:
                    det = telemetry_reader.get_conversation_detail(
                        app_data_dir, ids_found[0], telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
                    )
                    if det:
                        meta_ref = {"convId": det["id"], "shortId": det["shortId"], "title": det.get("title"), "project": det.get("project")}
            if isinstance(ctx, dict):
                state["lastOpsTurnAtMs"] = now_v
                if meta_ref and meta_ref.get("convId"):
                    state["lastOpsMeta"] = {
                        "convId": str(meta_ref["convId"]),
                        "shortId": str(meta_ref.get("shortId") or str(meta_ref["convId"])[:8]),
                        "title": str(meta_ref.get("title") or "")[:80],
                        "project": str(meta_ref.get("project") or "general"),
                    }
            if sent_ids:
                m_map = state.setdefault("messageToMeta", {})
                for mid in sent_ids:
                    entry: dict = {"type": "jules_chat", "ts": now_v}
                    if meta_ref and meta_ref.get("convId"):
                        entry.update({
                            "convId": str(meta_ref["convId"]),
                            "shortId": str(meta_ref.get("shortId") or str(meta_ref["convId"])[:8]),
                            "title": str(meta_ref.get("title") or "")[:80],
                            "project": str(meta_ref.get("project") or "general"),
                        })
                    m_map[str(mid)] = entry
        return bool(sent or not live_mode), body_text
    return False, None


def format_brief_html(
    app_data_dir: Path,
    plugin_data_dir: Path,
    state: dict,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    now_ms: int | None = None,
) -> str:
    sg = read_json_safe(plugin_data_dir / "sleep_guard_status.json") or {}
    sg_state = read_json_safe(plugin_data_dir / "sleep_guard_state.json") or {}
    pool = telemetry_reader.get_projected_account_pool(telemetry_dir=telemetry_dir, now_ms=now_ms)
    running = telemetry_reader.get_running_conversations(app_data_dir, live_hubs_fn=live_hubs_fn)
    pending_reqs = list_active_pending_requests(plugin_data_dir)
    active_acc = next((x for x in (pool.get("items") or []) if x.get("active")), None)

    lines = [_pick_variant("brief_open", _V_BRIEF_OPEN)]
    if active_acc:
        lines.append(telemetry_reader.format_quota_block_html(active_acc, now_ms=now_ms))
    run_cnt = len(running)
    proc_cnt = len(sg.get("computeChildren") or [])
    clar_cnt = len(pending_reqs)
    run_str = telemetry_reader.format_count(run_cnt, "running session")
    proc_str = telemetry_reader.format_count(proc_cnt, "compute job")
    lines.append(
        f"• Right now: <code>{html.escape(run_str)}</code>, <code>{html.escape(proc_str)}</code>, and <code>{clar_cnt}</code> waiting for reply."
    )

    completions = list((sg_state.get("pendingCompletions") or {}).values())
    if completions:
        lines.append("\n<b>Recent sessions</b>")
        for c in completions[-4:]:
            proj = html.escape(str(c.get("project") or "general"))
            title = html.escape(str(c.get("title") or c.get("convId", "")[:8] or "session")[:48])
            sid = html.escape(str(c.get("convId") or "")[:8])
            sm = html.escape(str(c.get("responsePreview") or c.get("summary") or "")[:100])
            lines.append(f"• <b>{title}</b> ({proj}, <code>{sid}</code>): {sm}")

    alerts = state.get("recentAlerts") or []
    if alerts:
        lines.append("\n<b>Recent alerts</b>")
        for a in alerts[-5:]:
            lines.append(f"• {a.get('text', '')}")
    return "\n".join(lines)


def _format_help_html() -> str:
    lines = ["Here's what you can ask or run from here:"]
    for c in BOT_COMMANDS:
        lines.append(f"\u2022 /{c['command']}: {html.escape(c['description'])}")
    lines.append("\nYou can also reply to any clarification prompt or just message me directly (or use <code>/ask ...</code>).")
    return "\n".join(lines)


def _handle_callback_query(
    cb: dict,
    cfg: dict,
    state: dict,
    plugin_data_dir: Path,
    app_data_dir: Path,
    now: int,
    token: str,
    paired_chat_id: str,
    send_fn,
    _answer_cb,
    live_hubs_fn=None,
    telemetry_dir: Path | None = None,
    config_dir: Path | None = None,
    hub_rpc_fn=None,
) -> tuple[dict, bool]:
    cb_id = str(cb.get("id") or "")
    cb_msg = cb.get("message") or {}
    cb_chat = str((cb_msg.get("chat") or {}).get("id") or "")
    if not paired_chat_id or cb_chat != paired_chat_id:
        if cb_id:
            _answer_cb(cb_id, "Unauthorized chat")
        return cfg, False
    data_str = str(cb.get("data") or "")
    parts = data_str.split(":")
    cb_msg_id = cb_msg.get("message_id")
    if len(parts) == 3 and parts[0] == "ans":
        req_id = parts[1]
        try:
            idx = int(parts[2])
        except ValueError:
            idx = None
        ok, msg = _complete_question_request(
            plugin_data_dir,
            app_data_dir,
            req_id,
            f"Option {parts[2]}",
            "telegram_button",
            choice_index=idx,
            bot_token=token if send_fn is send_telegram_message else None,
            chat_id=paired_chat_id,
            now_ms=now,
            live_hubs_fn=live_hubs_fn,
            hub_rpc_fn=hub_rpc_fn,
            fallback_msg_id=int(cb_msg_id) if cb_msg_id else None,
        )
        if cb_id:
            _answer_cb(cb_id, f"Sent: {msg[:60]}" if ok else msg[:120])
        if ok and cb_msg_id:
            sym = _circled_num(idx + 1) if idx is not None else "»"
            clean_msg, _ = _strip_rec_tag(msg)
            if clean_msg == "Allow once":
                ack_h = html.escape(_pick_variant("perm_allow", _V_PERM_ALLOW), quote=False)
            elif clean_msg == "Deny":
                ack_h = html.escape(_pick_variant("perm_deny", _V_PERM_DENY), quote=False)
            else:
                ack_h = _format_single_pick_html(sym, clean_msg[:180])
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                ack_h,
                reply_to_message_id=int(cb_msg_id),
            )
        elif not ok and cb_msg_id and "already" in msg.lower():
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                html.escape(_pick_variant("stale_prompt", _V_STALE_PROMPT), quote=False),
                reply_to_message_id=int(cb_msg_id),
            )
    elif len(parts) == 4 and parts[0] == "qsel":
        req_id = parts[1]
        req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
        resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
        req_data = read_json_safe(req_path) if req_path else None
        if not req_data or (resp_path and resp_path.exists()):
            if cb_id:
                _answer_cb(cb_id, "Prompt already handled or expired")
            return cfg, False
        try:
            qi = int(parts[2])
            oi = int(parts[3])
        except ValueError:
            return cfg, False
        questions = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
        if not (0 <= qi < len(questions)):
            return cfg, False
        is_multi = bool(questions[qi].get("is_multi_select"))
        draft = req_data.setdefault("draftAnswers", {})
        custom = req_data.setdefault("draftCustom", {})
        cur_list = [int(x) for x in (draft.get(str(qi)) or []) if isinstance(x, int)]
        if is_multi:
            if oi in cur_list:
                cur_list = [x for x in cur_list if x != oi]
                toast = f"Unchecked Q{qi + 1} · {_circled_num(oi + 1)}"
            else:
                cur_list.append(oi)
                toast = f"Picked Q{qi + 1} · {_circled_num(oi + 1)}"
        else:
            cur_list = [oi]
            toast = f"Q{qi + 1} » {_circled_num(oi + 1)}"
        if cur_list:
            draft[str(qi)] = cur_list
        else:
            draft.pop(str(qi), None)
        custom.pop(str(qi), None)
        new_btns = _rebuild_question_buttons(req_data)
        req_data["telegramButtons"] = new_btns
        if req_path:
            atomic_write_json(req_path, req_data)
        if cb_msg_id and send_fn is send_telegram_message:
            edit_telegram_reply_markup(token, paired_chat_id, int(cb_msg_id), new_btns)
        if cb_id:
            _answer_cb(cb_id, toast)
    elif len(parts) == 3 and parts[0] == "qother":
        req_id = parts[1]
        req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
        resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
        req_data = read_json_safe(req_path) if req_path else None
        if not req_data or (resp_path and resp_path.exists()):
            if cb_id:
                _answer_cb(cb_id, "Prompt already handled or expired")
            return cfg, False
        try:
            qi = int(parts[2])
        except ValueError:
            return cfg, False
        questions = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
        if not (0 <= qi < len(questions)):
            return cfg, False
        req_data["awaitingOtherFor"] = qi
        if req_path:
            atomic_write_json(req_path, req_data)
        state["awaitingOther"] = {"reqId": req_id, "qi": qi, "ts": now}
        q_label = html.escape(str(questions[qi].get("question") or f"Q{qi + 1}")[:100])
        if cb_id:
            _answer_cb(cb_id, f"Reply with custom text for Q{qi + 1}")
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            _pick_variant("qother_ask", _V_QOTHER_ASK, qi=f"Q{qi + 1}", question=q_label),
            reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
        )
        return cfg, False
    elif len(parts) == 2 and parts[0] == "qrec":
        req_id = parts[1]
        req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
        resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
        req_data = read_json_safe(req_path) if req_path else None
        if not req_data or (resp_path and resp_path.exists()):
            if cb_id:
                _answer_cb(cb_id, "Prompt already handled or expired")
            return cfg, False
        questions = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
        draft = req_data.setdefault("draftAnswers", {})
        custom = req_data.setdefault("draftCustom", {})
        for qi, q in enumerate(questions[:8]):
            if draft.get(str(qi)) or custom.get(str(qi)):
                continue
            opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
            if opts:
                rec_i = next((i for i, o in enumerate(opts) if _strip_rec_tag(o)[1]), 0)
                draft[str(qi)] = [rec_i]
        agent_ans, recap_html, _ = _format_collected_answers(req_data)
        ok, msg = _complete_question_request(
            plugin_data_dir,
            app_data_dir,
            req_id,
            agent_ans,
            "telegram_button",
            draft=draft,
            custom=custom,
            bot_token=token if send_fn is send_telegram_message else None,
            chat_id=paired_chat_id,
            now_ms=now,
            live_hubs_fn=live_hubs_fn,
            hub_rpc_fn=hub_rpc_fn,
        )
        state["awaitingOther"] = None
        if cb_id:
            _answer_cb(cb_id, "Sent recommended picks" if ok else msg[:120])
        if ok:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                recap_html,
                reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
            )
        elif cb_msg_id:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                html.escape(msg),
                reply_to_message_id=int(cb_msg_id),
            )
    elif len(parts) == 2 and parts[0] == "qsub":
        req_id = parts[1]
        req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
        resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
        req_data = read_json_safe(req_path) if req_path else None
        if not req_data or (resp_path and resp_path.exists()):
            if cb_id:
                _answer_cb(cb_id, "Prompt already handled or expired")
            return cfg, False
        agent_ans, recap_html, missing = _format_collected_answers(req_data)
        if not agent_ans:
            if cb_id:
                _answer_cb(cb_id, "Pick at least one option first")
            return cfg, False
        if missing and len((req_data.get("questions") or [])) > 1:
            miss_str = ", ".join(f"Q{m + 1}" for m in missing[:4])
            if cb_id:
                _answer_cb(cb_id, f"Still need {miss_str} (or tap ★ Defaults)")
            return cfg, False
        ok, msg = _complete_question_request(
            plugin_data_dir,
            app_data_dir,
            req_id,
            agent_ans,
            "telegram_button",
            draft=req_data.get("draftAnswers"),
            custom=req_data.get("draftCustom"),
            bot_token=token if send_fn is send_telegram_message else None,
            chat_id=paired_chat_id,
            now_ms=now,
            live_hubs_fn=live_hubs_fn,
            hub_rpc_fn=hub_rpc_fn,
        )
        state["awaitingOther"] = None
        if cb_id:
            _answer_cb(cb_id, "Sent answers!" if ok else msg[:120])
        if ok:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                recap_html,
                reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
            )
        elif cb_msg_id:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                html.escape(msg),
                reply_to_message_id=int(cb_msg_id),
            )
    elif len(parts) == 2 and parts[0] == "qcancel":
        req_id = parts[1]
        req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
        resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
        req_data = read_json_safe(req_path) if req_path else None
        if not req_data or (resp_path and resp_path.exists()):
            if cb_id:
                _answer_cb(cb_id, "Prompt already handled or expired")
            return cfg, False
        ok, msg = _complete_question_request(
            plugin_data_dir,
            app_data_dir,
            req_id,
            "Cancelled via Telegram",
            "telegram_button",
            cancelled=True,
            bot_token=token if send_fn is send_telegram_message else None,
            chat_id=paired_chat_id,
            now_ms=now,
            live_hubs_fn=live_hubs_fn,
            hub_rpc_fn=hub_rpc_fn,
        )
        state["awaitingOther"] = None
        if cb_id:
            _answer_cb(cb_id, "Cancelled prompt" if ok else msg[:120])
        if ok:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                html.escape(_pick_variant("cancel_prompt", _V_CANCEL_PROMPT), quote=False),
                reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
            )
        elif cb_msg_id:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                html.escape(msg),
                reply_to_message_id=int(cb_msg_id),
            )
    elif len(parts) >= 2 and parts[0] == "nudge":
        target_sid = parts[1].strip()
        if not target_sid:
            if cb_id:
                _answer_cb(cb_id, "Missing session id")
            return cfg, False
        n_meta = (state.get("nudgeMeta") or {}).get(target_sid) if isinstance(state.get("nudgeMeta"), dict) else None
        cmd_hint = str((n_meta or {}).get("cmd") or "").strip()
        mins_hint = (n_meta or {}).get("mins")
        if cmd_hint and mins_hint:
            nudge_txt = (
                f"Heads up: you've been on `{cmd_hint}` for ~{mins_hint}m with no visible progress. "
                "Check if that command or step is hung, recover or wrap up if needed, and report what's going on."
            )
        elif cmd_hint:
            nudge_txt = (
                f"Heads up: looks like `{cmd_hint}` might be stalled. "
                "Check if it's hung, recover or wrap up if needed, and report current status."
            )
        else:
            nudge_txt = (
                "Heads up: this run hasn't shown progress in a while. "
                "Check if anything is hung, recover or wrap up if needed, and report current status."
            )
        ok_n, err_n = execute_project_action(
            app_data_dir,
            "send",
            target_sid,
            text=nudge_txt,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            state=state,
            now_ms=now,
        )
        if cb_id:
            _answer_cb(cb_id, f"Nudged {target_sid[:8]}" if ok_n else "Nudge failed")
        if ok_n:
            ack_h = _pick_variant("nudge_ack", _V_NUDGE_ACK, sid=html.escape(target_sid[:8]))
            n_ids: list[int] = []
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                ack_h,
                reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
                sent_ids_out=n_ids,
            )
            det_n = telemetry_reader.get_conversation_detail(
                app_data_dir, target_sid, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
            )
            if n_ids and det_n:
                m_map = state.setdefault("messageToMeta", {})
                for mid in n_ids:
                    m_map[str(mid)] = {
                        "type": "nudge",
                        "convId": det_n["id"],
                        "shortId": det_n["shortId"],
                        "title": (det_n.get("title") or det_n["shortId"])[:80],
                        "project": det_n.get("project") or "general",
                        "ts": now,
                    }
        else:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                err_n,
                reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
            )
    elif len(parts) == 3 and parts[0] == "act":
        act_id, choice = parts[1], parts[2]
        act = (state.get("pendingActions") or {}).pop(act_id, None)
        if not act:
            if cb_id:
                _answer_cb(cb_id, "Action expired or already handled")
            return cfg, False
        if choice == "no":
            if cb_id:
                _answer_cb(cb_id, "Cancelled")
            if cb_msg_id and send_fn is send_telegram_message:
                edit_telegram_reply_markup(token, paired_chat_id, int(cb_msg_id), [])
            _send_reply(send_fn, token, paired_chat_id, _pick_variant("act_no", _V_ACT_NO), reply_to_message_id=cb_msg_id)
            return cfg, False
        if act.get("type") in jules_actions.CONTROL_ACTION_TYPES:
            ok, res_html, act_cfg_changed, undo_id = jules_actions.execute_control_action(
                act, cfg, state, plugin_data_dir, now_ms=now
            )
            if cb_id:
                _answer_cb(cb_id, "Applied" if ok else "Failed")
            if cb_msg_id and send_fn is send_telegram_message:
                edit_telegram_reply_markup(token, paired_chat_id, int(cb_msg_id), [])
            u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
            _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=cb_msg_id)
            return cfg, act_cfg_changed
        ok, res_html = execute_project_action(
            app_data_dir,
            act.get("type", ""),
            act.get("target", ""),
            text=act.get("text", ""),
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            state=state,
            now_ms=now,
            model=act.get("model"),
            actions_batch=act.get("actions") if act.get("type") == "batch" else None,
            attached_media=act.get("attachedMedia") if isinstance(act.get("attachedMedia"), dict) else None,
        )
        if cb_id:
            _answer_cb(cb_id, "Executed" if ok else "Failed")
        if cb_msg_id and send_fn is send_telegram_message:
            edit_telegram_reply_markup(token, paired_chat_id, int(cb_msg_id), [])
        _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=cb_msg_id)
    elif len(parts) >= 2 and parts[0] == "subcancel":
        target_sid = data_str.split(":", 1)[1].strip()
        cb_msg_id = cb_msg.get("message_id")
        if target_sid:
            ok, res_html = execute_project_action(
                app_data_dir,
                "cancel",
                target_sid,
                telemetry_dir=telemetry_dir,
                live_hubs_fn=live_hubs_fn,
                config_dir=config_dir,
                hub_rpc_fn=hub_rpc_fn,
            )
            if cb_id:
                _answer_cb(cb_id, f"Cancelled {target_sid[:8]}" if ok else "Failed")
            _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=cb_msg_id)
        elif cb_id:
            _answer_cb(cb_id, "Missing subagent id")
    elif len(parts) >= 2 and parts[0] == "inspect":
        target_cid = parts[1].strip()
        out_key = parts[2].strip() if len(parts) >= 3 else ""
        cb_msg_id = cb_msg.get("message_id")
        if target_cid:
            snap = None
            comp_outs = state.get("completionOutputs") if isinstance(state.get("completionOutputs"), dict) else {}
            if out_key and isinstance(comp_outs.get(out_key), dict):
                snap = comp_outs[out_key]
            elif cb_msg_id is not None:
                meta_cb = (state.get("messageToMeta") or {}).get(str(cb_msg_id))
                fallback_k = str((meta_cb or {}).get("fullOutKey") or "").strip()
                if fallback_k and isinstance(comp_outs.get(fallback_k), dict):
                    snap = comp_outs[fallback_k]
                    out_key = fallback_k
            if cb_id:
                _answer_cb(cb_id, f"Opening {target_cid[:8]}" if snap else f"Inspecting {target_cid[:8]}")
            if snap is not None:
                inspect_html = telemetry_reader.format_inspect_snapshot_html(
                    snap,
                    md_to_html_fn=markdown_to_telegram_html,
                    session_overrides=state.get("sessionModelOverrides"),
                )
                s_ids: list[int] = []
                _send_html(send_fn, token, paired_chat_id, inspect_html, reply_to_message_id=cb_msg_id, sent_ids_out=s_ids)
                if s_ids:
                    m_map = state.setdefault("messageToMeta", {})
                    for mid in s_ids:
                        m_map[str(mid)] = {
                            "type": "inspect",
                            "convId": str(snap.get("convId") or target_cid),
                            "shortId": str(snap.get("shortId") or target_cid[:8]),
                            "title": str(snap.get("title") or target_cid[:8])[:80],
                            "project": str(snap.get("project") or "general"),
                            "fullOutKey": out_key,
                            "ts": now,
                        }
            else:
                inspect_html = telemetry_reader.format_inspect_html(
                    app_data_dir,
                    target_cid,
                    telemetry_dir=telemetry_dir,
                    live_hubs_fn=live_hubs_fn,
                    config_dir=config_dir,
                    md_to_html_fn=markdown_to_telegram_html,
                    plugin_data_dir=plugin_data_dir,
                    session_overrides=state.get("sessionModelOverrides"),
                )
                s_ids = []
                _send_html(send_fn, token, paired_chat_id, inspect_html, reply_to_message_id=cb_msg_id, sent_ids_out=s_ids)
                det = telemetry_reader.get_conversation_detail(
                    app_data_dir, target_cid, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
                )
                if s_ids and det:
                    m_map = state.setdefault("messageToMeta", {})
                    for mid in s_ids:
                        m_map[str(mid)] = {
                            "type": "inspect",
                            "convId": det["id"],
                            "shortId": det["shortId"],
                            "title": (det.get("title") or det["shortId"])[:80],
                            "project": det.get("project") or "general",
                            "ts": now,
                        }
        elif cb_id:
            _answer_cb(cb_id, "Missing session id")
    elif len(parts) == 3 and parts[0] in ("seteff", "setmod"):
        target_sid = parts[1].strip()
        choice_val = parts[2].strip()
        det = telemetry_reader.get_conversation_detail(
            app_data_dir,
            target_sid,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
        )
        if not det:
            if cb_id:
                _answer_cb(cb_id, "Session not found")
            return cfg, False
        catalog = telemetry_reader.fetch_live_model_catalog(
            app_data_dir, live_hubs_fn=live_hubs_fn, hub_rpc_fn=hub_rpc_fn
        )
        cur_info = _get_session_model_info(det, state, telemetry_dir=telemetry_dir, catalog=catalog)
        if parts[0] == "seteff":
            base_model = cur_info.get("family") or cur_info.get("modelId") or "gemini-4-neon"
            sel, sel_err = telemetry_reader.resolve_model_selection(base_model, raw_effort=choice_val, catalog=catalog)
        else:
            sel, sel_err = telemetry_reader.resolve_model_selection(
                choice_val, raw_effort=None, catalog=catalog, current_effort=cur_info.get("effort")
            )
        if sel_err or not sel:
            if cb_id:
                _answer_cb(cb_id, (sel_err or "Invalid selection")[:180])
            return cfg, False
        msg_html, btns = _apply_session_model_choice(det, state, sel, now, catalog)
        if cb_id:
            _answer_cb(cb_id, sel.get("label") or "Updated")
        s_ids = []
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            msg_html,
            buttons=btns,
            reply_to_message_id=int(cb_msg_id) if cb_msg_id else None,
            sent_ids_out=s_ids,
        )
        _record_session_meta(state, s_ids, det, now, kind="inspect")
    elif len(parts) == 2 and parts[0] == "undo":
        ok, msg, u_cfg_changed = jules_actions.apply_undo(parts[1], cfg, state, plugin_data_dir, now_ms=now)
        if cb_id:
            _answer_cb(cb_id, msg[:80])
        if cb_msg_id and send_fn is send_telegram_message:
            edit_telegram_reply_markup(token, paired_chat_id, int(cb_msg_id), [])
        _send_html(send_fn, token, paired_chat_id, html.escape(msg), reply_to_message_id=cb_msg_id)
        return cfg, u_cfg_changed
    elif len(parts) == 3 and parts[0] == "snooze":
        sid_sn = parts[1].strip()
        try:
            mins = max(5, min(720, int(parts[2])))
        except ValueError:
            mins = 15
        state.setdefault("snoozedAlerts", {})[sid_sn] = now + mins * 60 * 1000
        if cb_id:
            _answer_cb(cb_id, f"Snoozed {sid_sn} for {mins}m")
        if cb_msg_id and send_fn is send_telegram_message:
            edit_telegram_reply_markup(token, paired_chat_id, int(cb_msg_id), [])
        _send_html(send_fn, token, paired_chat_id, f"Snoozed alerts for <code>{html.escape(sid_sn)}</code> ({mins}m).", reply_to_message_id=cb_msg_id)
    elif len(parts) == 2 and parts[0] == "arch":
        sid_ar = parts[1].strip()
        ok, res_html = execute_project_action(
            app_data_dir, "archive", sid_ar, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir, hub_rpc_fn=hub_rpc_fn
        )
        if cb_id:
            _answer_cb(cb_id, f"Archived {sid_ar}" if ok else "Failed")
        _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=cb_msg_id)
    elif len(parts) >= 2 and parts[0] == "qact":
        q_name = parts[1].strip().lower()
        q_arg = parts[2].strip() if len(parts) >= 3 else ""
        action_map = {
            "stayawake": {"type": "sleep_guard", "target": "hold", "text": q_arg or "4h"},
            "allowsleep": {"type": "sleep_guard", "target": "allow", "text": ""},
            "bedtime": {"type": "bedtime", "target": "", "text": ""},
            "mute": {"type": "mute", "target": "", "text": q_arg or "2h"},
            "unmute": {"type": "unmute", "target": "", "text": ""},
        }
        q_act = action_map.get(q_name)
        if q_act:
            ok, res_html, q_cfg_ch, undo_id = jules_actions.execute_control_action(q_act, cfg, state, plugin_data_dir, now_ms=now)
            if cb_id:
                _answer_cb(cb_id, "Done" if ok else "Failed")
            u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
            _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=cb_msg_id)
            return cfg, q_cfg_ch
    elif len(parts) == 2 and parts[0] == "cfgp":
        p_name = parts[1].strip().lower()
        try:
            jules_config.apply_preset(cfg, p_name)
        except ValueError as exc:
            if cb_id:
                _answer_cb(cb_id, str(exc)[:80])
            return cfg, False
        atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        reset_chat_workers()
        if cb_id:
            _answer_cb(cb_id, f"Preset: {p_name}")
        _send_html(send_fn, token, paired_chat_id, jules_config.format_prefs_summary_html(cfg), buttons=jules_actions.build_settings_buttons(cfg), reply_to_message_id=cb_msg_id)
        return cfg, True
    elif len(parts) == 2 and parts[0] == "cfgt":
        t_key = parts[1].strip()
        if t_key == "reset":
            jules_config.reset_prefs(cfg)
            atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
            jules_config.invalidate_prefs_cache(plugin_data_dir)
            reset_chat_workers()
            if cb_id:
                _answer_cb(cb_id, "Reset to defaults")
        else:
            try:
                cur_val = bool(jules_config.get_pref(cfg, t_key))
                jules_config.set_pref(cfg, t_key, not cur_val)
            except (KeyError, ValueError) as exc:
                if cb_id:
                    _answer_cb(cb_id, str(exc)[:80])
                return cfg, False
            atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
            jules_config.invalidate_prefs_cache(plugin_data_dir)
            if jules_config.is_worker_pref_key(t_key):
                reset_chat_workers()
            if cb_id:
                _answer_cb(cb_id, f"{t_key} -> {'on' if not cur_val else 'off'}")
        _send_html(send_fn, token, paired_chat_id, jules_config.format_prefs_summary_html(cfg), buttons=jules_actions.build_settings_buttons(cfg), reply_to_message_id=cb_msg_id)
        return cfg, True
    return cfg, False


_EFFORT_BTN_LABELS = {
    "none": "None",
    "low": "Low",
    "medium": "Med",
    "high": "High",
    "xhigh": "XHigh",
    "max": "Max",
}


def _resolve_session_and_args(
    raw_rest: str,
    reply_ctx: dict | None,
    state: dict,
    app_data_dir: Path,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
) -> tuple[dict | None, str]:
    tokens = str(raw_rest or "").split()
    det = None
    arg_tokens = list(tokens)
    if tokens:
        for idx_check in (0, -1):
            cand = tokens[idx_check]
            if re.fullmatch(r"[0-9a-f-]{4,36}", cand, re.IGNORECASE):
                found = telemetry_reader.get_conversation_detail(
                    app_data_dir, cand, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
                )
                if found:
                    det = found
                    arg_tokens = tokens[1:] if idx_check == 0 else tokens[:-1]
                    break
    if det is None:
        fallback_cid = ""
        if reply_ctx and reply_ctx.get("convId"):
            fallback_cid = str(reply_ctx["convId"])
        elif isinstance(state.get("lastActiveSession"), dict) and state["lastActiveSession"].get("convId"):
            fallback_cid = str(state["lastActiveSession"]["convId"])
        elif isinstance(state.get("lastOpsMeta"), dict) and state["lastOpsMeta"].get("convId"):
            fallback_cid = str(state["lastOpsMeta"]["convId"])
        if fallback_cid:
            det = telemetry_reader.get_conversation_detail(
                app_data_dir, fallback_cid, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
            )
    return det, " ".join(arg_tokens).strip()


def _get_session_model_info(
    det: dict,
    state: dict,
    telemetry_dir: Path | None = None,
    catalog: dict | None = None,
) -> dict:
    metrics_map = telemetry_reader.get_chat_metrics_map(telemetry_dir)
    m_entry = metrics_map.get(str(det["id"]).lower()) or (
        {"model": det.get("model"), "savedAtMs": det.get("modelSavedAtMs") or 0} if det.get("model") else None
    )
    eff_model = telemetry_reader.resolve_effective_session_model(
        det["id"], m_entry, state.get("sessionModelOverrides")
    )
    if not eff_model and isinstance(catalog, dict) and isinstance(catalog.get("defaultModel"), dict):
        eff_model = catalog["defaultModel"].get("label") or catalog["defaultModel"].get("modelId")
    return telemetry_reader.parse_model_effort(eff_model, catalog=catalog)


def _build_effort_buttons(short_id: str, levels: list[str], current_effort: str | None) -> list[list[dict]] | None:
    if not levels:
        return None
    row: list[dict] = []
    for lv in levels:
        lbl = _EFFORT_BTN_LABELS.get(lv, lv.title())
        prefix = "✓ " if lv == current_effort else ""
        row.append({"text": f"{prefix}{lbl}", "callback_data": f"seteff:{short_id}:{lv}"})
    return [row[:4], row[4:]] if len(row) > 4 else [row]


def _build_model_buttons(short_id: str, catalog: dict, current_family: str | None) -> list[list[dict]] | None:
    items: list[tuple[str, str]] = []
    for fam_id, fobj in (catalog.get("families") or {}).items():
        items.append((fam_id, str(fobj.get("displayName") or fam_id)))
    for mid, fobj in (catalog.get("fixed") or {}).items():
        items.append((mid, str(fobj.get("label") or mid)))
    if not items:
        return None
    rows: list[list[dict]] = []
    cur_row: list[dict] = []
    for key_id, disp in items:
        cb_data = f"setmod:{short_id}:{key_id}"
        if len(cb_data.encode("utf-8")) > 64:
            continue
        prefix = "✓ " if key_id == current_family else ""
        cur_row.append({"text": f"{prefix}{disp}"[:28], "callback_data": cb_data})
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)
    return rows or None


def _apply_session_model_choice(
    det: dict,
    state: dict,
    sel: dict,
    now_ms: int,
    catalog: dict,
) -> tuple[str, list[list[dict]] | None]:
    _set_session_model_override(state, det["id"], sel, now_ms=now_ms)
    _set_last_active_session(
        state,
        det["id"],
        det["shortId"],
        det.get("title") or det["shortId"],
        det.get("project") or "general",
        now_ms,
    )
    eff_ln = telemetry_reader.format_eff_line(
        sel.get("label") or sel.get("modelId"),
        effort_override=sel.get("effort"),
        catalog=catalog,
        include_model=True,
    )
    pre_blk = f"\n<pre>{html.escape(eff_ln)}</pre>" if eff_ln else ""
    note = "Effort is fixed on this model." if not sel.get("adjustable", True) else "Applies on your next message to this session."
    msg_html = (
        f"✓ <b>{html.escape(str(det.get('title') or det['shortId'])[:50])}</b> "
        f"(<code>{html.escape(det['shortId'])}</code>) → <b>{html.escape(str(sel.get('label') or sel.get('modelId')))}</b>"
        f"{pre_blk}\n{note}"
    )
    btns = _build_effort_buttons(det["shortId"], list(sel.get("levels") or []), sel.get("effort"))
    return msg_html, btns



def _handle_slash_command(
    cmd_token: str,
    text: str,
    cfg: dict,
    cfg_changed: bool,
    state: dict,
    plugin_data_dir: Path,
    app_data_dir: Path,
    now: int,
    token: str,
    paired_chat_id: str,
    user_msg_id: int | None,
    attached_media: dict | None,
    msg_reply_meta: dict | None,
    msg_reply_text: str,
    reply_ctx: dict | None,
    send_fn,
    _remember_session_msg,
    live_hubs_fn=None,
    jules_worker_obj=None,
    telemetry_dir: Path | None = None,
    action_fn=None,
    draft_fn=None,
    config_dir: Path | None = None,
    hub_rpc_fn=None,
    deep_worker_obj=None,
    web_lookup_fn=None,
    send_doc_fn=send_telegram_document,
) -> tuple[bool, dict, bool]:
    if cmd_token == "/status":
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            format_live_status_text(
                app_data_dir,
                plugin_data_dir,
                live_hubs_fn=live_hubs_fn,
                telemetry_dir=telemetry_dir,
                now_ms=now,
                jules_worker_obj=jules_worker_obj,
            ),
        )
        return True, cfg, cfg_changed
    
    if cmd_token in ("/quota", "/pool"):
        if send_fn is send_telegram_message:
            send_chat_action(token, paired_chat_id, "typing")
        pool = telemetry_reader.get_projected_account_pool(telemetry_dir=telemetry_dir, now_ms=now)
        active = next((x for x in (pool.get("items") or []) if x.get("active")), None)
        live_usage = None
        if telemetry_dir is None and (not active or (now - int(active.get("savedAtMs") or 0)) > 120_000):
            live_usage = telemetry_reader.get_live_usage_snapshot()
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            telemetry_reader.format_quota_pool_html(pool, live_usage=live_usage, now_ms=now),
            reply_to_message_id=user_msg_id,
        )
        return True, cfg, cfg_changed
    
    if cmd_token == "/chats":
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            telemetry_reader.format_chats_metrics_text(
                app_data_dir,
                telemetry_dir=telemetry_dir,
                live_hubs_fn=live_hubs_fn,
                plugin_data_dir=plugin_data_dir,
                session_overrides=state.get("sessionModelOverrides"),
            ),
        )
        return True, cfg, cfg_changed
    
    if cmd_token == "/runs":
        _send_html(send_fn, token, paired_chat_id, telemetry_reader.format_runs_html(app_data_dir, plugin_data_dir, live_hubs_fn=live_hubs_fn))
        return True, cfg, cfg_changed
    
    if cmd_token == "/brief":
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            format_brief_html(
                app_data_dir, plugin_data_dir, state, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, now_ms=now
            ),
        )
        return True, cfg, cfg_changed
    
    if cmd_token == "/projects":
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            telemetry_reader.format_projects_html(
                app_data_dir, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir, plugin_data_dir=plugin_data_dir
            ),
            reply_to_message_id=user_msg_id,
        )
        return True, cfg, cfg_changed
    
    if cmd_token == "/tasks":
        parts = text.split(None, 1)
        proj_q = parts[1].strip() if len(parts) > 1 else ""
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            telemetry_reader.format_tasks_html(
                app_data_dir,
                proj_q,
                telemetry_dir=telemetry_dir,
                live_hubs_fn=live_hubs_fn,
                config_dir=config_dir,
                plugin_data_dir=plugin_data_dir,
                session_overrides=state.get("sessionModelOverrides"),
            ),
            reply_to_message_id=user_msg_id,
        )
        return True, cfg, cfg_changed
    
    if cmd_token in ("/inspect", "/last"):
        parts = text.split(None, 1)
        cid_q = parts[1].strip() if len(parts) > 1 else ""
        if not cid_q and reply_ctx and reply_ctx.get("convId"):
            cid_q = str(reply_ctx["convId"])
        if not cid_q and cmd_token == "/last":
            last_act = state.get("lastActiveSession") if isinstance(state.get("lastActiveSession"), dict) else None
            if last_act and last_act.get("convId"):
                cid_q = str(last_act["convId"])
            else:
                recent_list = telemetry_reader.get_conversations_snapshot(
                    app_data_dir, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, limit=1, config_dir=config_dir, plugin_data_dir=plugin_data_dir
                )
                if recent_list:
                    cid_q = str(recent_list[0]["id"])
        if not cid_q:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/inspect &lt;session-id-prefix&gt;</code> (or reply to a session card)", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        s_ids: list[int] = []
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            telemetry_reader.format_inspect_html(
                app_data_dir,
                cid_q,
                telemetry_dir=telemetry_dir,
                live_hubs_fn=live_hubs_fn,
                config_dir=config_dir,
                md_to_html_fn=markdown_to_telegram_html,
                plugin_data_dir=plugin_data_dir,
                session_overrides=state.get("sessionModelOverrides"),
            ),
            reply_to_message_id=user_msg_id,
            sent_ids_out=s_ids,
        )
        det = telemetry_reader.get_conversation_detail(
            app_data_dir, cid_q, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
        )
        _remember_session_msg(s_ids, det, "inspect")
        return True, cfg, cfg_changed
    
    if cmd_token == "/search":
        parts = text.split(None, 1)
        q_str = parts[1].strip() if len(parts) > 1 else ""
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            telemetry_reader.format_search_html(app_data_dir, q_str, config_dir=config_dir),
            reply_to_message_id=user_msg_id,
        )
        return True, cfg, cfg_changed
    
    if cmd_token in ("/effort", "/model"):
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        det, arg_str = _resolve_session_and_args(
            rest,
            reply_ctx,
            state,
            app_data_dir,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
        )
        if not det:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                f"No active session selected. Reply to a session card or pass a session ID prefix (e.g. <code>{cmd_token} high abcd1234</code>).",
                reply_to_message_id=user_msg_id,
            )
            return True, cfg, cfg_changed
        catalog = telemetry_reader.fetch_live_model_catalog(
            app_data_dir, live_hubs_fn=live_hubs_fn, hub_rpc_fn=hub_rpc_fn
        )
        cur_info = _get_session_model_info(det, state, telemetry_dir=telemetry_dir, catalog=catalog)
        if cmd_token == "/effort":
            if not arg_str:
                eff_ln = telemetry_reader.format_eff_line(
                    cur_info.get("label") or cur_info.get("modelId"),
                    effort_override=cur_info.get("effort"),
                    catalog=catalog,
                    include_model=True,
                )
                pre_blk = f"\n<pre>{html.escape(eff_ln)}</pre>" if eff_ln else ""
                if not cur_info.get("adjustable", True):
                    note = "Effort is fixed for this model. Use <code>/model</code> to switch models."
                    btns = None
                else:
                    avail = ", ".join(cur_info.get("supportedEfforts") or [])
                    note = f"Pick an effort level ({html.escape(avail)}) or run <code>/effort &lt;level&gt;</code>:"
                    btns = _build_effort_buttons(det["shortId"], list(cur_info.get("supportedEfforts") or []), cur_info.get("effort"))
                s_ids = []
                _send_html(
                    send_fn,
                    token,
                    paired_chat_id,
                    f"<b>{html.escape(det['title'][:50])}</b> (<code>{html.escape(det['shortId'])}</code>) · {html.escape(str(cur_info.get('label') or 'model'))}{pre_blk}\n{note}",
                    buttons=btns,
                    reply_to_message_id=user_msg_id,
                    sent_ids_out=s_ids,
                )
                _remember_session_msg(s_ids, det, "inspect")
                return True, cfg, cfg_changed
            base_model = cur_info.get("family") or cur_info.get("modelId") or "gemini-4-neon"
            sel, sel_err = telemetry_reader.resolve_model_selection(base_model, raw_effort=arg_str, catalog=catalog)
            if sel_err or not sel:
                btns = _build_effort_buttons(det["shortId"], list(cur_info.get("supportedEfforts") or []), cur_info.get("effort"))
                _send_html(
                    send_fn,
                    token,
                    paired_chat_id,
                    html.escape(sel_err or "Invalid effort."),
                    buttons=btns,
                    reply_to_message_id=user_msg_id,
                )
                return True, cfg, cfg_changed
            msg_html, btns = _apply_session_model_choice(det, state, sel, now, catalog)
            s_ids = []
            _send_html(send_fn, token, paired_chat_id, msg_html, buttons=btns, reply_to_message_id=user_msg_id, sent_ids_out=s_ids)
            _remember_session_msg(s_ids, det, "inspect")
            return True, cfg, cfg_changed

        # /model
        if not arg_str:
            eff_ln = telemetry_reader.format_eff_line(
                cur_info.get("label") or cur_info.get("modelId"),
                effort_override=cur_info.get("effort"),
                catalog=catalog,
                include_model=True,
            )
            pre_blk = f"\n<pre>{html.escape(eff_ln)}</pre>" if eff_ln else ""
            btns = _build_model_buttons(det["shortId"], catalog, cur_info.get("family"))
            s_ids = []
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                f"<b>{html.escape(det['title'][:50])}</b> (<code>{html.escape(det['shortId'])}</code>) · {html.escape(str(cur_info.get('label') or 'model'))}{pre_blk}\nPick a model or run <code>/model &lt;name&gt; [effort]</code>:",
                buttons=btns,
                reply_to_message_id=user_msg_id,
                sent_ids_out=s_ids,
            )
            _remember_session_msg(s_ids, det, "inspect")
            return True, cfg, cfg_changed
        arg_parts = arg_str.split()
        eff_part = None
        model_part = arg_str
        if len(arg_parts) >= 2 and telemetry_reader.normalize_effort_token(arg_parts[-1]):
            eff_part = arg_parts[-1]
            model_part = " ".join(arg_parts[:-1])
        sel, sel_err = telemetry_reader.resolve_model_selection(
            model_part, raw_effort=eff_part, catalog=catalog, current_effort=cur_info.get("effort")
        )
        if sel_err or not sel:
            btns = _build_model_buttons(det["shortId"], catalog, cur_info.get("family"))
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                html.escape(sel_err or "Unknown model."),
                buttons=btns,
                reply_to_message_id=user_msg_id,
            )
            return True, cfg, cfg_changed
        msg_html, btns = _apply_session_model_choice(det, state, sel, now, catalog)
        s_ids = []
        _send_html(send_fn, token, paired_chat_id, msg_html, buttons=btns, reply_to_message_id=user_msg_id, sent_ids_out=s_ids)
        _remember_session_msg(s_ids, det, "inspect")
        return True, cfg, cfg_changed

    if cmd_token == "/new":
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        if not rest:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/new [--model neon|hydrogen|carbon|opus|sonnet|orch] [--effort low|med|high|xhigh] &lt;project&gt; &lt;prompt&gt;</code> (or reply to a session message with <code>/new &lt;prompt&gt;</code>)", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        model_override = None
        effort_override = None
        while True:
            m_flag = re.match(r"^(?:--(model|effort)\s+|(model|effort)=)([a-zA-Z0-9_.-]+)\s*([\s\S]*)$", rest)
            if not m_flag:
                break
            flag_name = (m_flag.group(1) or m_flag.group(2) or "").lower()
            flag_val = m_flag.group(3)
            rest = m_flag.group(4).strip()
            if flag_name == "model":
                model_override = flag_val
            else:
                effort_override = flag_val
        if not rest:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/new [--model name] [--effort level] &lt;project&gt; &lt;prompt&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        split2 = rest.split(None, 1)
        first_tok = split2[0]
        if reply_ctx and reply_ctx.get("project") and not _matches_project_token(first_tok, config_dir=config_dir):
            proj_tgt = str(reply_ctx["project"])
            prompt_body = rest
        elif attached_media and len(split2) == 1 and _matches_project_token(first_tok, config_dir=config_dir):
            proj_tgt, prompt_body = first_tok, ""
        elif len(split2) < 2:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/new [--model name] [--effort level] &lt;project&gt; &lt;prompt&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        else:
            proj_tgt, prompt_body = first_tok, split2[1].strip()
        _, res_html = execute_project_action(
            app_data_dir,
            "new",
            proj_tgt,
            text=prompt_body,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            ref_ctx=reply_ctx,
            state=state,
            now_ms=now,
            model=model_override,
            effort=effort_override,
            attached_media=attached_media,
        )
        _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token in ("/diff", "/files"):
        parts = text.split(None, 1)
        proj_q = parts[1].strip() if len(parts) > 1 else (str(reply_ctx["project"]) if reply_ctx and reply_ctx.get("project") else "")
        mode = "files" if cmd_token == "/files" else "diff"
        diff_limit = int(jules_config.get_pref(cfg, "alerts.diffAttachChars"))
        diff_html, raw_diff, p_name = telemetry_reader.format_git_diff_html(
            app_data_dir, project_query=proj_q, config_dir=config_dir, mode=mode, inline_max_chars=diff_limit
        )
        _send_html(send_fn, token, paired_chat_id, diff_html, reply_to_message_id=user_msg_id)
        if mode == "diff" and raw_diff and len(raw_diff) > diff_limit and callable(send_doc_fn):
            fname = re.sub(r"[^a-zA-Z0-9._-]", "_", p_name or "workspace") + ".diff"
            send_doc_fn(token, paired_chat_id, fname, raw_diff.encode("utf-8"), caption=f"{p_name} full diff", reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/subagents":
        sub_html, subs_list = telemetry_reader.format_subagents_html(app_data_dir, config_dir=config_dir, now_ms=now)
        btns = [[{"text": f"Cancel {s['shortId']} ({s['title'][:18]})", "callback_data": f"subcancel:{s['shortId']}"}] for s in subs_list[:5]] or None
        _send_html(send_fn, token, paired_chat_id, sub_html, buttons=btns, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/web":
        parts = text.split(None, 1)
        q_web = parts[1].strip() if len(parts) > 1 else ""
        if not q_web:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/web &lt;search query&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        if send_fn is send_telegram_message:
            send_chat_action(token, paired_chat_id, "typing")
        hits = (web_lookup_fn or perform_web_lookup)(q_web)
        if not hits:
            _send_html(send_fn, token, paired_chat_id, f"No web results found for <code>{html.escape(q_web[:80])}</code>.", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        lines = [f"<b>Web results for</b> <code>{html.escape(q_web[:80])}</code>:"]
        for h in hits:
            title_h = html.escape(h.get("title") or h["url"])
            url_h = html.escape(h["url"], quote=True)
            lines.append(f'• <a href="{url_h}">{title_h}</a>')
            if h.get("snippet"):
                lines.append(f"\u2003\u21b3 {html.escape(h['snippet'][:240])}")
        _send_html(send_fn, token, paired_chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/remember":
        raw_fact = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        pinned = False
        scope_val = None
        ttl_days = None
        tokens = raw_fact.split()
        idx_tok = 0
        while idx_tok < len(tokens):
            tok = tokens[idx_tok]
            if tok == "--pin":
                pinned = True
                idx_tok += 1
            elif tok == "--scope" and idx_tok + 1 < len(tokens):
                scope_val = tokens[idx_tok + 1]
                idx_tok += 2
            elif tok == "--ttl" and idx_tok + 1 < len(tokens) and tokens[idx_tok + 1].isdigit():
                ttl_days = int(tokens[idx_tok + 1])
                idx_tok += 2
            else:
                break
        fact = " ".join(tokens[idx_tok:]).strip()
        if not fact:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/remember [--pin] [--scope proj] [--ttl days] &lt;rule&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        max_mem = int(jules_config.get_pref(cfg, "memory.maxItems"))
        mem_items = load_jules_memory(plugin_data_dir, now_ms=now, max_items=max_mem)
        if len(mem_items) >= max_mem:
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                f"Memory cap ({max_mem} items) reached. Run <code>/memory</code> and <code>/forget &lt;id&gt;</code> before saving new entries.",
                reply_to_message_id=user_msg_id,
            )
            return True, cfg, cfg_changed
        new_id = secrets.token_hex(2)
        mem_items.append({
            "id": new_id,
            "text": fact[:240],
            "ts": now,
            "pinned": pinned,
            "scope": scope_val,
            "ttl_days": ttl_days,
        })
        save_jules_memory(plugin_data_dir, mem_items, max_items=max_mem)
        reset_chat_workers()
        _send_html(send_fn, token, paired_chat_id, f"Saved memory <code>{new_id}</code>: {html.escape(fact[:180])}", reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/memory":
        mem_items = load_jules_memory(plugin_data_dir)
        if not mem_items:
            _send_html(send_fn, token, paired_chat_id, "No saved memory facts yet. Add one with <code>/remember &lt;fact&gt;</code>.", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        lines = ["<b>Jules persistent memory</b>"]
        for it in mem_items:
            lines.append(f"• <code>{html.escape(it['id'])}</code>: {html.escape(str(it['text'])[:180])}")
        lines.append("\nRemove with <code>/forget &lt;id or keyword&gt;</code>.")
        _send_html(send_fn, token, paired_chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/forget":
        q_mem = text.split(None, 1)[1].strip().lower() if len(text.split(None, 1)) > 1 else ""
        if not q_mem:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/forget &lt;id or keyword&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        mem_items = load_jules_memory(plugin_data_dir)
        kept = [it for it in mem_items if it["id"].lower() != q_mem and q_mem not in str(it["text"]).lower()]
        removed = len(mem_items) - len(kept)
        if removed:
            save_jules_memory(plugin_data_dir, kept)
            reset_chat_workers()
            _send_html(send_fn, token, paired_chat_id, f"Forgot {html.escape(telemetry_reader.format_count(removed, 'memory item'))}.", reply_to_message_id=user_msg_id)
        else:
            _send_html(send_fn, token, paired_chat_id, f"No memory item matched <code>{html.escape(q_mem)}</code>.", reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/remind":
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        if not rest or rest.lower() == "list":
            rems = state.get("userReminders") or []
            if not rems:
                _send_html(send_fn, token, paired_chat_id, "No active reminders. Use <code>/remind 15m check build</code>, <code>/remind 08:30 morning sync</code>, or <code>/remind watch &lt;id&gt; ping me</code>.", reply_to_message_id=user_msg_id)
            else:
                lines = ["<b>Active reminders</b>"]
                for r in rems:
                    if r.get("watchConvId"):
                        lines.append(f"• <code>{html.escape(r['id'])}</code>: on <code>{html.escape(r['watchConvId'][:8])}</code> stop - {html.escape(r['text'])}")
                    else:
                        left_m = max(1, round((int(r.get("dueAtMs") or now) - now) / 60000))
                        lines.append(f"• <code>{html.escape(r['id'])}</code>: in {left_m}m - {html.escape(r['text'])}")
                _send_html(send_fn, token, paired_chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        rem_id = secrets.token_hex(2)
        m_watch = re.match(r"^watch\s+([0-9a-f-]{4,36})(?:\s+([\s\S]+))?$", rest, re.IGNORECASE)
        m_dur = re.match(r"^(\d+)\s*([mh]?)\s+([\s\S]+)$", rest, re.IGNORECASE)
        m_clock = re.match(r"^(\d{1,2}):(\d{2})\s+([\s\S]+)$", rest)
        if m_watch:
            det = telemetry_reader.get_conversation_detail(
                app_data_dir, m_watch.group(1), telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
            )
            if not det:
                _send_html(send_fn, token, paired_chat_id, f"Session <code>{html.escape(m_watch.group(1))}</code> not found.", reply_to_message_id=user_msg_id)
                return True, cfg, cfg_changed
            note = (m_watch.group(2) or f"{det['title'][:40]} finished").strip()
            state.setdefault("userReminders", []).append({"id": rem_id, "watchConvId": det["id"], "text": note[:180], "createdAtMs": now})
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                _pick_variant("watch_set", _V_WATCH_SET, sid=html.escape(det["shortId"]), title=html.escape(det["title"][:45]), note=html.escape(note[:120])),
                reply_to_message_id=user_msg_id,
            )
        elif m_clock:
            hh, mm, note = int(m_clock.group(1)), int(m_clock.group(2)), m_clock.group(3).strip()
            if hh > 23 or mm > 59:
                _send_html(send_fn, token, paired_chat_id, "Invalid clock time (use <code>HH:MM</code>).", reply_to_message_id=user_msg_id)
                return True, cfg, cfg_changed
            lt = time.localtime(now / 1000.0)
            target_ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst)) * 1000
            if target_ts <= now:
                target_ts += 24 * 3600 * 1000
            state.setdefault("userReminders", []).append({"id": rem_id, "dueAtMs": int(target_ts), "text": note[:180], "createdAtMs": now})
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                _pick_variant("remind_set", _V_REMIND_SET, rem_id=rem_id, when=f"{hh:02d}:{mm:02d}", note=html.escape(note[:120])),
                reply_to_message_id=user_msg_id,
            )
        elif m_dur:
            val, unit, note = int(m_dur.group(1)), (m_dur.group(2) or "m").lower(), m_dur.group(3).strip()
            mins = max(1, min(1440, val * 60 if unit == "h" else val))
            state.setdefault("userReminders", []).append({"id": rem_id, "dueAtMs": now + mins * 60_000, "text": note[:180], "createdAtMs": now})
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                _pick_variant("remind_set", _V_REMIND_SET, rem_id=rem_id, when=f"{mins}m", note=html.escape(note[:120])),
                reply_to_message_id=user_msg_id,
            )
        else:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/remind 15m check tests</code>, <code>/remind 08:30 review PR</code>, or <code>/remind watch &lt;id&gt; [note]</code>", reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/send":
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        if not rest:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/send &lt;id-prefix&gt; &lt;message&gt;</code> (or reply to a session card with <code>/send &lt;message&gt;</code>)", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        split2 = rest.split(None, 1)
        first_tok = split2[0]
        resolved_first = (
            telemetry_reader.get_conversation_detail(
                app_data_dir, first_tok, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
            )
            if (len(split2) == 2 and re.fullmatch(r"[0-9a-f-]{6,36}", first_tok, re.IGNORECASE))
            else None
        )
        if resolved_first and len(split2) == 2:
            sess_tgt, msg_body = first_tok, split2[1].strip()
        elif reply_ctx and reply_ctx.get("convId"):
            sess_tgt, msg_body = str(reply_ctx["convId"]), rest
        elif len(split2) >= 2:
            sess_tgt, msg_body = first_tok, split2[1].strip()
        elif attached_media and len(split2) == 1 and re.fullmatch(r"[0-9a-f-]{6,36}", first_tok, re.IGNORECASE):
            sess_tgt, msg_body = first_tok, ""
        else:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/send &lt;id-prefix&gt; &lt;message&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        _, res_html = execute_project_action(
            app_data_dir,
            "send",
            sess_tgt,
            text=msg_body,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            ref_ctx=reply_ctx,
            state=state,
            now_ms=now,
            attached_media=attached_media,
        )
        _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token in ("/cancel", "/archive", "/unarchive", "/pin", "/unpin"):
        parts = text.split(None, 1)
        cid_q = parts[1].strip() if len(parts) > 1 else ""
        if not cid_q and reply_ctx and reply_ctx.get("convId"):
            cid_q = str(reply_ctx["convId"])
        if not cid_q:
            _send_html(send_fn, token, paired_chat_id, f"Usage: <code>{html.escape(cmd_token)} &lt;id-prefix&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        _, res_html = execute_project_action(
            app_data_dir,
            cmd_token.lstrip("/"),
            cid_q,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            ref_ctx=reply_ctx,
        )
        _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/rename":
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        if not rest:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/rename &lt;id-prefix&gt; &lt;new title&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        split2 = rest.split(None, 1)
        first_tok = split2[0]
        if len(split2) >= 2 and re.fullmatch(r"[0-9a-f-]{6,36}", first_tok, re.IGNORECASE):
            sess_tgt, new_title = first_tok, split2[1].strip()
        elif reply_ctx and reply_ctx.get("convId"):
            sess_tgt, new_title = str(reply_ctx["convId"]), rest
        elif len(split2) >= 2:
            sess_tgt, new_title = first_tok, split2[1].strip()
        else:
            _send_html(send_fn, token, paired_chat_id, "Usage: <code>/rename &lt;id-prefix&gt; &lt;new title&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        _, res_html = execute_project_action(
            app_data_dir,
            "rename",
            sess_tgt,
            text=new_title,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            ref_ctx=reply_ctx,
        )
        _send_html(send_fn, token, paired_chat_id, res_html, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    
    if cmd_token == "/jules":
        parts = text.split(None, 1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        worker = jules_worker_obj or get_shared_jules_worker(plugin_data_dir)
        if arg == "off":
            cfg["julesVoice"] = False
            worker.close()
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                "Jules AI phrasing is paused (<code>0</code> tokens used). Fast commands like <code>/status</code> and <code>/pool</code> still work normally.",
            )
            return True, cfg, True
        if arg == "on":
            cfg["julesVoice"] = True
            _send_html(send_fn, token, paired_chat_id, "Jules AI voice is back on!")
            return True, cfg, True
        if arg == "reset":
            worker.close()
            _send_html(send_fn, token, paired_chat_id, "Started a fresh Jules session for you.")
            return True, cfg, cfg_changed
        mode_s = "on" if cfg.get("julesVoice", True) else "off"
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            f"Jules voice is currently <code>{mode_s}</code>. Switch with <code>/jules on</code>, <code>/jules off</code>, or <code>/jules reset</code>.",
        )
        return True, cfg, cfg_changed
    
    if cmd_token in ("/pause", "/mute"):
        parts = text.split(None, 1)
        mins = 60
        if len(parts) > 1:
            try:
                mins = max(1, min(1440, int(parts[1].strip())))
            except ValueError:
                mins = 60
        state["mutedUntilMs"] = now + mins * 60 * 1000
        _send_html(
            send_fn,
            token,
            paired_chat_id,
            f"Got it - non-urgent alerts are paused for <code>{mins}m</code>. If an agent needs a clarification reply, I'll still forward it.",
        )
        return True, cfg, cfg_changed
    
    if cmd_token in ("/resume", "/unmute"):
        state["mutedUntilMs"] = 0
        _send_html(send_fn, token, paired_chat_id, "Welcome back! Notifications are turned back on.")
        return True, cfg, cfg_changed
    
    if cmd_token == "/settings":
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        if not rest or rest.lower() == "show":
            _send_html(send_fn, token, paired_chat_id, jules_config.format_prefs_summary_html(cfg), buttons=jules_actions.build_settings_buttons(cfg), reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        sub_toks = rest.split(None, 2)
        sub_cmd = sub_toks[0].lower()
        if sub_cmd == "keys":
            _send_html(send_fn, token, paired_chat_id, jules_config.format_prefs_keys_html(), reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        if sub_cmd == "set" and len(sub_toks) >= 3:
            ok, res_html, s_cfg_ch, undo_id = jules_actions.execute_control_action(
                {"type": "set_pref", "target": sub_toks[1], "text": sub_toks[2]}, cfg, state, plugin_data_dir, now_ms=now
            )
            u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
            _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
            return True, cfg, (cfg_changed or s_cfg_ch)
        if sub_cmd == "preset" and len(sub_toks) >= 2:
            ok, res_html, s_cfg_ch, undo_id = jules_actions.execute_control_action(
                {"type": "apply_preset", "target": sub_toks[1], "text": ""}, cfg, state, plugin_data_dir, now_ms=now
            )
            u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
            _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
            return True, cfg, (cfg_changed or s_cfg_ch)
        if sub_cmd == "save-preset" and len(sub_toks) >= 2:
            try:
                desc = sub_toks[2] if len(sub_toks) >= 3 else "Custom saved preset"
                saved = jules_config.save_custom_preset(cfg, sub_toks[1], description=desc)
                atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
                jules_config.invalidate_prefs_cache(plugin_data_dir)
                _send_html(send_fn, token, paired_chat_id, f"Saved custom preset <code>{html.escape(saved)}</code>.", reply_to_message_id=user_msg_id)
                return True, cfg, True
            except ValueError as exc:
                _send_html(send_fn, token, paired_chat_id, html.escape(str(exc)), reply_to_message_id=user_msg_id)
                return True, cfg, cfg_changed
        if sub_cmd == "reset":
            key_arg = sub_toks[1] if len(sub_toks) >= 2 else ""
            ok, res_html, s_cfg_ch, undo_id = jules_actions.execute_control_action(
                {"type": "reset_prefs", "target": key_arg or "all", "text": ""}, cfg, state, plugin_data_dir, now_ms=now
            )
            u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
            _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
            return True, cfg, (cfg_changed or s_cfg_ch)
        _send_html(send_fn, token, paired_chat_id, "Usage: <code>/settings [keys | set &lt;key&gt; &lt;val&gt; | preset &lt;name&gt; | save-preset &lt;name&gt; | reset [key]]</code>", reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed

    if cmd_token == "/stayawake":
        arg_s = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else "4h"
        mode = "hold_nodisplay" if "nodisplay" in arg_s.lower() or "screen_off" in arg_s.lower() else "hold"
        dur_s = re.sub(r"\b(?:nodisplay|screen_off)\b", "", arg_s, flags=re.IGNORECASE).strip() or "4h"
        ok, res_html, _, undo_id = jules_actions.execute_control_action(
            {"type": "sleep_guard", "target": mode, "text": dur_s}, cfg, state, plugin_data_dir, now_ms=now
        )
        u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
        _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed

    if cmd_token == "/allowsleep":
        ok, res_html, _, undo_id = jules_actions.execute_control_action(
            {"type": "sleep_guard", "target": "allow", "text": ""}, cfg, state, plugin_data_dir, now_ms=now
        )
        u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
        _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed

    if cmd_token == "/bedtime":
        arg_b = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        ok, res_html, b_cfg_ch, undo_id = jules_actions.execute_control_action(
            {"type": "bedtime", "target": arg_b, "text": ""}, cfg, state, plugin_data_dir, now_ms=now
        )
        u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
        _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
        return True, cfg, (cfg_changed or b_cfg_ch)

    if cmd_token == "/focus":
        arg_f = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        f_toks = arg_f.split(None, 1)
        f_proj = f_toks[0] if f_toks else ""
        f_dur = f_toks[1] if len(f_toks) > 1 else ""
        ok, res_html, _, undo_id = jules_actions.execute_control_action(
            {"type": "focus", "target": f_proj, "text": f_dur}, cfg, state, plugin_data_dir, now_ms=now
        )
        u_btns = [[{"text": "Undo", "callback_data": f"undo:{undo_id}"}]] if ok and undo_id else None
        _send_html(send_fn, token, paired_chat_id, res_html, buttons=u_btns, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed

    if cmd_token == "/history":
        log = state.get("recentActions") or []
        if not log:
            _send_html(send_fn, token, paired_chat_id, "No recent Jules actions recorded yet.", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        lines = ["<b>Recent Jules actions</b>"]
        for item in reversed(log[-12:]):
            ts_ms = int(item.get("ts") or 0)
            lt = time.localtime(ts_ms / 1000.0) if ts_ms > 0 else None
            t_lbl = f"{lt.tm_hour:02d}:{lt.tm_min:02d}" if lt else "--:--"
            lines.append(f"• <code>{t_lbl}</code> [{html.escape(str(item.get('type') or ''))}] {html.escape(str(item.get('summary') or ''))}")
        _send_html(send_fn, token, paired_chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed

    if cmd_token == "/help":
        _send_html(send_fn, token, paired_chat_id, _format_help_html())
        return True, cfg, cfg_changed
    
    if cmd_token in ("/ask", "/deep"):
        is_deep_cmd = cmd_token == "/deep"
        parts = text.split(None, 1)
        query_text = parts[1].strip() if len(parts) > 1 else ""
        if not query_text:
            _send_html(send_fn, token, paired_chat_id, f"Usage: <code>{cmd_token} &lt;question about sessions, quotas, or runs&gt;</code>", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        use_deep = is_deep_cmd or bool(_DEEP_ESCALATE_RE.search(query_text))
        worker = (deep_worker_obj or get_shared_deep_jules_worker(plugin_data_dir)) if (use_deep and jules_worker_obj is None) else (jules_worker_obj or get_shared_jules_worker(plugin_data_dir))
        if not cfg.get("julesVoice", True):
            _send_html(send_fn, token, paired_chat_id, "Jules AI is paused. Run <code>/jules on</code> or use <code>/status</code>, <code>/pool</code>, <code>/chats</code>.", reply_to_message_id=user_msg_id)
            return True, cfg, cfg_changed
        early_act = action_fn or (send_chat_action if send_fn is send_telegram_message else None)
        if early_act:
            try:
                early_act(token, paired_chat_id, "typing")
            except Exception:
                pass
        reply_to_meta = msg_reply_meta or reply_ctx
        ctx = telemetry_reader.build_compact_jules_context(
            app_data_dir,
            plugin_data_dir,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            query_text=query_text,
            reply_to_meta=reply_to_meta,
            deep=use_deep,
        )
        if attached_media:
            ctx["attachedMedia"] = attached_media
        ok, _ = _run_jules_chat_with_feedback(
            worker,
            query_text,
            ctx,
            token,
            paired_chat_id,
            user_msg_id,
            send_fn,
            state=state,
            now_ms=now,
            reply_to_text=msg_reply_text,
            reply_to_meta=reply_to_meta,
            action_fn=action_fn,
            draft_fn=draft_fn,
            app_data_dir=app_data_dir,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            memory_text=format_memory_prompt(
                plugin_data_dir,
                limit=int(jules_config.get_pref(cfg, "memory.promptLimit")),
                max_items=int(jules_config.get_pref(cfg, "memory.maxItems")),
            ),
            web_lookup_fn=web_lookup_fn,
            cfg=cfg,
            plugin_data_dir=plugin_data_dir,
        )
        if not ok:
            reason = html.escape(str(worker.last_skip_reason or getattr(worker, "last_error", None) or "worker unavailable"))
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                f"I'm in fast command mode right now ({reason}), so AI chat is skipped. Use quick buttons below or <code>/status</code>, <code>/pool</code>, <code>/tasks</code>.",
                buttons=jules_actions.build_brake_quick_buttons(),
                reply_to_message_id=user_msg_id,
            )
        return True, cfg, cfg_changed
    return False, cfg, cfg_changed


def _handle_pending_question_reply(
    target_req_id: str,
    awaiting_qi: int | None,
    text: str,
    cfg: dict,
    cfg_changed: bool,
    state: dict,
    plugin_data_dir: Path,
    app_data_dir: Path,
    now: int,
    token: str,
    paired_chat_id: str,
    user_msg_id: int | None,
    worker,
    jules_enabled: bool,
    send_fn,
    action_fn=None,
    live_hubs_fn=None,
    hub_rpc_fn=None,
) -> tuple[bool, dict, bool]:
    req_path = safe_child_path(plugin_data_dir / "tg_requests", target_req_id)
    req_data = (read_json_safe(req_path) or {}) if req_path else {}
    is_perm = req_data.get("kind") == "permission"
    questions = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
    decision_text = text
    user_ack = None
    user_ack_html = None
    choice_idx = None
    if not is_perm and _is_cancel_question_reply(text):
        ok_c, ans_c = _complete_question_request(
            plugin_data_dir,
            app_data_dir,
            target_req_id,
            "Cancelled via Telegram",
            "telegram_text",
            cancelled=True,
            bot_token=token if send_fn is send_telegram_message else None,
            chat_id=paired_chat_id,
            now_ms=now,
            live_hubs_fn=live_hubs_fn,
            hub_rpc_fn=hub_rpc_fn,
        )
        state["awaitingOther"] = None
        if ok_c:
            _send_html(send_fn, token, paired_chat_id, html.escape(_pick_variant("cancel_prompt", _V_CANCEL_PROMPT), quote=False), reply_to_message_id=user_msg_id)
        else:
            _send_reply(send_fn, token, paired_chat_id, ans_c, reply_to_message_id=user_msg_id)
        return True, cfg, cfg_changed
    resolved_draft = None
    resolved_custom = None
    if is_perm:
        low_t = text.strip().lower()
        is_allow = bool(
            re.fullmatch(r"(?:allow(?:\s+once)?|yes|y|ok|okay|approve|approved|go\s+ahead|proceed|sure|1)", low_t)
        )
        is_deny = bool(
            re.fullmatch(r"(?:deny|no|n|block|stop|cancel|reject|nope|2)", low_t)
        )
        if is_allow and not is_deny:
            decision_text = "Allow once"
            choice_idx = 0
            user_ack = _pick_variant("perm_allow", _V_PERM_ALLOW)
        else:
            decision_text = "Deny"
            choice_idx = 1
            user_ack = _pick_variant("perm_deny", _V_PERM_DENY) if is_deny else "Didn't catch a clear yes, so I kept it blocked."
    elif awaiting_qi is not None and 0 <= awaiting_qi < len(questions):
        draft = req_data.setdefault("draftAnswers", {})
        custom = req_data.setdefault("draftCustom", {})
        custom[str(awaiting_qi)] = text.strip()
        draft.pop(str(awaiting_qi), None)
        req_data.pop("awaitingOtherFor", None)
        state["awaitingOther"] = None
        new_btns = _rebuild_question_buttons(req_data)
        req_data["telegramButtons"] = new_btns
        if req_path:
            atomic_write_json(req_path, req_data)
        agent_ans, recap_html, missing = _format_collected_answers(req_data)
        if not missing and agent_ans:
            decision_text = agent_ans
            user_ack_html = recap_html
            resolved_draft = draft
            resolved_custom = custom
        else:
            orig_mid = req_data.get("telegramMessageId")
            if orig_mid and send_fn is send_telegram_message:
                edit_telegram_reply_markup(token, paired_chat_id, int(orig_mid), new_btns)
            miss_str = _format_oxford_list([f"Q{m + 1}" for m in missing[:4]])
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                f"✓ <b>Q{awaiting_qi + 1}</b>: {html.escape(text.strip()[:120])}\n"
                + _pick_variant("partial_save", _V_PARTIAL_SAVE, missing=html.escape(miss_str)),
                reply_to_message_id=user_msg_id,
            )
            return True, cfg, cfg_changed
    elif questions:
        parsed_sh = _parse_numbered_question_answers(
            text,
            questions,
            existing_draft=req_data.get("draftAnswers"),
            existing_custom=req_data.get("draftCustom"),
        )
        if parsed_sh:
            sh_draft, sh_custom = parsed_sh
            req_data["draftAnswers"] = sh_draft
            req_data["draftCustom"] = sh_custom
            agent_ans, recap_html, missing = _format_collected_answers(req_data)
            if not missing and agent_ans:
                decision_text = agent_ans
                user_ack_html = recap_html
                resolved_draft = sh_draft
                resolved_custom = sh_custom
            elif agent_ans:
                if req_path:
                    new_btns = _rebuild_question_buttons(req_data)
                    req_data["telegramButtons"] = new_btns
                    atomic_write_json(req_path, req_data)
                    orig_mid = req_data.get("telegramMessageId")
                    if orig_mid and send_fn is send_telegram_message:
                        edit_telegram_reply_markup(token, paired_chat_id, int(orig_mid), new_btns)
                miss_str = _format_oxford_list([f"Q{m + 1}" for m in missing[:4]])
                _send_html(
                    send_fn,
                    token,
                    paired_chat_id,
                    _pick_variant("partial_save", _V_PARTIAL_SAVE, missing=f"<b>{html.escape(miss_str)}</b>"),
                    reply_to_message_id=user_msg_id,
                )
                return True, cfg, cfg_changed
        if user_ack_html is None and jules_enabled:
            q_sum = str(req_data.get("questionSummary") or req_data.get("telegramText") or "")
            opts = req_data.get("flatOptions") if isinstance(req_data.get("flatOptions"), list) else []
            act_fn = action_fn or (send_chat_action if send_fn is send_telegram_message else None)
            if act_fn:
                with _TypingHeartbeat(act_fn, token, paired_chat_id):
                    interp = worker.interpret_reply(q_sum, opts, text, questions=questions)
            else:
                interp = worker.interpret_reply(q_sum, opts, text, questions=questions)
            if interp:
                user_ack, decision_text = interp
    elif jules_enabled:
        q_sum = str(req_data.get("questionSummary") or req_data.get("telegramText") or "")
        opts = req_data.get("flatOptions") if isinstance(req_data.get("flatOptions"), list) else []
        act_fn = action_fn or (send_chat_action if send_fn is send_telegram_message else None)
        if act_fn:
            with _TypingHeartbeat(act_fn, token, paired_chat_id):
                interp = worker.interpret_reply(q_sum, opts, text)
        else:
            interp = worker.interpret_reply(q_sum, opts, text)
        if interp:
            user_ack, decision_text = interp
    ok, answer = _complete_question_request(
        plugin_data_dir,
        app_data_dir,
        target_req_id,
        decision_text,
        "telegram_text",
        draft=resolved_draft,
        custom=resolved_custom,
        choice_index=choice_idx,
        bot_token=token if send_fn is send_telegram_message else None,
        chat_id=paired_chat_id,
        now_ms=now,
        live_hubs_fn=live_hubs_fn,
        hub_rpc_fn=hub_rpc_fn,
    )
    state["awaitingOther"] = None
    if ok:
        if user_ack_html:
            _send_html(send_fn, token, paired_chat_id, user_ack_html, reply_to_message_id=user_msg_id)
        else:
            _send_reply(send_fn, token, paired_chat_id, user_ack or f"Passed that back: {answer[:140]}", reply_to_message_id=user_msg_id)
    else:
        _send_reply(send_fn, token, paired_chat_id, answer if "already" in answer.lower() else f"Could not apply reply ({answer}).", reply_to_message_id=user_msg_id)
    return True, cfg, cfg_changed
    return False, cfg, cfg_changed


def _handle_free_text_routing(
    text: str,
    cfg: dict,
    cfg_changed: bool,
    state: dict,
    plugin_data_dir: Path,
    app_data_dir: Path,
    now: int,
    token: str,
    paired_chat_id: str,
    user_msg_id: int | None,
    attached_media: dict | None,
    msg_reply_id: str,
    msg_reply_text: str,
    msg_reply_meta: dict | None,
    reply_to_text: str,
    reply_ctx: dict | None,
    worker,
    send_fn,
    live_hubs_fn=None,
    jules_worker_obj=None,
    telemetry_dir: Path | None = None,
    action_fn=None,
    draft_fn=None,
    config_dir: Path | None = None,
    hub_rpc_fn=None,
    deep_worker_obj=None,
    web_lookup_fn=None,
) -> tuple[dict, bool]:
    def _record_jules_msg_ids(msg_ids: list[int], meta_src: dict | None = None) -> None:
        if not msg_ids:
            return
        m_map = state.setdefault("messageToMeta", {})
        for mid in msg_ids:
            entry: dict = {"type": "jules_chat", "ts": now}
            if isinstance(meta_src, dict) and meta_src.get("convId"):
                entry.update({
                    "convId": str(meta_src["convId"]),
                    "shortId": str(meta_src.get("shortId") or str(meta_src["convId"])[:8]),
                    "title": str(meta_src.get("title") or "")[:80],
                    "project": str(meta_src.get("project") or "general"),
                })
            m_map[str(mid)] = entry

    reply_meta_type = str((msg_reply_meta or {}).get("type") or "").strip().lower()
    replying_to_jules = bool(msg_reply_id) and (
        reply_meta_type == "jules_chat"
        or (not reply_meta_type and reply_ctx is None)
    )
    talking_to_jules = _is_addressing_jules(text)
    meta_or_cmd = _is_meta_ops_or_session_cmd(text)

    intent = _classify_jules_message(
        text,
        reply_to_text=reply_to_text,
        last_ops_at_ms=int(state.get("lastOpsTurnAtMs") or 0),
        now_ms=now,
    )
    if intent == "greeting" and not attached_media:
        g_ids: list[int] = []
        _send_reply(
            send_fn,
            token,
            paired_chat_id,
            _pick_variant("greeting", _V_GREETINGS),
            reply_to_message_id=user_msg_id,
            sent_ids_out=g_ids,
        )
        _record_jules_msg_ids(g_ids)
        return cfg, cfg_changed
    if intent == "ack" and not attached_media:
        a_ids: list[int] = []
        _send_reply(
            send_fn,
            token,
            paired_chat_id,
            _pick_variant("ack", _V_ACKS),
            reply_to_message_id=user_msg_id,
            sent_ids_out=a_ids,
        )
        _record_jules_msg_ids(a_ids)
        return cfg, cfg_changed

    # Direct-forward project messages unless user addressed Jules, replied to a Jules message, or asked Antigravity meta-ops.
    if not talking_to_jules and not replying_to_jules and not meta_or_cmd:
        fwd_meta = None
        if reply_ctx and reply_ctx.get("convId") and reply_meta_type != "jules_chat":
            fwd_meta = reply_ctx
        else:
            focus_obj = state.get("focusProject")
            focus_proj = ""
            if isinstance(focus_obj, dict) and focus_obj.get("project"):
                f_until = focus_obj.get("untilMs")
                if not f_until or now < int(f_until):
                    focus_proj = str(focus_obj["project"]).strip().lower()
            if focus_proj:
                convs = telemetry_reader.get_conversations_snapshot(
                    app_data_dir, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, limit=15
                )
                hit = next((c for c in convs if focus_proj in str(c.get("project") or "").lower()), None)
                if hit:
                    fwd_meta = {"convId": hit["id"], "shortId": hit["id"][:8], "title": hit.get("title") or "", "project": hit.get("project") or ""}
            if not fwd_meta and isinstance(state.get("lastActiveSession"), dict) and state["lastActiveSession"].get("convId"):
                fwd_meta = state["lastActiveSession"]
            elif not fwd_meta and isinstance(state.get("lastOpsMeta"), dict) and state["lastOpsMeta"].get("convId"):
                fwd_meta = state["lastOpsMeta"]
        if fwd_meta and fwd_meta.get("convId"):
            if not (reply_ctx and reply_ctx.get("convId")) and _mentions_foreign_project_query(
                text, str(fwd_meta.get("project") or ""), config_dir=config_dir
            ):
                fwd_meta = None
        if fwd_meta and fwd_meta.get("convId"):
            fwd_cid = str(fwd_meta["convId"])
            if not attached_media:
                sg_live = read_json_safe(plugin_data_dir / "sleep_guard_state.json") or {}
                pq_map = sg_live.get("pendingQuestions") if isinstance(sg_live.get("pendingQuestions"), dict) else {}
                pq_entry = next(
                    (
                        (k, v)
                        for k, v in pq_map.items()
                        if isinstance(v, dict) and str(v.get("convId") or "").lower() == fwd_cid.lower()
                    ),
                    None,
                )
                if pq_entry is None and not (reply_ctx and reply_ctx.get("convId")) and len(pq_map) == 1:
                    sole_k, sole_v = next(iter(pq_map.items()))
                    if isinstance(sole_v, dict) and sole_v.get("convId"):
                        pq_entry = (sole_k, sole_v)
                target_pq_cid = str((pq_entry[1] if pq_entry else {}).get("convId") or fwd_cid)
                looks_like_q_reply = (
                    _is_cancel_question_reply(text)
                    or bool(re.search(r"\bq\s*[1-8]\b", text, re.IGNORECASE))
                    or bool(
                        re.search(
                            r"\b(?:1st|2nd|3rd|[4-8]th|first|second|third|fourth|fifth|option\s*\d+|all\s+rec)\b",
                            text,
                            re.IGNORECASE,
                        )
                    )
                    or bool(
                        re.fullmatch(
                            r"(?:(?:say|pick|choose|select|use)\s+)?\d+(?:\s*(?:,|&|\+|and)\s*\d+)*",
                            text.strip(),
                            re.IGNORECASE,
                        )
                    )
                )
                if pq_entry is not None or looks_like_q_reply:
                    pq_call_id = pq_entry[0] if pq_entry else ""
                    pq_item = pq_entry[1] if pq_entry else {}
                    qs_live = pq_item.get("questions") if isinstance(pq_item.get("questions"), list) else []
                    if not qs_live:
                        fetched_q, _, step_q, spec_qs = _find_waiting_ask_step(
                            app_data_dir, target_pq_cid, live_hubs_fn=live_hubs_fn, rpc_fn=hub_rpc_fn
                        )
                        has_waiting_q = bool(fetched_q and step_q is not None)
                        qs_live = _spec_to_simple_questions(spec_qs) if has_waiting_q else []
                    else:
                        has_waiting_q = True
                    if has_waiting_q:
                        if _is_cancel_question_reply(text):
                            ok_d, err_d = _submit_desktop_ask_interaction(
                                app_data_dir,
                                target_pq_cid,
                                cancelled=True,
                                live_hubs_fn=live_hubs_fn,
                                rpc_fn=hub_rpc_fn,
                            )
                            if ok_d:
                                _clear_pending_question_entry(plugin_data_dir, pq_call_id)
                                if pq_call_id:
                                    dq_id = _desktop_q_req_id(pq_call_id)
                                    dq_resp = safe_child_path(plugin_data_dir / "tg_responses", dq_id)
                                    if dq_resp and not dq_resp.exists():
                                        resolve_request_response(
                                            plugin_data_dir,
                                            dq_id,
                                            "Cancelled via Telegram",
                                            "telegram_text",
                                            bot_token=token if send_fn is send_telegram_message else None,
                                            chat_id=paired_chat_id,
                                            now_ms=now,
                                        )
                                _send_html(
                                    send_fn,
                                    token,
                                    paired_chat_id,
                                    html.escape(_pick_variant("cancel_prompt", _V_CANCEL_PROMPT), quote=False),
                                    reply_to_message_id=user_msg_id,
                                )
                                return cfg, cfg_changed
                        elif qs_live:
                            parsed_pq = _parse_numbered_question_answers(text, qs_live)
                            if parsed_pq:
                                pq_draft, pq_custom = parsed_pq
                                tmp_req = {"questions": qs_live, "draftAnswers": pq_draft, "draftCustom": pq_custom}
                                agent_ans, recap_html, missing = _format_collected_answers(tmp_req)
                                if not missing and agent_ans:
                                    ok_d, err_d = _submit_desktop_ask_interaction(
                                        app_data_dir,
                                        target_pq_cid,
                                        draft=pq_draft,
                                        custom=pq_custom,
                                        live_hubs_fn=live_hubs_fn,
                                        rpc_fn=hub_rpc_fn,
                                    )
                                    if ok_d:
                                        _clear_pending_question_entry(plugin_data_dir, pq_call_id)
                                        if pq_call_id:
                                            dq_id = _desktop_q_req_id(pq_call_id)
                                            dq_req_p = safe_child_path(plugin_data_dir / "tg_requests", dq_id)
                                            if dq_req_p and dq_req_p.exists():
                                                resolve_request_response(
                                                    plugin_data_dir,
                                                    dq_id,
                                                    agent_ans,
                                                    "telegram_text",
                                                    bot_token=token if send_fn is send_telegram_message else None,
                                                    chat_id=paired_chat_id,
                                                    now_ms=now,
                                                )
                                        _send_html(send_fn, token, paired_chat_id, recap_html, reply_to_message_id=user_msg_id)
                                        return cfg, cfg_changed
                                elif agent_ans:
                                    dq_id = _desktop_q_req_id(pq_call_id or f"{target_pq_cid}_{now}")
                                    dq_req_p = safe_child_path(plugin_data_dir / "tg_requests", dq_id)
                                    dq_rec = {
                                        "reqId": dq_id,
                                        "mode": "desktop_interaction",
                                        "kind": "question",
                                        "convId": target_pq_cid,
                                        "callId": pq_call_id,
                                        "title": str(pq_item.get("title") or fwd_meta.get("title") or ""),
                                        "subagentLabel": str(pq_item.get("subagentLabel") or ""),
                                        "project": str(pq_item.get("project") or fwd_meta.get("project") or "workspace"),
                                        "questionSummary": str(pq_item.get("summary") or ""),
                                        "questions": qs_live,
                                        "draftAnswers": pq_draft,
                                        "draftCustom": pq_custom,
                                        "createdAtMs": int(pq_item.get("createdAtMs") or now),
                                        "expiresAtMs": now + 6 * 3600 * 1000,
                                        "dispatchBySidecar": False,
                                    }
                                    btns = _rebuild_question_buttons(dq_rec)
                                    dq_rec["telegramButtons"] = btns
                                    miss_str = _format_oxford_list([f"Q{m + 1}" for m in missing[:4]])
                                    part_ids: list[int] = []
                                    sent_p = _send_html(
                                        send_fn,
                                        token,
                                        paired_chat_id,
                                        _pick_variant("partial_save", _V_PARTIAL_SAVE, missing=f"<b>{html.escape(miss_str)}</b>"),
                                        buttons=btns,
                                        reply_to_message_id=user_msg_id,
                                        sent_ids_out=part_ids,
                                    )
                                    if not part_ids and isinstance(sent_p, dict) and sent_p.get("message_id") is not None:
                                        part_ids.append(int(sent_p["message_id"]))
                                    if part_ids:
                                        dq_rec["telegramMessageId"] = part_ids[-1]
                                        state.setdefault("messageToReq", {})[str(part_ids[-1])] = {"reqId": dq_id, "ts": now}
                                    if dq_req_p:
                                        atomic_write_json(dq_req_p, dq_rec)
                                    return cfg, cfg_changed
            ok_fwd, res_html = execute_project_action(
                app_data_dir,
                "send",
                fwd_cid,
                text=text,
                telemetry_dir=telemetry_dir,
                live_hubs_fn=live_hubs_fn,
                config_dir=config_dir,
                hub_rpc_fn=hub_rpc_fn,
                ref_ctx=fwd_meta,
                state=state,
                now_ms=now,
                attached_media=attached_media,
            )
            if ok_fwd:
                f_ids: list[int] = []
                _send_html(
                    send_fn,
                    token,
                    paired_chat_id,
                    res_html,
                    reply_to_message_id=user_msg_id,
                    sent_ids_out=f_ids,
                )
                if f_ids:
                    _record_session_meta(
                        state,
                        f_ids,
                        {
                            "id": fwd_cid,
                            "shortId": str(fwd_meta.get("shortId") or fwd_cid[:8]),
                            "title": str(fwd_meta.get("title") or fwd_cid[:8]),
                            "project": str(fwd_meta.get("project") or "general"),
                        },
                        now,
                        kind="forwarded",
                    )
                return cfg, cfg_changed
            _send_html(
                send_fn,
                token,
                paired_chat_id,
                res_html,
                reply_to_message_id=user_msg_id,
            )
            return cfg, cfg_changed

    early_act = action_fn or (send_chat_action if send_fn is send_telegram_message else None)
    if early_act:
        try:
            early_act(token, paired_chat_id, "typing")
        except Exception:
            pass

    use_deep = bool(_DEEP_ESCALATE_RE.search(text))
    chat_worker = (deep_worker_obj or get_shared_deep_jules_worker(plugin_data_dir)) if (use_deep and jules_worker_obj is None) else worker
    if intent == "ops" or attached_media:
        reply_to_meta = msg_reply_meta or reply_ctx or (state.get("lastActiveSession") if isinstance(state.get("lastActiveSession"), dict) else None) or (state.get("lastOpsMeta") if isinstance(state.get("lastOpsMeta"), dict) else None)
        ctx = telemetry_reader.build_compact_jules_context(
            app_data_dir,
            plugin_data_dir,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
            query_text=text,
            reply_to_meta=reply_to_meta,
            deep=use_deep,
        )
        if attached_media:
            ctx["attachedMedia"] = attached_media
    else:
        ctx = None
        reply_to_meta = None
    ok, _ = _run_jules_chat_with_feedback(
        chat_worker,
        text,
        ctx,
        token,
        paired_chat_id,
        user_msg_id,
        send_fn,
        state=state,
        now_ms=now,
        reply_to_text=msg_reply_text,
        reply_to_meta=reply_to_meta,
        action_fn=action_fn,
        draft_fn=draft_fn,
        app_data_dir=app_data_dir,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        config_dir=config_dir,
        hub_rpc_fn=hub_rpc_fn,
        memory_text=format_memory_prompt(
            plugin_data_dir,
            limit=int(jules_config.get_pref(cfg, "memory.promptLimit")),
            max_items=int(jules_config.get_pref(cfg, "memory.maxItems")),
        ),
        web_lookup_fn=web_lookup_fn,
        cfg=cfg,
        plugin_data_dir=plugin_data_dir,
    )
    if ok:
        return cfg, cfg_changed
    reason = chat_worker.last_skip_reason or getattr(chat_worker, "last_error", None) or "worker busy or unavailable"
    _send_reply(
        send_fn,
        token,
        paired_chat_id,
        f"I'm in fast command mode right now ({reason}), so AI replies are skipped. Tap a quick action below or use /status, /pool, or /tasks.",
        buttons=jules_actions.build_brake_quick_buttons(),
        reply_to_message_id=user_msg_id,
    )
    return cfg, cfg_changed


def handle_telegram_update(
    update: dict,
    cfg: dict,
    state: dict,
    plugin_data_dir: Path,
    app_data_dir: Path,
    now_ms: int | None = None,
    send_fn=send_telegram_message,
    answer_cb_fn=None,
    live_hubs_fn=None,
    jules_worker_obj=None,
    telemetry_dir: Path | None = None,
    action_fn=None,
    draft_fn=None,
    config_dir: Path | None = None,
    hub_rpc_fn=None,
    deep_worker_obj=None,
    web_lookup_fn=None,
    send_doc_fn=send_telegram_document,
) -> tuple[dict, bool]:
    """Process one Telegram Update cleanly; returns (updated_cfg, cfg_changed)."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    token = str(cfg.get("botToken") or "")
    paired_chat_id = str(cfg.get("chatId") or "").strip()
    pair_code = str(cfg.get("pairCode") or "").strip()
    cfg_changed = False

    def _answer_cb(cb_id: str, label: str) -> None:
        if answer_cb_fn:
            answer_cb_fn(cb_id, label)
        else:
            call_telegram_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": label[:180]}, timeout=8.0)

    cb = update.get("callback_query")
    if isinstance(cb, dict):
        return _handle_callback_query(
            cb,
            cfg,
            state,
            plugin_data_dir,
            app_data_dir,
            now,
            token,
            paired_chat_id,
            send_fn,
            _answer_cb,
            live_hubs_fn=live_hubs_fn,
            telemetry_dir=telemetry_dir,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
        )

    msg = update.get("message") or update.get("edited_message")
    if not isinstance(msg, dict):
        return cfg, False
    msg_chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
    user_msg_id = int(msg["message_id"]) if msg.get("message_id") is not None else None
    has_media = bool(msg.get("photo") or msg.get("document"))
    text = str(msg.get("text") or msg.get("caption") or "").strip()
    if not msg_chat_id or (not text and not has_media):
        return cfg, False

    if text.lower().startswith("/start"):
        parts = text.split(None, 1)
        supplied = parts[1].strip() if len(parts) > 1 else ""
        if paired_chat_id and msg_chat_id == paired_chat_id:
            send_fn(token, msg_chat_id, "You're already paired with Antigravity. Try /status, /pool, or /brief anytime.")
            return cfg, False
        if not paired_chat_id and pair_code and hmac.compare_digest(supplied, pair_code):
            cfg["chatId"] = msg_chat_id
            cfg["pairCode"] = ""
            send_fn(
                token,
                msg_chat_id,
                "You're paired with Antigravity! Whenever you're away from your desk, I'll send clarification prompts and completion updates here. Try /status, /pool, or /brief anytime.",
            )
            return cfg, True
        return cfg, False

    if not paired_chat_id or msg_chat_id != paired_chat_id:
        return cfg, False

    attached_media = None
    if has_media:
        attached_media = _download_telegram_attachment(token, plugin_data_dir, msg, now)
        if not text:
            if attached_media:
                text = f"Attached {attached_media['kind']} `{attached_media['filename']}` saved at `{attached_media['path']}`."
            else:
                _send_reply(send_fn, token, paired_chat_id, "Couldn't download that attachment (max 10 MB).", reply_to_message_id=user_msg_id)
                return cfg, cfg_changed

    msg_reply = msg.get("reply_to_message") or {}
    msg_reply_id = str(msg_reply.get("message_id") or "")
    msg_reply_text = str(msg_reply.get("text") or msg_reply.get("caption") or "").strip()
    msg_reply_meta = (
        _build_reply_to_meta(
            msg_reply_id, state, app_data_dir, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
        )
        if msg_reply_id
        else None
    )
    reply_ctx = _extract_reply_context(
        msg_reply_meta, msg_reply_text, app_data_dir, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, config_dir=config_dir
    )

    def _remember_session_msg(msg_ids: list[int], det: dict | None, kind: str = "inspect") -> None:
        _record_session_meta(state, msg_ids, det, now, kind=kind)

    cmd_token = text.split(None, 1)[0].lower().split("@", 1)[0]
    handled, cfg, cfg_changed = _handle_slash_command(
        cmd_token,
        text,
        cfg,
        cfg_changed,
        state,
        plugin_data_dir,
        app_data_dir,
        now,
        token,
        paired_chat_id,
        user_msg_id,
        attached_media,
        msg_reply_meta,
        msg_reply_text,
        reply_ctx,
        send_fn,
        _remember_session_msg,
        live_hubs_fn=live_hubs_fn,
        jules_worker_obj=jules_worker_obj,
        telemetry_dir=telemetry_dir,
        action_fn=action_fn,
        draft_fn=draft_fn,
        config_dir=config_dir,
        hub_rpc_fn=hub_rpc_fn,
        deep_worker_obj=deep_worker_obj,
        web_lookup_fn=web_lookup_fn,
        send_doc_fn=send_doc_fn,
    )
    if handled:
        return cfg, cfg_changed

    reply_to_msg = msg.get("reply_to_message") or {}
    reply_to_id = str(reply_to_msg.get("message_id") or "")
    reply_to_text = str(reply_to_msg.get("text") or reply_to_msg.get("caption") or "").strip()
    target_req_id = ""
    awaiting_other = state.get("awaitingOther") if isinstance(state.get("awaitingOther"), dict) else None
    awaiting_qi = None
    bypass_pending = _looks_like_inquiry(text) or _is_addressing_jules(text)
    if awaiting_other and (now - int(awaiting_other.get("ts") or 0)) <= 15 * 60 * 1000:
        cand_id = str(awaiting_other.get("reqId") or "")
        cand_req_p = safe_child_path(plugin_data_dir / "tg_requests", cand_id)
        cand_resp_p = safe_child_path(plugin_data_dir / "tg_responses", cand_id)
        if cand_req_p and cand_req_p.exists() and not (cand_resp_p and cand_resp_p.exists()) and not bypass_pending:
            target_req_id = cand_id
            awaiting_qi = int(awaiting_other.get("qi") or 0)
    if not target_req_id and reply_to_id and reply_to_id in state.get("messageToReq", {}):
        target_req_id = str(state["messageToReq"][reply_to_id].get("reqId") or "")
    elif not target_req_id and not reply_to_id:
        active = list_active_pending_requests(plugin_data_dir, now)
        if len(active) == 1 and not bypass_pending:
            target_req_id = str(active[0].get("reqId") or "")
        elif len(active) > 1 and not bypass_pending:
            _send_reply(
                send_fn,
                token,
                paired_chat_id,
                f"{len(active)} clarifications are pending. Use Telegram Reply on the specific prompt message or tap its button.",
                reply_to_message_id=user_msg_id,
            )
            return cfg, cfg_changed

    worker = jules_worker_obj or get_shared_jules_worker(plugin_data_dir)
    jules_enabled = bool(cfg.get("julesVoice", True))

    if target_req_id:
        handled_p, cfg, cfg_changed = _handle_pending_question_reply(
            target_req_id,
            awaiting_qi,
            text,
            cfg,
            cfg_changed,
            state,
            plugin_data_dir,
            app_data_dir,
            now,
            token,
            paired_chat_id,
            user_msg_id,
            worker,
            jules_enabled,
            send_fn,
            action_fn=action_fn,
            live_hubs_fn=live_hubs_fn,
            hub_rpc_fn=hub_rpc_fn,
        )
        if handled_p:
            return cfg, cfg_changed

    if jules_enabled:
        return _handle_free_text_routing(
            text,
            cfg,
            cfg_changed,
            state,
            plugin_data_dir,
            app_data_dir,
            now,
            token,
            paired_chat_id,
            user_msg_id,
            attached_media,
            msg_reply_id,
            msg_reply_text,
            msg_reply_meta,
            reply_to_text,
            reply_ctx,
            worker,
            send_fn,
            live_hubs_fn=live_hubs_fn,
            jules_worker_obj=jules_worker_obj,
            telemetry_dir=telemetry_dir,
            action_fn=action_fn,
            draft_fn=draft_fn,
            config_dir=config_dir,
            hub_rpc_fn=hub_rpc_fn,
            deep_worker_obj=deep_worker_obj,
            web_lookup_fn=web_lookup_fn,
        )

    _send_reply(
        send_fn,
        token,
        paired_chat_id,
        "Jules AI replies are paused right now (/jules on to turn them back on). You can still use /status, /pool, or /tasks.",
        reply_to_message_id=user_msg_id,
    )
    return cfg, cfg_changed
