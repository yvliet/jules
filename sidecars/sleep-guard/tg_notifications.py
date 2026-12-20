#!/usr/bin/env python3
"""Proactive Telegram dispatchers, completion digests, QoL watchers, and reminder timers."""

from __future__ import annotations

import html
import re
import secrets
import threading
import time
from pathlib import Path

import jules_config
import telemetry_reader
from cascade_actions import _smart_prose_excerpt
from tg_interactions import (
    _desktop_q_req_id,
    _find_waiting_ask_step,
    _format_structured_questions_html,
    _rebuild_question_buttons,
    _spec_to_simple_questions,
)
from tg_state import (
    DEFAULT_NOTIFY_DELAY_SEC,
    SAFE_REQ_ID_RE,
    _STATE_LOCK,
    _NOTIF_LOCK,
    _record_alert,
    _set_last_active_session,
    _store_completion_output,
    atomic_write_json,
    get_app_data_dir,
    get_shared_bg_jules_worker,
    is_night_quiet_window,
    load_telegram_config,
    load_telegram_state,
    read_json_safe,
    safe_child_path,
    save_telegram_state,
)
from tg_transport import (
    _send_html,
    edit_telegram_reply_markup,
    markdown_to_telegram_html,
    send_telegram_message,
)
from voice_variants import (
    _V_COMPACTED,
    _V_COMP_DONE,
    _V_COMP_ERR,
    _V_COMP_WAIT_SUB,
    _V_COMP_WAIT_TASK,
    _V_DESKTOP_PERM_WAIT,
    _V_DESKTOP_WAIT_OPEN,
    _V_HIGH_CONTEXT,
    _V_LONG_RUNNING,
    _V_LOW_BATTERY,
    _V_LOW_QUOTA,
    _V_MORNING_CATCHUP,
    _V_NATIVE_WAIT,
    _V_REMIND_FIRE,
    _V_STALLED,
    _V_WATCH_FIRE,
    _pick_variant,
)


_INFLIGHT_COMPLETIONS: set[str] = set()


def sync_request_message_map(plugin_data_dir: Path, state: dict, now_ms: int) -> None:
    req_dir = plugin_data_dir / "tg_requests"
    if not req_dir.exists():
        return
    msg_map = state.setdefault("messageToReq", {})
    for p in req_dir.glob("*.json"):
        req = read_json_safe(p)
        if not req:
            continue
        msg_id = req.get("telegramMessageId")
        req_id = req.get("reqId")
        if msg_id and req_id and str(msg_id) not in msg_map:
            msg_map[str(msg_id)] = {"reqId": str(req_id), "ts": int(req.get("createdAtMs") or now_ms)}


def cleanup_stale_ipc_files(plugin_data_dir: Path, now_ms: int | None = None) -> None:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cutoff = now - 6 * 3600 * 1000
    for sub in ("tg_requests", "tg_responses"):
        d = plugin_data_dir / sub
        if not d.exists():
            continue
        for p in d.glob("*.json"):
            try:
                if p.stat().st_mtime * 1000 < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    uploads_dir = plugin_data_dir / "tg_uploads"
    if uploads_dir.exists():
        up_cutoff = now - 24 * 3600 * 1000
        for p in uploads_dir.iterdir():
            try:
                if p.is_file() and p.stat().st_mtime * 1000 < up_cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass


def dispatch_pending_tg_requests(
    plugin_data_dir: Path,
    now_ms: int | None = None,
    send_fn=send_telegram_message,
    jules_worker_obj=None,
) -> int:
    """Send sidecar-queued clarification requests framed casually by Jules (with raw fallback)."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cfg = load_telegram_config(plugin_data_dir)
    if not cfg:
        return 0
    token = str(cfg.get("botToken") or "").strip()
    chat_id = str(cfg.get("chatId") or "").strip()
    if not token or not chat_id:
        return 0

    req_dir = plugin_data_dir / "tg_requests"
    resp_dir = plugin_data_dir / "tg_responses"
    if not req_dir.exists():
        return 0

    sent_count = 0
    worker = jules_worker_obj or get_shared_bg_jules_worker(plugin_data_dir)
    use_jules = bool(cfg.get("julesVoice", True))

    for p in sorted(req_dir.glob("*.json")):
        req = read_json_safe(p)
        if not req or not req.get("dispatchBySidecar"):
            continue
        if req.get("telegramMessageId") or req.get("dispatchStartedAtMs"):
            continue
        req_id = str(req.get("reqId") or p.stem)
        if not SAFE_REQ_ID_RE.fullmatch(req_id) or int(req.get("expiresAtMs") or 0) <= now:
            continue
        resp_path = safe_child_path(resp_dir, req_id)
        if resp_path and resp_path.exists():
            continue

        req["dispatchStartedAtMs"] = now
        atomic_write_json(p, req)

        msg_text = str(req.get("telegramText") or "Clarification needed in Antigravity.")
        req_kind = "permission" if req.get("kind") == "permission" else "question"
        questions = req.get("questions") if isinstance(req.get("questions"), list) else []
        send_html_mode = False
        if use_jules:
            proj = str(req.get("project") or "general")
            q_sum = str(req.get("questionSummary") or msg_text)
            opts = req.get("flatOptions") if isinstance(req.get("flatOptions"), list) else []
            req_title = str(req.get("title") or "")
            sub_label = str(req.get("subagentLabel") or "").strip()
            if req_kind != "permission" and questions:
                # Structured multi-question cards already have clear Q1..Qn layout; skip slow LLM intro.
                msg_text = _format_structured_questions_html(
                    "",
                    questions,
                    sub_label=sub_label,
                    proj=proj,
                    title=req_title,
                )
                send_html_mode = True
            else:
                try:
                    casual = worker.narrate_clarification(
                        proj,
                        q_sum,
                        opts,
                        title=req_title,
                        subagent_label=sub_label,
                        kind=req_kind,
                        questions=questions or None,
                    )
                except TypeError:
                    casual = worker.narrate_clarification(proj, q_sum, opts)
                if casual:
                    msg_text = casual
                    if sub_label and sub_label.lower() not in msg_text.lower():
                        msg_text = f"From {sub_label}: {msg_text}"
                    if opts and req_kind != "permission":
                        msg_text += "\n\n" + "\n".join(f"{i + 1}. {o}" for i, o in enumerate(opts[:8]))
        elif req_kind != "permission" and questions:
            proj = str(req.get("project") or "general")
            req_title = str(req.get("title") or "")
            sub_label = str(req.get("subagentLabel") or "").strip()
            msg_text = _format_structured_questions_html(
                "",
                questions,
                sub_label=sub_label,
                proj=proj,
                title=req_title,
            )
            send_html_mode = True

        latest_req = read_json_safe(p)
        if (
            not latest_req
            or not latest_req.get("dispatchBySidecar")
            or latest_req.get("telegramMessageId")
            or latest_req.get("hookFallbackClaimedAtMs")
            or (resp_path and resp_path.exists())
        ):
            continue

        buttons = _rebuild_question_buttons(latest_req) if questions else (
            latest_req.get("telegramButtons") if isinstance(latest_req.get("telegramButtons"), list) else None
        )
        sent_ids: list[int] = []
        if send_html_mode:
            sent = _send_html(
                send_fn, token, chat_id, msg_text, buttons=buttons, disable_notification=False, sent_ids_out=sent_ids
            )
        else:
            sent = send_fn(token, chat_id, msg_text, buttons=buttons, disable_notification=False)
        mid = sent_ids[-1] if sent_ids else (sent.get("message_id") if isinstance(sent, dict) else None)
        if mid:
            latest_req["telegramMessageId"] = mid
            latest_req["telegramText"] = msg_text
            atomic_write_json(p, latest_req)
            sent_count += 1
    return sent_count


def process_pending_notifications(
    plugin_data_dir: Path,
    idle_seconds: float | None,
    now_ms: int | None = None,
    local_tm: time.struct_time | None = None,
    send_fn=send_telegram_message,
    app_data_dir: Path | None = None,
    jules_worker_obj=None,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
) -> int:
    """Send delayed AFK reminders for open ask_question UI modals and completed turns."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cfg = load_telegram_config(plugin_data_dir)
    if not cfg:
        return 0
    chat_id = str(cfg.get("chatId") or "").strip()
    token = str(cfg.get("botToken") or "").strip()
    if not chat_id or not token:
        return 0

    worker = jules_worker_obj or get_shared_bg_jules_worker(plugin_data_dir)
    worker.reap_if_idle()

    sg_state = read_json_safe(plugin_data_dir / "sleep_guard_state.json") or {}

    with _NOTIF_LOCK:
        return _process_pending_notifications_locked(
            plugin_data_dir,
            cfg,
            token,
            chat_id,
            worker,
            sg_state,
            idle_seconds,
            now,
            local_tm,
            send_fn,
            app_data_dir,
            jules_worker_obj,
            telemetry_dir,
            live_hubs_fn,
        )


def _process_pending_notifications_locked(
    plugin_data_dir: Path,
    cfg: dict,
    token: str,
    chat_id: str,
    worker,
    sg_state: dict,
    idle_seconds: float | None,
    now: int,
    local_tm: time.struct_time | None,
    send_fn,
    app_data_dir: Path | None,
    jules_worker_obj,
    telemetry_dir: Path | None,
    live_hubs_fn,
) -> int:
    with _STATE_LOCK:
        tg_state = load_telegram_state(plugin_data_dir)
    prefs = jules_config.get_prefs(cfg)
    notify_delay_sec = int(prefs["timing.notifyDelaySec"])
    active_dismiss_idle_sec = int(prefs["timing.activeDismissIdleSec"])
    desktop_defer_idle_sec = int(prefs["timing.desktopDeferIdleSec"])
    high_ctx_pct = int(prefs["alerts.highContextPct"])
    low_quota_pct = int(prefs["alerts.lowQuotaPct"])
    backup_quota_min_pct = int(prefs["alerts.backupQuotaMinPct"])
    low_battery_pct = int(prefs["alerts.lowBatteryPct"])
    long_run_sec = int(prefs["alerts.longRunSec"])
    stalled_sec = int(prefs["alerts.stalledSec"])
    digest_min_chars = int(prefs["alerts.digestMinChars"])
    silent_overnight = bool(prefs["quiet.silentOvernight"])
    morning_digest_enabled = bool(prefs["quiet.morningDigest"])
    is_night = is_night_quiet_window(local_tm, cfg)
    muted = int(tg_state.get("mutedUntilMs") or 0) > now
    use_jules = bool(prefs["worker.julesVoice"])
    snoozed_alerts = tg_state.get("snoozedAlerts") if isinstance(tg_state.get("snoozedAlerts"), dict) else {}
    sent_count = 0

    qol_dirty = False
    dismissed_dirty = False
    popped_triggers: set[str] = set()

    def _cleanup_stale_desktop_requests(pq_bucket: dict) -> None:
        req_dir = plugin_data_dir / "tg_requests"
        resp_dir = plugin_data_dir / "tg_responses"
        if not req_dir.exists():
            return
        active_call_ids = {str(k) for k in pq_bucket.keys()} if isinstance(pq_bucket, dict) else set()
        for p in req_dir.glob("dq_*.json"):
            req = read_json_safe(p)
            if not isinstance(req, dict) or req.get("mode") != "desktop_interaction":
                continue
            r_id = str(req.get("reqId") or p.stem)
            c_id = str(req.get("callId") or "")
            if c_id and c_id not in active_call_ids:
                resp_p = safe_child_path(resp_dir, r_id)
                if resp_p and not resp_p.exists():
                    atomic_write_json(
                        resp_p,
                        {"reqId": r_id, "answerText": "Closed on desktop", "responder": "desktop", "ts": now},
                    )
                    mid = req.get("telegramMessageId")
                    if mid and send_fn is send_telegram_message:
                        edit_telegram_reply_markup(token, chat_id, int(mid), [])

    def _notify_desktop_pending_bucket(bucket: dict, kind_key: str, noun: str, fallback_sum: str) -> int:
        nonlocal qol_dirty
        bucket_sent = 0
        if not isinstance(bucket, dict) or muted:
            return 0
        for call_id, item in bucket.items():
            if not isinstance(item, dict):
                continue
            key = f"{kind_key}:{call_id}"
            if key in tg_state["notifiedKeys"]:
                continue
            created = int(item.get("createdAtMs") or 0)
            elapsed_sec = (now - created) / 1000.0
            if created <= 0 or elapsed_sec < notify_delay_sec:
                continue
            if idle_seconds is not None and idle_seconds < desktop_defer_idle_sec:
                continue
            proj = str(item.get("project") or "workspace")
            sub_label = str(item.get("subagentLabel") or "").strip()
            title = str(item.get("title") or "").strip()
            cid = str(item.get("convId") or "").strip()
            who = f"from {sub_label} in {proj}" if sub_label else f"in {proj}"
            summary = str(item.get("summary") or fallback_sum).strip()
            if is_night:
                tg_state.setdefault("overnightQueue", []).append(
                    {"kind": kind_key.removeprefix("pending_"), "project": proj, "title": sub_label or proj, "summary": summary[:160], "ts": now}
                )
                tg_state["notifiedKeys"][key] = now
                qol_dirty = True
                continue
            mins = max(1, round(elapsed_sec / 60))
            if kind_key == "pending_q" and cid:
                questions = item.get("questions") if isinstance(item.get("questions"), list) else []
                eff_app = app_data_dir or get_app_data_dir()
                if not questions:
                    fetched_q, _, step_q, spec_qs = _find_waiting_ask_step(
                        eff_app, cid, live_hubs_fn=live_hubs_fn
                    )
                    if fetched_q and step_q is None:
                        tg_state["notifiedKeys"][key] = now
                        continue
                    if spec_qs:
                        questions = _spec_to_simple_questions(spec_qs)
                req_id = _desktop_q_req_id(call_id)
                req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
                flat_opts = (
                    [str(o).strip() for o in (questions[0].get("options") or [])[:8] if str(o).strip()]
                    if len(questions) == 1
                    else []
                )
                req_record: dict = {
                    "reqId": req_id,
                    "mode": "desktop_interaction",
                    "kind": "question",
                    "convId": cid,
                    "callId": str(call_id),
                    "title": title,
                    "subagentLabel": sub_label,
                    "project": proj,
                    "questionSummary": summary,
                    "questions": questions,
                    "flatOptions": flat_opts,
                    "createdAtMs": created or now,
                    "expiresAtMs": now + 6 * 3600 * 1000,
                    "dispatchBySidecar": False,
                }
                if questions:
                    desk_open_plain = _pick_variant("desktop_wait", _V_DESKTOP_WAIT_OPEN, proj=proj, mins=mins)
                    msg_html = _format_structured_questions_html(
                        desk_open_plain,
                        questions,
                        sub_label=sub_label,
                        proj=proj,
                        title=title,
                    )
                    buttons = _rebuild_question_buttons(req_record)
                else:
                    t_hint = f" ({html.escape(title[:48])})" if title else ""
                    desk_open_h = html.escape(_pick_variant("desktop_wait", _V_DESKTOP_WAIT_OPEN, proj=proj, mins=mins), quote=False)
                    msg_html = (
                        f"{desk_open_h}{t_hint}\n"
                        f"{html.escape(summary)}\n\n"
                        "<i>Reply here with your choice, or tap Cancel Prompt below.</i>"
                    )
                    buttons = [[
                        {"text": "✕ Cancel Prompt", "callback_data": f"qcancel:{req_id}"},
                        {"text": "Open Antigravity Remote Control", "url": "https://antigravity.google.com"},
                    ]]
                req_record["telegramButtons"] = buttons
                req_record["telegramText"] = msg_html
                if req_path:
                    atomic_write_json(req_path, req_record)
                sent_ids: list[int] = []
                sent_res = _send_html(
                    send_fn,
                    token,
                    chat_id,
                    msg_html,
                    buttons=buttons,
                    disable_notification=False,
                    sent_ids_out=sent_ids,
                )
                if not sent_ids and isinstance(sent_res, dict) and sent_res.get("message_id") is not None:
                    sent_ids.append(int(sent_res["message_id"]))
                if sent_res:
                    tg_state["notifiedKeys"][key] = now
                    if sent_ids:
                        mid = sent_ids[-1]
                        req_record["telegramMessageId"] = mid
                        tg_state.setdefault("messageToReq", {})[str(mid)] = {"reqId": req_id, "ts": now}
                        if req_path:
                            atomic_write_json(req_path, req_record)
                    bucket_sent += 1
                elif req_path and req_path.exists():
                    req_path.unlink(missing_ok=True)
                continue
            msg_text = _pick_variant(
                "desktop_perm_wait",
                _V_DESKTOP_PERM_WAIT,
                noun=noun,
                who=who,
                mins=mins,
                summary=summary,
            )
            buttons = [[{"text": "Open Antigravity Remote Control", "url": "https://antigravity.google.com"}]]
            if send_fn(token, chat_id, msg_text, buttons=buttons, disable_notification=False):
                tg_state["notifiedKeys"][key] = now
                bucket_sent += 1
        return bucket_sent

    _cleanup_stale_desktop_requests(sg_state.get("pendingQuestions") or {})
    sent_count += _notify_desktop_pending_bucket(
        sg_state.get("pendingQuestions") or {}, "pending_q", "a clarification", "Clarification waiting on desktop"
    )
    sent_count += _notify_desktop_pending_bucket(
        sg_state.get("pendingPermissions") or {}, "pending_perm", "a permission prompt", "Permission prompt waiting on desktop"
    )

    def _record_msg_meta(msg_ids: list[int], meta: dict) -> None:
        if not msg_ids:
            return
        m_map = tg_state.setdefault("messageToMeta", {})
        for mid in msg_ids:
            m_map[str(mid)] = {**meta, "ts": now}

    pool_snap = None
    active_quota_line = ""
    active_floor = None
    try:
        pool_snap = telemetry_reader.get_projected_account_pool(telemetry_dir=telemetry_dir, now_ms=now)
        active_acc = next((x for x in (pool_snap.get("items") or []) if x.get("active")), None)
        if active_acc:
            q_lvl = telemetry_reader.quota_level(active_acc.get("minPct"))
            active_quota_line = (
                f"<b>{html.escape(active_acc['name'])}</b>: <code>{telemetry_reader.format_quota_inline(active_acc)}</code> ({q_lvl})"
            )
            vals = [v for v in (active_acc.get("pct5h"), active_acc.get("pctWeekly")) if isinstance(v, (int, float))]
            if vals:
                active_floor = int(min(vals))
    except Exception:
        pool_snap = None

    pending_completions = sg_state.get("pendingCompletions") or {}
    if isinstance(pending_completions, dict):
        metrics_map = telemetry_reader.get_chat_metrics_map(telemetry_dir)
        eff_app_dir = app_data_dir or get_app_data_dir()
        task_snap = telemetry_reader.inspect_active_session_tasks(
            eff_app_dir, plugin_data_dir=plugin_data_dir, now_ms=now
        )
        trig_map = tg_state.get("telegramTriggered") or {}
        for conv_id, comp in pending_completions.items():
            if not isinstance(comp, dict):
                continue
            stopped_at = int(comp.get("stoppedAtMs") or 0)
            key = f"stop:{conv_id}:{stopped_at}"
            if key in tg_state["notifiedKeys"]:
                continue
            elapsed_ms = now - stopped_at
            if stopped_at <= 0:
                continue
            prompt_summary = str(comp.get("summary") or "").strip()
            trig_ts = int(trig_map.get(str(conv_id).lower()) or 0)
            is_tg_turn = (
                bool(comp.get("fromTelegram"))
                or bool(re.search(r"\bSent through Jules\b", prompt_summary))
                or (trig_ts > 0 and stopped_at >= trig_ts - 5000)
            )
            if not is_tg_turn:
                if key in tg_state["dismissedKeys"]:
                    continue
                if idle_seconds is not None and idle_seconds < active_dismiss_idle_sec and elapsed_ms > (idle_seconds * 1000 + 5000):
                    tg_state["dismissedKeys"][key] = now
                    dismissed_dirty = True
                    continue
            if muted:
                continue
            ready = False
            if is_tg_turn:
                ready = True
            elif idle_seconds is None:
                ready = elapsed_ms >= notify_delay_sec * 1000
            elif idle_seconds >= notify_delay_sec and elapsed_ms >= 5_000:
                ready = True
            elif idle_seconds >= 60 and elapsed_ms >= max(45_000, notify_delay_sec * 1000):
                ready = True
            if not ready:
                continue

            proj = str(comp.get("project") or "general")
            reason = str(comp.get("reason") or "NO_TOOL_CALL")
            resp_preview = str(comp.get("responsePreview") or "").strip()
            comp_title = str(comp.get("title") or "").strip()
            short_id = str(conv_id or "")[:8]
            active_wait = (task_snap.get("byConv") or {}).get(str(conv_id).lower()) or []
            moved_on = False
            if short_id:
                detail = telemetry_reader.get_conversation_detail(
                    eff_app_dir,
                    str(conv_id),
                    telemetry_dir=telemetry_dir,
                    live_hubs_fn=live_hubs_fn,
                )
                if detail:
                    if not comp_title:
                        comp_title = str(detail.get("title") or "").strip()
                    det_prompt = re.sub(r"\s*Sent through Jules(?:@\[[^\]]*\])?\s*$", "", str(detail.get("lastUserInput") or "")).strip()
                    comp_prompt = re.sub(r"\s*Sent through Jules(?:@\[[^\]]*\])?\s*$", "", prompt_summary).strip()
                    if comp_prompt and det_prompt and not (
                        det_prompt.startswith(comp_prompt[:80]) or comp_prompt.startswith(det_prompt[:80])
                    ):
                        moved_on = True
                    full_resp = str(detail.get("lastResponse") or "").strip()
                    if not moved_on and full_resp and len(full_resp) >= len(resp_preview):
                        resp_preview = full_resp
                    if proj in ("workspace", "general") and detail.get("project"):
                        proj = str(detail["project"])

            display_title = comp_title or prompt_summary[:60] or short_id or "session"
            reason_upper = reason.upper()
            is_err = "ERROR" in reason_upper or "MAX_" in reason_upper
            eff_wait = [] if (moved_on and comp.get("fullyIdle") is not False) else active_wait
            has_sub_wait = any(t.get("kind") == "subagent" for t in eff_wait)
            is_waiting = (bool(eff_wait) or comp.get("fullyIdle") is False) and not is_err
            title_h = html.escape(display_title[:80])
            proj_h = html.escape(proj)
            wait_brief = (
                telemetry_reader._format_task_brief(eff_wait[0])
                if eff_wait
                else "Waiting for subagent or continuation"
            )
            if is_err:
                if "MAX_TOKENS" in reason_upper or "MAX_TURNS" in reason_upper:
                    why_h = "hit its turn or token limit"
                else:
                    why_h = f"stopped early ({html.escape(reason)})"
                headline = _pick_variant("comp_err", _V_COMP_ERR, title=title_h, proj=proj_h, why=why_h)
            elif is_waiting and (has_sub_wait or not active_wait):
                headline = _pick_variant("comp_wait_sub", _V_COMP_WAIT_SUB, title=title_h, proj=proj_h)
            elif is_waiting:
                headline = _pick_variant("comp_wait_task", _V_COMP_WAIT_TASK, title=title_h, proj=proj_h, wait=html.escape(wait_brief))
            else:
                headline = _pick_variant("comp_done", _V_COMP_DONE, title=title_h, proj=proj_h)
            ch = metrics_map.get(str(conv_id).lower()) or {}
            tps = (ch.get("speed") or {}).get("latestTps")
            ca = (ch.get("cache") or {}).get("hitRate")
            ctx_frac = (ch.get("context") or {}).get("usedFraction")
            tps_val = round(tps, 1) if isinstance(tps, (int, float)) else None
            ca_val = round(ca * 100) if isinstance(ca, (int, float)) else None
            ctx_val = round(ctx_frac * 100) if isinstance(ctx_frac, (int, float)) else None

            footer_bits = [f"<code>{html.escape(short_id)}</code>"]
            if tps_val is not None:
                footer_bits.append(f"{tps_val} tok/s")
            if active_acc:
                q_lvl = telemetry_reader.quota_level(active_acc.get("minPct"))
                footer_bits.append(f"<b>{html.escape(active_acc['name'])}</b> ({q_lvl})")
            bar_lines: list[str] = []
            if active_acc:
                bar_lines.extend(telemetry_reader.format_quota_lines(active_acc, now_ms=now))
            if ctx_val is not None:
                bar_lines.append(telemetry_reader.format_ctx_line(ctx_val))
            eff_model = telemetry_reader.resolve_effective_session_model(
                str(conv_id), ch, tg_state.get("sessionModelOverrides")
            )
            if not eff_model and detail and detail.get("model"):
                eff_model = str(detail["model"])
            if eff_model:
                model_cat = telemetry_reader.fetch_live_model_catalog(eff_app_dir, live_hubs_fn=live_hubs_fn)
                eff_ln = telemetry_reader.format_eff_line(eff_model, catalog=model_cat, include_model=True)
                if eff_ln:
                    bar_lines.append(eff_ln)
            bars_html = "\n<pre>" + "\n".join(html.escape(ln) for ln in bar_lines) + "</pre>" if bar_lines else ""
            footer_html = f"\n\n<i>{' · '.join(footer_bits)}</i>{bars_html}"
            wait_note = f"\nStill active: {html.escape(wait_brief)}" if is_waiting else ""

            raw_output = resp_preview or prompt_summary
            state_tag = "error" if is_err else ("waiting" if is_waiting else "done")
            out_key = _store_completion_output(
                tg_state,
                str(conv_id),
                short_id,
                display_title[:80],
                proj,
                prompt_summary,
                raw_output,
                stopped_at or now,
                state_tag=state_tag,
                tps=tps_val,
                cache_hit=ca_val,
                ctx_pct=ctx_val,
                model=eff_model,
            )
            if out_key:
                qol_dirty = True
            body_src = raw_output
            used_digest = False
            should_summarize = bool(
                raw_output
                and len(raw_output) > digest_min_chars
                and use_jules
                and jules_worker_obj is not False
                and (active_floor is None or active_floor > low_quota_pct)
                and hasattr(worker, "summarize_completion_report")
            )
            async_summarize = should_summarize and (send_fn is send_telegram_message)
            if async_summarize:
                if key in _INFLIGHT_COMPLETIONS:
                    continue
                _INFLIGHT_COMPLETIONS.add(key)
                row_btns = []
                if short_id:
                    cb_val = f"inspect:{short_id}:{out_key}" if out_key else f"inspect:{short_id}"
                    row_btns.append({"text": "Full Output", "callback_data": cb_val})
                row_btns.append({"text": "Open Antigravity Remote Control", "url": "https://antigravity.google.com"})
                btns_copy = [row_btns]
                top_html = f"{headline}{wait_note}"
                meta_copy = {
                    "title": display_title[:80],
                    "project": proj,
                    "stateTag": state_tag,
                    "activeWait": wait_brief if is_waiting else "",
                }
                silent = bool(is_night and cfg.get("silentOvernight", True))

                def _send_completion_async(
                    k=key,
                    cid_s=str(conv_id),
                    sid=short_id,
                    dt=display_title[:80],
                    pr=proj,
                    ph=proj_h,
                    st_tag=state_tag,
                    ro=raw_output,
                    mc=meta_copy,
                    th=top_html,
                    fh=footer_html,
                    btns=btns_copy,
                    tk=token,
                    cid_t=chat_id,
                    sil=silent,
                    night_mode=is_night,
                    tg_turn=is_tg_turn,
                    ok_key=out_key,
                    stop_ts=stopped_at or now,
                    w=worker,
                ) -> None:
                    try:
                        dig = None
                        try:
                            dig = w.summarize_completion_report(ro, mc)
                        except Exception:
                            dig = None
                        body_final = dig.strip() if (dig and dig.strip()) else _smart_prose_excerpt(ro, max_chars=950)
                        card = f"{th}\n\n{markdown_to_telegram_html(body_final)}{fh}"
                        s_ids: list[int] = []
                        res = _send_html(
                            send_telegram_message,
                            tk,
                            cid_t,
                            card,
                            buttons=btns,
                            disable_notification=sil,
                            sent_ids_out=s_ids,
                        )
                        if res:
                            with _STATE_LOCK:
                                st_cur = load_telegram_state(plugin_data_dir)
                                now_inner = int(time.time() * 1000)
                                alert_h = f"<b>{html.escape(dt[:50])}</b> in <code>{ph}</code> ({st_tag})"
                                _record_alert(st_cur, "waiting" if st_tag == "waiting" else "completion", alert_h, now_inner)
                                if ok_key and ok_key in (tg_state.get("completionOutputs") or {}):
                                    st_cur.setdefault("completionOutputs", {})[ok_key] = tg_state["completionOutputs"][ok_key]
                                if s_ids:
                                    m_map = st_cur.setdefault("messageToMeta", {})
                                    for mid in s_ids:
                                        rec_m = {
                                            "type": st_tag,
                                            "convId": cid_s,
                                            "shortId": sid,
                                            "title": dt,
                                            "project": pr,
                                            "ts": now_inner,
                                        }
                                        if ok_key:
                                            rec_m["fullOutKey"] = ok_key
                                        m_map[str(mid)] = rec_m
                                _set_last_active_session(st_cur, cid_s, sid, dt, pr, stop_ts)
                                st_cur["notifiedKeys"][k] = now_inner
                                if night_mode:
                                    st_cur.setdefault("overnightQueue", []).append(
                                        {
                                            "kind": st_tag,
                                            "shortId": sid,
                                            "project": pr,
                                            "title": dt[:60],
                                            "summary": body_final[:180],
                                            "ts": now_inner,
                                        }
                                    )
                                if tg_turn:
                                    (st_cur.get("telegramTriggered") or {}).pop(cid_s.lower(), None)
                                save_telegram_state(plugin_data_dir, st_cur, now_inner)
                    finally:
                        _INFLIGHT_COMPLETIONS.discard(k)

                threading.Thread(target=_send_completion_async, daemon=True).start()
                continue

            if should_summarize:
                try:
                    digest = worker.summarize_completion_report(
                        raw_output,
                        {
                            "title": display_title[:80],
                            "project": proj,
                            "stateTag": state_tag,
                            "activeWait": wait_brief if is_waiting else "",
                        },
                    )
                    if digest and digest.strip():
                        body_src = digest.strip()
                        used_digest = True
                except Exception:
                    pass
            elif raw_output and len(raw_output) > 900:
                body_src = _smart_prose_excerpt(raw_output, max_chars=900)
                used_digest = True

            output_html = f"\n\n{markdown_to_telegram_html(body_src)}" if body_src else ""
            top_html = f"{headline}{wait_note}"
            card_html = f"{top_html}{output_html}{footer_html}"

            row_btns = []
            if short_id and (used_digest or len(raw_output) > digest_min_chars):
                cb_val = f"inspect:{short_id}:{out_key}" if out_key else f"inspect:{short_id}"
                row_btns.append({"text": "Full Output", "callback_data": cb_val})
            row_btns.append({"text": "Open Antigravity Remote Control", "url": "https://antigravity.google.com"})
            buttons = [row_btns]
            silent = bool(is_night and silent_overnight)
            sent_ids: list[int] = []
            sent_res = _send_html(
                send_fn,
                token,
                chat_id,
                card_html,
                buttons=buttons,
                disable_notification=silent,
                sent_ids_out=sent_ids,
            )
            if sent_res:
                state_tag = "error" if is_err else ("waiting" if is_waiting else "done")
                alert_h = f"<b>{html.escape(display_title[:50])}</b> in <code>{proj_h}</code> ({state_tag})"
                _record_alert(tg_state, "waiting" if is_waiting else "completion", alert_h, now)
                meta_extra = {"fullOutKey": out_key} if out_key else {}
                _record_msg_meta(
                    sent_ids,
                    {"type": state_tag, "convId": str(conv_id), "shortId": short_id, "title": display_title[:80], "project": proj, **meta_extra},
                )
                _set_last_active_session(tg_state, str(conv_id), short_id, display_title[:80], proj, stopped_at or now)
                tg_state["notifiedKeys"][key] = now
                if is_night:
                    tg_state.setdefault("overnightQueue", []).append(
                        {
                            "kind": state_tag,
                            "shortId": short_id,
                            "project": proj,
                            "title": display_title[:60],
                            "summary": (body_src or "")[:180],
                            "ts": now,
                        }
                    )
                if is_tg_turn:
                    k_trig = str(conv_id).lower()
                    trig_map.pop(k_trig, None)
                    popped_triggers.add(k_trig)
                sent_count += 1

    silent_qol = bool(is_night and silent_overnight)
    qol_dirty = False
    ctx_events, updated_snaps = telemetry_reader.detect_context_events(
        telemetry_dir,
        tg_state.get("ctxSnapshots") or {},
        app_data_dir=app_data_dir,
        live_hubs_fn=live_hubs_fn,
        high_context_pct=high_ctx_pct,
    )
    if updated_snaps != tg_state.get("ctxSnapshots"):
        tg_state["ctxSnapshots"] = updated_snaps
        qol_dirty = True

    if not muted:
        for ev in ctx_events:
            ev_key = f"qol:{ev['type']}:{ev['cid']}:{ev.get('savedAtMs', 0)}"
            if ev_key in tg_state["notifiedKeys"]:
                continue
            label_h = html.escape(str(ev.get("label") or ev["cid"][:8]))
            if ev["type"] == "compacted":
                prev_k = round(ev["prevUsed"] / 1000)
                new_k = round(ev["newUsed"] / 1000)
                c_lvl = telemetry_reader.context_level(ev.get("newPct"))
                alert_h = (
                    f"<b>{label_h}</b> just compacted: "
                    f"<code>{ev['prevPct']}% -&gt; {ev['newPct']}%</code> ({c_lvl}) \u00b7 <code>{prev_k}k -&gt; {new_k}k</code> tok"
                )
                comp_head = _pick_variant(
                    "compacted",
                    _V_COMPACTED,
                    label=label_h,
                    prev_pct=ev["prevPct"],
                    new_pct=ev["newPct"],
                    prev_k=prev_k,
                    new_k=new_k,
                )
                msg_h = (
                    f"{comp_head}\n"
                    f"<pre>{html.escape(telemetry_reader.format_bar_line('was', ev['prevPct'], f'{prev_k}k tok'))}\n"
                    f"{html.escape(telemetry_reader.format_bar_line('now', ev['newPct'], f'{new_k}k tok · {c_lvl}'))}</pre>"
                )
                _record_alert(tg_state, "compacted", alert_h, now)
                s_ids: list[int] = []
                if _send_html(send_fn, token, chat_id, msg_h, disable_notification=silent_qol, sent_ids_out=s_ids):
                    _record_msg_meta(s_ids, {"type": "compacted", "convId": ev["cid"], "shortId": ev["cid"][:8], "title": str(ev.get("label") or "")[:70]})
                    tg_state["notifiedKeys"][ev_key] = now
                    sent_count += 1
            elif ev["type"] == "high_context" and (idle_seconds is None or idle_seconds >= desktop_defer_idle_sec):
                c_lvl = telemetry_reader.context_level(ev.get("pct"))
                alert_h = f"<b>{label_h}</b> is at <code>{ev['pct']}%</code> context ({c_lvl})"
                hc_head = _pick_variant("high_context", _V_HIGH_CONTEXT, label=label_h, pct=ev["pct"])
                hc_model = telemetry_reader.resolve_effective_session_model(
                    ev.get("cid"), {"model": ev.get("model"), "savedAtMs": ev.get("savedAtMs") or 0}, tg_state.get("sessionModelOverrides")
                )
                hc_cat = telemetry_reader.fetch_live_model_catalog(eff_app_dir, live_hubs_fn=live_hubs_fn) if hc_model else None
                hc_bars = telemetry_reader.format_session_bars_html(ev.get("pct"), hc_model, catalog=hc_cat)
                msg_h = f"{hc_head}{hc_bars}"
                _record_alert(tg_state, "high_context", alert_h, now)
                s_ids = []
                if _send_html(send_fn, token, chat_id, msg_h, disable_notification=silent_qol, sent_ids_out=s_ids):
                    _record_msg_meta(s_ids, {"type": "high_context", "convId": ev["cid"], "shortId": ev["cid"][:8], "title": str(ev.get("label") or "")[:70]})
                    tg_state["notifiedKeys"][ev_key] = now
                    sent_count += 1

        try:
            pool = pool_snap or telemetry_reader.get_projected_account_pool(telemetry_dir=telemetry_dir, now_ms=now)
            active = next((x for x in (pool.get("items") or []) if x.get("active")), None)
            if active:
                p5 = active.get("pct5h")
                pw = active.get("pctWeekly")
                low_5h = isinstance(p5, (int, float)) and p5 <= low_quota_pct
                low_wk = isinstance(pw, (int, float)) and pw <= low_quota_pct
                if low_5h or low_wk:
                    reset_tag = active.get("resetWeeklyAtMs") if low_wk else active.get("reset5hAtMs")
                    q_key = f"qol:low_quota:{active['name']}:{reset_tag}"
                    if q_key not in tg_state["notifiedKeys"]:
                        best_alt = telemetry_reader.pick_best_backup_account(
                            pool.get("items") or [], min_pct_gt=backup_quota_min_pct
                        )
                        q_lvl = telemetry_reader.quota_level(min(v for v in (p5, pw) if isinstance(v, (int, float))))
                        swap_note = (
                            "\n\n"
                            + telemetry_reader.format_quota_block_html(
                                best_alt,
                                now_ms=now,
                                header=f"» Best backup · <b>{html.escape(best_alt['name'])}</b> ({html.escape(telemetry_reader._format_plan_tag(best_alt))}) ({telemetry_reader.quota_level(best_alt.get('minPct'))})",
                            )
                            if best_alt
                            else ""
                        )
                        acc_h = html.escape(active["name"])
                        alert_h = f"<b>{acc_h}</b> quota is low (<code>{telemetry_reader.format_quota_inline(active)}</code>, {q_lvl})"
                        low_head = _pick_variant("low_quota", _V_LOW_QUOTA, acc=acc_h, lvl=q_lvl)
                        msg_h = (
                            telemetry_reader.format_quota_block_html(
                                active,
                                now_ms=now,
                                header=low_head,
                            )
                            + swap_note
                        )
                        _record_alert(tg_state, "low_quota", alert_h, now)
                        s_ids = []
                        if _send_html(send_fn, token, chat_id, msg_h, disable_notification=silent_qol, sent_ids_out=s_ids):
                            _record_msg_meta(s_ids, {"type": "low_quota", "account": active["name"]})
                            tg_state["notifiedKeys"][q_key] = now
                            sent_count += 1
        except Exception:
            pass

        sg_status = read_json_safe(plugin_data_dir / "sleep_guard_status.json") or {}
        if sg_status.get("acOnline") is False and sg_status.get("preventSleep"):
            bp = sg_status.get("batteryPercent")
            if isinstance(bp, (int, float)) and bp <= low_battery_pct:
                b_key = f"qol:low_batt:{now // (3600 * 1000)}"
                if b_key not in tg_state["notifiedKeys"]:
                    b_lvl = telemetry_reader.battery_level(bp)
                    alert_h = f"Laptop is unplugged at <code>{int(bp)}%</code> ({b_lvl}) with active sessions running"
                    msg_h = _pick_variant("low_battery", _V_LOW_BATTERY, pct=int(bp), lvl=b_lvl)
                    _record_alert(tg_state, "low_battery", alert_h, now)
                    if _send_html(send_fn, token, chat_id, msg_h, disable_notification=False):
                        tg_state["notifiedKeys"][b_key] = now
                        sent_count += 1

        # Native UI confirmation wait vs long-running command detector (unwrapping fastsh / MCP args).
        if not is_night and (idle_seconds is None or idle_seconds >= desktop_defer_idle_sec):
            eff_app_nw = app_data_dir or get_app_data_dir()
            for nw in telemetry_reader.detect_native_waiting_prompts(
                eff_app_nw,
                plugin_data_dir=plugin_data_dir,
                wait_sec=notify_delay_sec,
                long_run_sec=long_run_sec,
                now_ms=now,
                live_hubs_fn=live_hubs_fn,
            ):
                nw_kind = str(nw.get("kind") or "waiting")
                nw_key = f"{'long_run' if nw_kind == 'running' else 'native_wait'}:{nw['id']}:{nw.get('stepIdx')}"
                if nw_key in tg_state["notifiedKeys"]:
                    continue
                sid_nw = str(nw["shortId"])
                t_h = html.escape(nw["title"][:55])
                p_h = html.escape(nw["project"])
                sum_h = html.escape(nw["summary"][:180])
                mins_nw = int(nw.get("elapsedMin") or 1)
                if nw_kind == "running":
                    tg_state.setdefault("nudgeMeta", {})[sid_nw] = {
                        "cmd": nw["summary"][:140],
                        "mins": mins_nw,
                        "kind": "long_run",
                        "ts": now,
                    }
                    if int(snoozed_alerts.get(sid_nw) or 0) > now:
                        continue
                    btns = [[
                        {"text": f"Inspect {sid_nw}", "callback_data": f"inspect:{sid_nw}"},
                        {"text": f"Nudge {sid_nw}", "callback_data": f"nudge:{sid_nw}"},
                        {"text": "Snooze 15m", "callback_data": f"snooze:{sid_nw}:15"},
                    ]]
                    msg_h = _pick_variant(
                        "long_run",
                        _V_LONG_RUNNING,
                        title=t_h,
                        proj=p_h,
                        sid=html.escape(sid_nw),
                        cmd=sum_h,
                        mins=mins_nw,
                    )
                    _record_alert(tg_state, "long_run", f"<b>{t_h}</b> running <code>{sum_h}</code> ({mins_nw}m)", now)
                    meta_kind = "long_run"
                else:
                    btns = [[{"text": "Open Antigravity Remote Control", "url": "https://antigravity.google.com"}]]
                    msg_h = (
                        _pick_variant(
                            "native_wait",
                            _V_NATIVE_WAIT,
                            title=t_h,
                            proj=p_h,
                            sid=html.escape(sid_nw),
                            mins=mins_nw,
                        )
                        + f"\n<code>{sum_h}</code>"
                    )
                    _record_alert(tg_state, "native_wait", f"<b>{t_h}</b> waiting on {html.escape(nw['toolName'])}", now)
                    meta_kind = "native_wait"
                s_ids = []
                if _send_html(send_fn, token, chat_id, msg_h, buttons=btns, disable_notification=False, sent_ids_out=s_ids):
                    _record_msg_meta(s_ids, {"type": meta_kind, "convId": nw["id"], "shortId": sid_nw, "title": nw["title"][:80], "project": nw["project"]})
                    tg_state["notifiedKeys"][nw_key] = now
                    sent_count += 1

        if not is_night:
            eff_app = app_data_dir or get_app_data_dir()
            for st_item in telemetry_reader.detect_stalled_running_sessions(
                eff_app, plugin_data_dir=plugin_data_dir, stale_sec=stalled_sec, now_ms=now, live_hubs_fn=live_hubs_fn
            ):
                if int(snoozed_alerts.get(st_item["shortId"]) or 0) > now:
                    continue
                s_key = f"qol:stalled:{st_item['id']}:{st_item['lastActivityMs']}"
                if s_key in tg_state["notifiedKeys"]:
                    continue
                sid = st_item["shortId"]
                t_h = html.escape(st_item["title"][:55])
                p_h = html.escape(st_item["project"])
                last_cmd = str(st_item.get("lastCmd") or "").strip()
                last_part = f"last: <code>{html.escape(last_cmd[:140])}</code>" if last_cmd else "no recent tool or transcript output"
                tg_state.setdefault("nudgeMeta", {})[sid] = {
                    "cmd": last_cmd[:140],
                    "mins": int(st_item["stalledMin"]),
                    "kind": "stalled",
                    "ts": now,
                }
                act_id = f"act_{secrets.token_hex(4)}"
                tg_state.setdefault("pendingActions", {})[act_id] = {"type": "cancel", "target": sid, "text": "", "ts": now}
                btns = [
                    [
                        {"text": f"Inspect {sid}", "callback_data": f"inspect:{sid}"},
                        {"text": f"Nudge {sid}", "callback_data": f"nudge:{sid}"},
                        {"text": f"Cancel {sid}", "callback_data": f"act:{act_id}:ok"},
                    ],
                    [
                        {"text": "Snooze 15m", "callback_data": f"snooze:{sid}:15"},
                        {"text": "Snooze 1h", "callback_data": f"snooze:{sid}:60"},
                    ],
                ]
                msg_h = _pick_variant(
                    "stalled",
                    _V_STALLED,
                    title=t_h,
                    proj=p_h,
                    sid=html.escape(sid),
                    mins=int(st_item["stalledMin"]),
                    last=last_part,
                )
                _record_alert(tg_state, "stalled", f"<b>{t_h}</b> stalled ({st_item['stalledMin']}m)", now)
                s_ids = []
                if _send_html(send_fn, token, chat_id, msg_h, buttons=btns, disable_notification=False, sent_ids_out=s_ids):
                    _record_msg_meta(s_ids, {"type": "stalled", "convId": st_item["id"], "shortId": sid, "title": st_item["title"][:80], "project": st_item["project"]})
                    tg_state["notifiedKeys"][s_key] = now
                    sent_count += 1

    overnight_q = tg_state.get("overnightQueue") or []
    if not is_night and not muted and morning_digest_enabled and overnight_q:
        items_phrase = telemetry_reader.format_count(len(overnight_q), "overnight item")
        lines = [_pick_variant("morning_catchup", _V_MORNING_CATCHUP, items_phrase=items_phrase)]
        digest_btns: list[list[dict]] = []
        for item in overnight_q[-10:]:
            kind = str(item.get("kind") or "done")
            title_h = html.escape(str(item.get("title") or "session")[:45])
            proj_h = html.escape(str(item.get("project") or "general"))
            sid_raw = str(item.get("shortId") or "")
            sid_s = f" <code>{html.escape(sid_raw)}</code>" if sid_raw else ""
            snip = html.escape(str(item.get("summary") or "")[:90].replace("\n", " "))
            lines.append(f"• <b>{title_h}</b> ({proj_h}{sid_s}, {kind}): {snip}")
            if sid_raw and len(digest_btns) < 4:
                digest_btns.append([
                    {"text": f"Inspect {sid_raw}", "callback_data": f"inspect:{sid_raw}"},
                    {"text": f"Archive {sid_raw}", "callback_data": f"arch:{sid_raw}"},
                ])
        if _send_html(send_fn, token, chat_id, "\n".join(lines), buttons=digest_btns or None, disable_notification=False):
            tg_state["overnightQueue"] = []
            sent_count += 1

    # User-scheduled /remind timers and session-watch notifications.
    rems = tg_state.get("userReminders") or []
    if rems and not muted:
        kept_rems: list[dict] = []
        eff_app = app_data_dir or get_app_data_dir()
        running_ids = {c["id"].lower() for c in telemetry_reader.get_running_conversations(eff_app, live_hubs_fn=live_hubs_fn)}
        for r in rems:
            if not isinstance(r, dict):
                continue
            fire = False
            watch_cid = str(r.get("watchConvId") or "").lower()
            if watch_cid:
                if watch_cid not in running_ids:
                    fire = True
            elif int(r.get("dueAtMs") or 0) <= now:
                fire = True
            if fire:
                note_h = html.escape(str(r.get("text") or "Reminder"))
                fire_h = (
                    _pick_variant("watch_fire", _V_WATCH_FIRE, sid=html.escape(watch_cid[:8]), note=note_h)
                    if watch_cid
                    else _pick_variant("remind_fire", _V_REMIND_FIRE, note=note_h)
                )
                if _send_html(send_fn, token, chat_id, fire_h, disable_notification=is_night and silent_overnight):
                    sent_count += 1
                    continue
            kept_rems.append(r)
        if len(kept_rems) != len(rems):
            tg_state["userReminders"] = kept_rems
            qol_dirty = True

    if sent_count > 0 or dismissed_dirty or qol_dirty:
        with _STATE_LOCK:
            cur_st = load_telegram_state(plugin_data_dir)
            cur_st.setdefault("notifiedKeys", {}).update(tg_state.get("notifiedKeys") or {})
            cur_st.setdefault("dismissedKeys", {}).update(tg_state.get("dismissedKeys") or {})
            cur_st.setdefault("messageToReq", {}).update(tg_state.get("messageToReq") or {})
            cur_st.setdefault("messageToMeta", {}).update(tg_state.get("messageToMeta") or {})
            cur_st.setdefault("pendingActions", {}).update(tg_state.get("pendingActions") or {})
            cur_st.setdefault("nudgeMeta", {}).update(tg_state.get("nudgeMeta") or {})
            cur_st.setdefault("completionOutputs", {}).update(tg_state.get("completionOutputs") or {})
            cur_st["ctxSnapshots"] = tg_state.get("ctxSnapshots") or {}
            cur_st["recentAlerts"] = (cur_st.get("recentAlerts") or []) + [
                a for a in (tg_state.get("recentAlerts") or []) if a not in (cur_st.get("recentAlerts") or [])
            ]
            if tg_state.get("overnightQueue") != (cur_st.get("overnightQueue") or []):
                cur_st["overnightQueue"] = tg_state.get("overnightQueue") or []
            if qol_dirty and tg_state.get("userReminders") is not None:
                cur_st["userReminders"] = tg_state.get("userReminders") or []
            if tg_state.get("lastActiveSession"):
                la = tg_state["lastActiveSession"]
                _set_last_active_session(cur_st, la["convId"], la["shortId"], la["title"], la["project"], la.get("ts") or now)
            for k_rm in popped_triggers:
                (cur_st.get("telegramTriggered") or {}).pop(k_rm, None)
            save_telegram_state(plugin_data_dir, cur_st, now)
    return sent_count
