#!/usr/bin/env python3
"""Telegram clarification/permission IPC, desktop HandleCascadeUserInteraction, and MCQ parsing."""

from __future__ import annotations

import hashlib
import html
import json
import re
import time
from pathlib import Path

import telemetry_reader
from cascade_actions import _call_hub_rpc
from tg_state import (
    SAFE_REQ_ID_RE,
    _STATE_LOCK,
    atomic_write_json,
    get_plugin_data_dir,
    read_json_safe,
    safe_child_path,
)
from tg_transport import edit_telegram_reply_markup
from voice_variants import (
    _V_PICK_MULTI_HEAD,
    _circled_num,
    _clip_action_preview,
    _format_oxford_list,
    _pick_variant,
    _strip_rec_tag,
    format_single_pick_html as _format_single_pick_html,
)


def list_active_pending_requests(plugin_data_dir: Path, now_ms: int | None = None) -> list[dict]:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    req_dir = plugin_data_dir / "tg_requests"
    resp_dir = plugin_data_dir / "tg_responses"
    if not req_dir.exists():
        return []
    out: list[dict] = []
    for p in req_dir.glob("*.json"):
        req = read_json_safe(p)
        if not req:
            continue
        req_id = str(req.get("reqId") or p.stem)
        if not SAFE_REQ_ID_RE.fullmatch(req_id):
            continue
        if int(req.get("expiresAtMs") or 0) <= now:
            continue
        resp_path = safe_child_path(resp_dir, req_id)
        if resp_path and resp_path.exists():
            continue
        out.append(req)
    return sorted(out, key=lambda r: int(r.get("createdAtMs") or 0))


def resolve_request_response(
    plugin_data_dir: Path,
    req_id: str,
    answer_text: str,
    responder: str,
    choice_index: int | None = None,
    bot_token: str | None = None,
    chat_id: str | int | None = None,
    now_ms: int | None = None,
    fallback_msg_id: int | None = None,
) -> tuple[bool, str]:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
    resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
    if not req_path or not resp_path:
        return False, "Invalid request id"
    if resp_path.exists():
        if bot_token and chat_id and fallback_msg_id:
            edit_telegram_reply_markup(bot_token, chat_id, int(fallback_msg_id), [])
        return False, "Already answered"
    if not req_path.exists():
        if bot_token and chat_id and fallback_msg_id:
            edit_telegram_reply_markup(bot_token, chat_id, int(fallback_msg_id), [])
        return False, "Prompt already answered or expired"
    req_data = read_json_safe(req_path)
    if not isinstance(req_data, dict):
        if bot_token and chat_id and fallback_msg_id:
            edit_telegram_reply_markup(bot_token, chat_id, int(fallback_msg_id), [])
        return False, "Prompt already answered or expired"
    final_answer = str(answer_text or "").strip()
    if choice_index is not None:
        options = req_data.get("flatOptions") or []
        if 0 <= choice_index < len(options):
            final_answer = str(options[choice_index])
        elif req_data.get("kind") == "permission" and choice_index in (0, 1):
            final_answer = "Allow once" if choice_index == 0 else "Deny"
        elif not final_answer or re.fullmatch(r"Option\s+\d+", final_answer):
            return False, "Prompt options unavailable or expired"
    if not final_answer:
        return False, "Empty response"

    atomic_write_json(
        resp_path,
        {
            "reqId": req_id,
            "choiceIndex": choice_index,
            "answerText": final_answer,
            "responder": responder,
            "ts": now,
        },
    )

    msg_id = req_data.get("telegramMessageId") or fallback_msg_id
    if bot_token and chat_id and msg_id:
        edit_telegram_reply_markup(bot_token, chat_id, int(msg_id), [])
    return True, final_answer


_CANCEL_Q_RE = re.compile(
    r"^(?:(?:say|please|just|go\s+ahead\s+and|tell\s+(?:it|them)\s+to)\s+)*"
    r"(?:cancel(?:\s+(?:this|that|it|the\s+)?(?:ask_question|question|prompt|modal|clarification))?|"
    r"skip(?:\s+(?:this|that|it|the\s+)?(?:ask_question|question|prompt|modal|clarification))?|"
    r"dismiss(?:\s+(?:this|that|it|prompt))?|abort\s+(?:prompt|question)|close\s+prompt)$",
    re.IGNORECASE,
)


def _is_cancel_question_reply(text: str) -> bool:
    return bool(_CANCEL_Q_RE.fullmatch(str(text or "").strip()))


def _desktop_q_req_id(call_id: str) -> str:
    digest = hashlib.sha1(str(call_id or "").encode("utf-8")).hexdigest()[:12]
    return f"dq_{digest}"


def _clear_pending_question_entry(plugin_data_dir: Path, call_id: str) -> None:
    cid_key = str(call_id or "").strip()
    if not cid_key:
        return
    sg_path = plugin_data_dir / "sleep_guard_state.json"
    with _STATE_LOCK:
        sg = read_json_safe(sg_path)
        if not isinstance(sg, dict):
            return
        pq = sg.get("pendingQuestions")
        if isinstance(pq, dict) and cid_key in pq:
            pq.pop(cid_key, None)
            atomic_write_json(sg_path, sg)


def _normalize_waiting_step_questions(st: dict) -> list[dict]:
    ask_q = st.get("askQuestion") if isinstance(st.get("askQuestion"), dict) else {}
    raw_qs = ask_q.get("questions") if isinstance(ask_q.get("questions"), list) else []
    if not raw_qs:
        tc_args = (((st.get("metadata") or {}).get("toolCall") or {}).get("argumentsJson")) or ""
        if isinstance(tc_args, str) and tc_args.strip():
            try:
                parsed_args = json.loads(tc_args)
                if isinstance(parsed_args, dict) and isinstance(parsed_args.get("questions"), list):
                    raw_qs = parsed_args["questions"]
            except Exception:
                raw_qs = []
    out: list[dict] = []
    for q in raw_qs[:8]:
        if not isinstance(q, dict):
            continue
        q_text = str(q.get("question") or "").strip()
        if not q_text:
            continue
        norm_opts: list[dict] = []
        for oi, opt in enumerate((q.get("options") or [])[:8]):
            if isinstance(opt, dict):
                o_id = str(opt.get("id") or (oi + 1))
                o_txt = str(opt.get("text") or "").strip()
            else:
                o_id = str(oi + 1)
                o_txt = str(opt or "").strip()
            if o_txt:
                norm_opts.append({"id": o_id, "text": o_txt})
        out.append({
            "question": q_text,
            "options": norm_opts,
            "isMultiSelect": bool(q.get("isMultiSelect") if "isMultiSelect" in q else q.get("is_multi_select")),
        })
    return out


def _spec_to_simple_questions(spec_questions: list[dict]) -> list[dict]:
    simple: list[dict] = []
    for q in spec_questions[:8]:
        if not isinstance(q, dict):
            continue
        opts = []
        for o in (q.get("options") or [])[:8]:
            t = str(o.get("text") if isinstance(o, dict) else o or "").strip()
            if t:
                opts.append(t)
        simple.append({
            "question": str(q.get("question") or "").strip(),
            "options": opts,
            "is_multi_select": bool(q.get("isMultiSelect") if "isMultiSelect" in q else q.get("is_multi_select")),
        })
    return simple


def _find_waiting_ask_step(
    app_data_dir: Path,
    conv_id: str,
    live_hubs_fn=None,
    rpc_fn=None,
) -> tuple[bool, str | None, int | None, list[dict]]:
    """Return (trajectory_fetched, trajectory_id, step_index, spec_questions) for a live WAITING ask_question step."""
    rpc = rpc_fn or (lambda svc, m, b: _call_hub_rpc(app_data_dir, svc, m, b, live_hubs_fn=live_hubs_fn))
    res, _ = rpc("exa.language_server_pb.LanguageServerService", "GetCascadeTrajectory", {"cascadeId": conv_id})
    if not isinstance(res, dict):
        return False, None, None, []
    traj = res.get("trajectory") if isinstance(res.get("trajectory"), dict) else {}
    traj_id = str(traj.get("trajectoryId") or "").strip()
    steps = traj.get("steps") if isinstance(traj.get("steps"), list) else []
    for idx in range(len(steps) - 1, -1, -1):
        st = steps[idx]
        if not isinstance(st, dict):
            continue
        if st.get("type") == "CORTEX_STEP_TYPE_ASK_QUESTION" and st.get("status") == "CORTEX_STEP_STATUS_WAITING":
            step_info = ((st.get("metadata") or {}).get("sourceTrajectoryStepInfo") or {})
            step_idx = step_info.get("stepIndex")
            resolved_idx = int(step_idx) if isinstance(step_idx, int) else idx
            return True, traj_id, resolved_idx, _normalize_waiting_step_questions(st)
    return True, traj_id or None, None, []


def _submit_desktop_ask_interaction(
    app_data_dir: Path,
    conv_id: str,
    *,
    draft: dict | None = None,
    custom: dict | None = None,
    write_in_all: str | None = None,
    cancelled: bool = False,
    live_hubs_fn=None,
    rpc_fn=None,
) -> tuple[bool, str]:
    rpc = rpc_fn or (lambda svc, m, b: _call_hub_rpc(app_data_dir, svc, m, b, live_hubs_fn=live_hubs_fn))
    fetched, traj_id, step_idx, spec_qs = _find_waiting_ask_step(
        app_data_dir, conv_id, live_hubs_fn=live_hubs_fn, rpc_fn=rpc
    )
    if not fetched:
        return False, "hub_unreachable"
    if not traj_id or step_idx is None:
        return False, "no_waiting_step"

    if cancelled:
        ask_payload: dict = {"cancelled": True}
    else:
        responses: list[dict] = []
        for qi, q_spec in enumerate(spec_qs):
            entry: dict = {
                "question": q_spec["question"],
                "options": q_spec["options"],
            }
            if q_spec.get("isMultiSelect"):
                entry["isMultiSelect"] = True
            picked = (draft or {}).get(str(qi)) if isinstance(draft, dict) else None
            c_txt = str((custom or {}).get(str(qi)) or "").strip() if isinstance(custom, dict) else ""
            if c_txt:
                entry["writeInResponse"] = c_txt
            elif isinstance(picked, list) and picked and q_spec["options"]:
                sel_ids = [
                    q_spec["options"][oi]["id"]
                    for oi in picked
                    if isinstance(oi, int) and 0 <= oi < len(q_spec["options"])
                ]
                if sel_ids:
                    entry["selectedOptionIds"] = sel_ids
                else:
                    entry["skipped"] = True
            elif write_in_all and qi == 0:
                entry["writeInResponse"] = str(write_in_all).strip()
            else:
                entry["skipped"] = True
            responses.append(entry)
        ask_payload = {"responses": responses, "cancelled": False}

    res, err = rpc(
        "exa.language_server_pb.LanguageServerService",
        "HandleCascadeUserInteraction",
        {
            "conversationId": conv_id,
            "interaction": {
                "trajectoryId": traj_id,
                "stepIndex": step_idx,
                "askQuestion": ask_payload,
            },
        },
    )
    if res is None:
        return False, str(err or "HandleCascadeUserInteraction failed")
    return True, "Cancelled prompt" if cancelled else "Submitted answers"


def _complete_question_request(
    plugin_data_dir: Path,
    app_data_dir: Path,
    req_id: str,
    answer_text: str,
    responder: str,
    *,
    draft: dict | None = None,
    custom: dict | None = None,
    choice_index: int | None = None,
    cancelled: bool = False,
    bot_token: str | None = None,
    chat_id: str | int | None = None,
    now_ms: int | None = None,
    live_hubs_fn=None,
    hub_rpc_fn=None,
    fallback_msg_id: int | None = None,
) -> tuple[bool, str]:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    req_path = safe_child_path(plugin_data_dir / "tg_requests", req_id)
    resp_path = safe_child_path(plugin_data_dir / "tg_responses", req_id)
    if not req_path or not resp_path:
        return False, "Invalid request id"
    if resp_path.exists():
        if bot_token and chat_id and fallback_msg_id:
            edit_telegram_reply_markup(bot_token, chat_id, int(fallback_msg_id), [])
        return False, "Already answered"
    if not req_path.exists():
        if bot_token and chat_id and fallback_msg_id:
            edit_telegram_reply_markup(bot_token, chat_id, int(fallback_msg_id), [])
        return False, "Prompt already answered or expired"
    req_data = read_json_safe(req_path) or {}

    if req_data.get("mode") == "desktop_interaction":
        cid = str(req_data.get("convId") or "").strip()
        if not cid:
            return False, "Missing conversation id for desktop prompt"
        eff_draft = dict(draft or {}) if isinstance(draft, dict) else {}
        eff_custom = dict(custom or {}) if isinstance(custom, dict) else {}
        write_in_all = None
        if not cancelled and not eff_draft and not eff_custom:
            if choice_index is not None:
                eff_draft["0"] = [int(choice_index)]
            else:
                qs = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
                parsed_ans = _parse_numbered_question_answers(answer_text, qs) if qs else None
                if parsed_ans:
                    eff_draft, eff_custom = parsed_ans
                elif answer_text:
                    write_in_all = answer_text
        ok_rpc, msg_rpc = _submit_desktop_ask_interaction(
            app_data_dir,
            cid,
            draft=eff_draft,
            custom=eff_custom,
            write_in_all=write_in_all,
            cancelled=cancelled,
            live_hubs_fn=live_hubs_fn,
            rpc_fn=hub_rpc_fn,
        )
        if not ok_rpc:
            if msg_rpc == "no_waiting_step":
                _clear_pending_question_entry(plugin_data_dir, str(req_data.get("callId") or ""))
                atomic_write_json(
                    resp_path,
                    {"reqId": req_id, "answerText": "Closed on desktop", "responder": "desktop", "ts": now},
                )
                msg_id = req_data.get("telegramMessageId")
                if bot_token and chat_id and msg_id:
                    edit_telegram_reply_markup(bot_token, chat_id, int(msg_id), [])
                return False, "That clarification was already answered or closed on desktop."
            return False, f"Could not reach Antigravity ({msg_rpc})"
        _clear_pending_question_entry(plugin_data_dir, str(req_data.get("callId") or ""))
        eff_answer = "Cancelled via Telegram" if cancelled else (answer_text or "Answered on desktop")
        return resolve_request_response(
            plugin_data_dir,
            req_id,
            answer_text=eff_answer,
            responder=responder,
            choice_index=choice_index,
            bot_token=bot_token,
            chat_id=chat_id,
            now_ms=now,
            fallback_msg_id=fallback_msg_id,
        )

    eff_text = "__CANCEL_ASK_QUESTION__" if cancelled else answer_text
    return resolve_request_response(
        plugin_data_dir,
        req_id,
        answer_text=eff_text,
        responder=responder,
        choice_index=choice_index,
        bot_token=bot_token,
        chat_id=chat_id,
        now_ms=now,
        fallback_msg_id=fallback_msg_id,
    )


def _format_structured_questions_html(
    opener: str,
    questions: list[dict],
    sub_label: str = "",
    proj: str = "workspace",
    title: str = "",
) -> str:
    head = str(opener or "").strip()
    if not head:
        t_hint = f" ({title.strip()[:48]})" if title and title.strip() else ""
        if sub_label:
            head = f"◈ <b>{html.escape(sub_label)}</b> · <code>{html.escape(proj)}</code>{html.escape(t_hint)} paused:"
        else:
            head = f"◈ <code>{html.escape(proj)}</code>{html.escape(t_hint)} paused for your call:"
    else:
        head_h = html.escape(head)
        if sub_label and sub_label.lower() not in head.lower():
            head = f"◈ <b>{html.escape(sub_label)}</b> » {head_h}"
        else:
            head = f"◈ {head_h}"

    lines = [head]
    if len(questions) == 1:
        q = questions[0] or {}
        qt = str(q.get("question") or "").strip()
        is_multi = bool(q.get("is_multi_select"))
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        q_line = f"\n<b>{html.escape(qt)}</b>" + (" <i>(multi)</i>" if is_multi else "")
        lines.append(q_line)
        if opts:
            lines.append("")
            for oi, ot in enumerate(opts[:8]):
                clean_ot, is_rec = _strip_rec_tag(ot)
                star = "★ " if is_rec else ""
                lines.append(f"{_circled_num(oi + 1)} {star}{html.escape(clean_ot)}")
            if is_multi:
                lines.append("\n<i>Tap choices to toggle, then Send » (or reply like 1,3).</i>")
            else:
                lines.append("\n<i>Tap a choice below, or reply with your own answer.</i>")
        else:
            lines.append("\n<i>Just reply to this message with your answer.</i>")
    else:
        q_total = min(len(questions), 8)
        max_opt_chars = 140 if q_total >= 5 else 220
        for qi, q in enumerate(questions[:q_total]):
            qt = str(q.get("question") or "").strip()
            is_multi = bool(q.get("is_multi_select"))
            mode_tag = " <i>(multi)</i>" if is_multi else ""
            lines.append(f"\n<b>Q{qi + 1}. {html.escape(qt)}</b>{mode_tag}")
            opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
            for oi, ot in enumerate(opts[:7]):
                clean_ot, is_rec = _strip_rec_tag(ot)
                star = "★ " if is_rec else ""
                clipped = f"{clean_ot[: max_opt_chars - 1]}…" if len(clean_ot) > max_opt_chars else clean_ot
                lines.append(f"  {_circled_num(oi + 1)} {star}{html.escape(clipped)}")
        lines.append("\n<i>Tap choices below, or reply like</i> <code>1: 2, 2: 1,3</code><i>.</i>")

    return "\n".join(lines)[:3900]


def _rebuild_question_buttons(req_data: dict) -> list[list[dict]]:
    req_id = str(req_data.get("reqId") or "")
    questions = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
    draft = req_data.get("draftAnswers") if isinstance(req_data.get("draftAnswers"), dict) else {}
    custom = req_data.get("draftCustom") if isinstance(req_data.get("draftCustom"), dict) else {}
    buttons: list[list[dict]] = []

    if len(questions) == 1:
        q = questions[0] or {}
        is_multi = bool(q.get("is_multi_select"))
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        picked = set(int(x) for x in (draft.get("0") or []) if isinstance(x, int))
        has_custom = bool(str(custom.get("0") or "").strip())
        for oi, ot in enumerate(opts[:8]):
            clean_opt, is_rec = _strip_rec_tag(ot)
            preview = clean_opt[:36]
            star = "★ " if is_rec else ""
            check = "✓ " if oi in picked else ""
            lbl = f"{check}{_circled_num(oi + 1)} {star}{preview}"
            cb = f"qsel:{req_id}:0:{oi}" if is_multi else f"ans:{req_id}:{oi}"
            buttons.append([{"text": lbl, "callback_data": cb}])
        if is_multi:
            other_lbl = "✓ ✎ Other" if has_custom else "✎ Other"
            cnt = len(picked) + (1 if has_custom else 0)
            send_lbl = f"Send » ({cnt})" if cnt else "Send »"
            buttons.append([
                {"text": other_lbl, "callback_data": f"qother:{req_id}:0"},
                {"text": send_lbl, "callback_data": f"qsub:{req_id}"},
            ])
        buttons.append([
            {"text": "✕ Cancel Prompt", "callback_data": f"qcancel:{req_id}"},
            {"text": "Open Remote Control", "url": "https://antigravity.google.com"},
        ])
        return buttons

    if len(questions) > 1:
        q_total = min(len(questions), 8)
        has_any_rec = False
        total_btns = 0
        answered_q = 0
        for qi, q in enumerate(questions[:q_total]):
            opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
            picked = set(int(x) for x in (draft.get(str(qi)) or []) if isinstance(x, int))
            has_custom = bool(str(custom.get(str(qi)) or "").strip())
            if picked or has_custom:
                answered_q += 1
            q_btns: list[dict] = []
            for oi, ot in enumerate(opts[:7]):
                _, is_rec = _strip_rec_tag(ot)
                if is_rec:
                    has_any_rec = True
                check = "✓ " if oi in picked else ""
                star = " ★" if is_rec else ""
                lbl = f"{check}Q{qi + 1} · {_circled_num(oi + 1)}{star}"
                cb = f"qsel:{req_id}:{qi}:{oi}"
                if len(cb.encode("utf-8")) <= 64 and total_btns < 88:
                    q_btns.append({"text": lbl, "callback_data": cb})
                    total_btns += 1
            other_cb = f"qother:{req_id}:{qi}"
            if len(other_cb.encode("utf-8")) <= 64 and total_btns < 92:
                o_lbl = f"✓ Q{qi + 1} · ✎" if has_custom else f"Q{qi + 1} · ✎"
                q_btns.append({"text": o_lbl, "callback_data": other_cb})
                total_btns += 1
            for c in range(0, len(q_btns), 4):
                buttons.append(q_btns[c : c + 4])

        action_row: list[dict] = []
        if has_any_rec:
            action_row.append({"text": "★ Defaults", "callback_data": f"qrec:{req_id}"})
        action_row.append({"text": f"Send » ({answered_q}/{q_total})", "callback_data": f"qsub:{req_id}"})
        buttons.append(action_row)
        buttons.append([
            {"text": "✕ Cancel Prompt", "callback_data": f"qcancel:{req_id}"},
            {"text": "Open Remote Control", "url": "https://antigravity.google.com"},
        ])
        return buttons

    return req_data.get("telegramButtons") if isinstance(req_data.get("telegramButtons"), list) else []


def _format_collected_answers(req_data: dict) -> tuple[str, str, list[int]]:
    """Return (agent_answer_text, user_recap_html, missing_question_indices)."""
    questions = req_data.get("questions") if isinstance(req_data.get("questions"), list) else []
    draft = req_data.get("draftAnswers") if isinstance(req_data.get("draftAnswers"), dict) else {}
    custom = req_data.get("draftCustom") if isinstance(req_data.get("draftCustom"), dict) else {}
    if not questions:
        return "", "", []

    agent_lines: list[str] = []
    compact_chips: list[str] = []
    recap_lines: list[str] = []
    missing: list[int] = []
    q_total = min(len(questions), 8)
    for qi, q in enumerate(questions[:q_total]):
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        picked = [int(x) for x in (draft.get(str(qi)) or []) if isinstance(x, int) and 0 <= int(x) < len(opts)]
        c_text = str(custom.get(str(qi)) or "").strip()
        chosen_parts: list[str] = []
        display_parts: list[str] = []
        syms: list[str] = []
        for i in picked:
            chosen_parts.append(opts[i])
            clean_o, _ = _strip_rec_tag(opts[i])
            sym = _circled_num(i + 1)
            syms.append(sym)
            display_parts.append(f"{sym} {clean_o}")
        if c_text:
            chosen_parts.append(c_text)
            syms.append("✎")
            display_parts.append(f"✎ {c_text}")
        if not chosen_parts:
            missing.append(qi)
            continue
        joined_agent = ", ".join(chosen_parts)
        joined_disp = _format_oxford_list(display_parts)
        if q_total == 1:
            agent_lines.append(joined_agent)
            choice_sym = _format_oxford_list(syms)
            clean_names = _format_oxford_list([d.split(" ", 1)[1] if " " in d else d for d in display_parts])
            recap_lines.append(_format_single_pick_html(choice_sym, clean_names))
        else:
            agent_lines.append(f"Q{qi + 1}: {joined_agent}")
            compact_chips.append(f"Q{qi + 1} {''.join(syms)}")
            recap_lines.append(f"› <b>Q{qi + 1}</b>: {html.escape(joined_disp[:160])}")
    if q_total > 1 and recap_lines:
        header = _pick_variant("pick_multi", _V_PICK_MULTI_HEAD, items=html.escape(_format_oxford_list(compact_chips)))
        return "\n".join(agent_lines), f"<b>{header}</b>\n" + "\n".join(recap_lines), missing
    return "\n".join(agent_lines), "\n".join(recap_lines), missing


_ORDINAL_CHOICE_MAP = {
    "first": 1, "1st": 1, "one": 1,
    "second": 2, "2nd": 2, "two": 2,
    "third": 3, "3rd": 3, "three": 3,
    "fourth": 4, "4th": 4, "four": 4,
    "fifth": 5, "5th": 5, "five": 5,
    "sixth": 6, "6th": 6, "six": 6,
    "seventh": 7, "7th": 7, "seven": 7,
    "eighth": 8, "8th": 8, "eight": 8,
}


def _parse_choice_tokens(val_str: str, opts: list[str], is_multi: bool) -> list[int] | None:
    """Parse option picks like '1st', 'first and third', '1, 3', '2nd & 4th', or 'last' into 0-based indices."""
    if not opts:
        return None
    s = str(val_str or "").strip()
    if not s:
        return None
    s = re.sub(r"^(?:options?|choices?|picks?|answers?|numbers?)\s+", "", s, flags=re.IGNORECASE).strip()
    low_s = s.lower()
    if low_s in ("all", "all of them", "every", "both") and is_multi:
        return list(range(len(opts)))
    if re.search(r"[,&+/]|\band\b", s, flags=re.IGNORECASE):
        raw_parts = [p.strip() for p in re.split(r"\s*(?:,|&|\+|/|\band\b)\s*", s, flags=re.IGNORECASE) if p.strip()]
    else:
        raw_parts = [p.strip() for p in re.split(r"\s+", s) if p.strip()]
    if not raw_parts:
        return None
    idxs: list[int] = []
    for part in raw_parts:
        tok = re.sub(r"^(?:option|choice|#)\s*", "", part, flags=re.IGNORECASE).strip().rstrip(".)")
        tl = tok.lower()
        if tl in ("rec", "default", "recommended", "*"):
            rec_i = next((i for i, o in enumerate(opts) if _strip_rec_tag(o)[1]), 0)
            idxs.append(rec_i)
            continue
        if tl in ("last", "final"):
            idxs.append(len(opts) - 1)
            continue
        num = _ORDINAL_CHOICE_MAP.get(tl)
        if num is None:
            m_num = re.fullmatch(r"(\d+)(?:st|nd|rd|th)?", tl)
            if m_num:
                num = int(m_num.group(1))
        if num is None or not (1 <= num <= len(opts)):
            return None
        idxs.append(num - 1)
    if not idxs:
        return None
    deduped = list(dict.fromkeys(idxs))
    return deduped if is_multi else [deduped[0]]


def _parse_numbered_question_answers(
    text: str,
    questions: list[dict],
    existing_draft: dict | None = None,
    existing_custom: dict | None = None,
) -> tuple[dict[str, list[int]], dict[str, str]] | None:
    """Parse shorthand like '1: 2, 2: 1,3', '1st and 3rd for q1, 2nd for q2', or '2 1 1' into (draft, custom)."""
    raw = str(text or "").strip()
    if not raw or not questions:
        return None
    q_total = min(len(questions), 8)
    draft: dict[str, list[int]] = {
        str(k): list(v) for k, v in (existing_draft or {}).items() if isinstance(v, list)
    }
    custom: dict[str, str] = {
        str(k): str(v) for k, v in (existing_custom or {}).items() if str(v).strip()
    }

    def _apply_val(qi: int, val_str: str) -> bool:
        opts = [str(o).strip() for o in (questions[qi].get("options") or []) if str(o).strip()]
        is_multi = bool(questions[qi].get("is_multi_select"))
        vs = val_str.strip()
        if not vs:
            return False
        idxs = _parse_choice_tokens(vs, opts, is_multi)
        if idxs:
            draft[str(qi)] = idxs
            custom.pop(str(qi), None)
            return True
        custom[str(qi)] = vs
        draft.pop(str(qi), None)
        return True

    cleaned = re.sub(r"^(?:say|pick|choose|select|use|answer|go\s+with)\s+", "", raw, flags=re.IGNORECASE).strip()
    cleaned_single = re.sub(r"^(?:the\s+)?(?:option|choice)\s+", "", cleaned, flags=re.IGNORECASE).strip()

    # Global shorthand across all questions: "all rec", "recommended for all", "all 1st"
    m_all = re.fullmatch(
        r"(?:all\s+)?(rec|default|recommended|\*|first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th)?)(?:\s+(?:one|option|choice))?(?:\s+for\s+all)?",
        cleaned,
        re.IGNORECASE,
    )
    if q_total > 1 and m_all and ("all" in cleaned.lower() or cleaned.lower() in ("rec", "default", "recommended", "*")):
        tok = m_all.group(1)
        if all(_parse_choice_tokens(tok, [str(o).strip() for o in (questions[qi].get("options") or []) if str(o).strip()], bool(questions[qi].get("is_multi_select"))) for qi in range(q_total)):
            for qi in range(q_total):
                _apply_val(qi, tok)
            return draft, custom

    # Single-question shorthand: "1,3", "2nd", "first and third", "1 and 3"
    if q_total == 1:
        opts0 = [str(o).strip() for o in (questions[0].get("options") or []) if str(o).strip()]
        if _parse_choice_tokens(cleaned_single, opts0, bool(questions[0].get("is_multi_select"))):
            if _apply_val(0, cleaned_single):
                return draft, custom

    # Compact vector shorthand matching exact question count: "1 2 1 3", "1st 2nd", "first, third"
    vec_src = re.sub(r"\s+(?:and|&)\s+", " ", cleaned, flags=re.IGNORECASE)
    vec_parts = [p for p in re.split(r"[\s,;]+", vec_src) if p]
    if q_total > 1 and len(vec_parts) == q_total:
        vec_valid = True
        for qi, part in enumerate(vec_parts):
            opts_i = [str(o).strip() for o in (questions[qi].get("options") or []) if str(o).strip()]
            if not _parse_choice_tokens(part, opts_i, False):
                vec_valid = False
                break
        if vec_valid:
            for qi, part in enumerate(vec_parts):
                _apply_val(qi, part)
            return draft, custom

    # Natural "<val> for q<n>" phrasing preserving commas/and inside <val>: "1, 3 for q1, 2nd for q2"
    for_anchors = list(
        re.finditer(r"\s+(?:for|on|to)\s+(?:the\s+)?(?:q(?:uestion)?\s*)(\d+)\b", cleaned, re.IGNORECASE)
    )
    if for_anchors:
        parsed_for = False
        cursor = 0
        for anc in for_anchors:
            val_slice = cleaned[cursor : anc.start()]
            if cursor > 0:
                val_slice = re.sub(r"^(?:[\s,;.]+|\band\b\s*)+", "", val_slice, flags=re.IGNORECASE)
            val_slice = re.sub(r"^(?:say|pick|choose|select|use|answer)\s+", "", val_slice.strip(), flags=re.IGNORECASE).strip()
            q_num = int(anc.group(1))
            if val_slice and 1 <= q_num <= q_total and _apply_val(q_num - 1, val_slice):
                parsed_for = True
            cursor = anc.end()
        if parsed_for:
            return draft, custom

    # Keyed shorthand: "1: 1st, 3rd, 2: second", "q1 3rd, q2 1 and 2", or multiline "Q1: 2\nQ2: 1"
    matches = list(
        re.finditer(
            r"(?:^|[\n,;])\s*(?:(?:q\s*)(\d+)\s*(?:[:.)=-]\s*|\bis\s+|\s+(?=(?:\d|rec|default|recommended|first|second|third|fourth|fifth|sixth|seventh|eighth|last|\*)))|(\d+)\s*[:.)=-]\s*)",
            cleaned,
            re.IGNORECASE,
        )
    )
    if not matches:
        return None
    parsed_any = False
    for idx, m in enumerate(matches):
        q_num = int(m.group(1) or m.group(2))
        if not (1 <= q_num <= q_total):
            continue
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
        val_slice = cleaned[start:end].strip().rstrip(",;")
        if _apply_val(q_num - 1, val_slice):
            parsed_any = True
    return (draft, custom) if parsed_any else None
