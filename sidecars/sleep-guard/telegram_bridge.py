#!/usr/bin/env python3
"""Two-way Telegram bridge facade, update router, CLI, and background poller."""

from __future__ import annotations

import argparse
import hmac
import html
import json
import re
import secrets
import sys
import threading
import time
import traceback
from pathlib import Path

import jules_config
import jules_worker
import telemetry_reader
from cascade_actions import (
    _ACTION_PREFIX_STRIP_RE,
    _ACTIONS_BATCH_RE,
    _ACTION_TAG_RE,
    _ACTION_VERB_PATTERN,
    _ACK_RE,
    _DEEP_ESCALATE_RE,
    _EXPLICIT_ACTION_RE,
    _FOLLOWUP_REF_RE,
    _GREETING_RE,
    _IMAGE_MIME_BY_EXT,
    _INLINE_DIRECTIVE_RE,
    _INQUIRY_RE,
    _JULES_ADDRESS_RE,
    _LOOKUP_TAG_RE,
    _MAX_INLINE_MEDIA_BYTES,
    _META_OPS_OR_SESSION_CMD_RE,
    _MODEL_ALIASES,
    _OPS_CHAT_RE,
    _SESSION_CARD_TYPES,
    _SKILL_TOKEN_RE,
    _SLASH_CACHE,
    _THIS_CHAT_RE,
    _VALID_ACTION_TYPES,
    _DraftStreamer,
    _build_cascade_items,
    _build_cascade_media,
    _build_reply_to_meta,
    _call_hub_rpc,
    _classify_jules_message,
    _discover_local_slash_commands,
    _extract_jules_action,
    _extract_jules_lookup,
    _extract_reply_context,
    _is_addressing_jules,
    _is_explicit_action_instruction,
    _is_meta_ops_or_session_cmd,
    _looks_like_inquiry,
    _matches_project_token,
    _mentions_foreign_project_query,
    _normalize_action_item,
    _resolve_model_arg,
    _resolve_slash_commands,
    _send_cascade_with_media,
    _smart_prose_excerpt,
    _strip_action_tail,
    _substitute_this_chat,
    execute_project_action,
)
from tg_interactions import (
    _CANCEL_Q_RE,
    _ORDINAL_CHOICE_MAP,
    _clear_pending_question_entry,
    _complete_question_request,
    _desktop_q_req_id,
    _find_waiting_ask_step,
    _format_collected_answers,
    _format_structured_questions_html,
    _is_cancel_question_reply,
    _normalize_waiting_step_questions,
    _parse_choice_tokens,
    _parse_numbered_question_answers,
    _rebuild_question_buttons,
    _spec_to_simple_questions,
    _submit_desktop_ask_interaction,
    list_active_pending_requests,
    resolve_request_response,
)
from tg_notifications import (
    _INFLIGHT_COMPLETIONS,
    _process_pending_notifications_locked,
    cleanup_stale_ipc_files,
    dispatch_pending_tg_requests,
    process_pending_notifications,
    sync_request_message_map,
)
from tg_state import (
    BOT_COMMANDS,
    DEFAULT_ASK_WAIT_SEC,
    DEFAULT_NOTIFY_DELAY_SEC,
    SAFE_REQ_ID_RE,
    TELEGRAM_API_BASE,
    _COMPLETION_OUT_LOCK,
    _NOTIF_LOCK,
    _SLASH_CACHE_LOCK,
    _STATE_LOCK,
    _WORKER_LOCK,
    _normalize_memory_item,
    _prune_expired_memory,
    _record_alert,
    _set_last_active_session,
    _store_completion_output,
    atomic_write_json,
    format_memory_prompt,
    get_app_data_dir,
    get_plugin_data_dir,
    get_shared_bg_jules_worker,
    get_shared_deep_jules_worker,
    get_shared_jules_worker,
    is_night_quiet_window,
    load_jules_memory,
    load_telegram_config,
    load_telegram_state,
    read_json_safe,
    reset_chat_workers,
    safe_child_path,
    save_jules_memory,
    save_telegram_state,
    shutdown_worker,
)
from tg_transport import (
    _ALLOWED_UPLOAD_EXTS,
    _BOLD_RE,
    _BULLET_RE,
    _EXTERNAL_OPENER,
    _FENCED_CODE_RE,
    _HEADING_RE,
    _HR_RE,
    _HTML_TAG_RE,
    _INLINE_CODE_RE,
    _ITALIC_RE,
    _MD_LINK_RE,
    _MD_TABLE_SEP_RE,
    _NO_PROXY_OPENER,
    _NUM_LIST_RE,
    _QUOTE_RE,
    _STAR_ITALIC_RE,
    MAX_TELEGRAM_UPLOAD_BYTES,
    _TypingHeartbeat,
    _call_telegram_api_with_status,
    _close_open_tags_for_chunk,
    _download_telegram_attachment,
    _format_inline_styles,
    _format_md_table,
    _is_safe_public_url,
    _post_telegram_multipart,
    _send_html,
    _send_reply,
    _split_html_chunks,
    _split_md_table_row,
    _split_plain_chunks,
    _strip_html_entities_and_tags,
    call_telegram_api,
    edit_telegram_message,
    edit_telegram_reply_markup,
    markdown_to_telegram_html,
    perform_web_lookup,
    send_chat_action,
    send_message_draft,
    send_telegram_document,
    send_telegram_message,
    send_telegram_photo,
)
from voice_variants import (
    _CIRCLED_DIGITS,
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
    _circled_num,
    _clip_action_preview,
    _format_oxford_list,
    _pick_variant,
    _strip_rec_tag,
    format_single_pick_html as _format_single_pick_html,
)


from tg_handlers import (
    _format_help_html,
    _handle_callback_query,
    _handle_free_text_routing,
    _handle_pending_question_reply,
    _handle_slash_command,
    _run_jules_chat_with_feedback,
    format_brief_html,
    format_live_status_text,
    handle_telegram_update,
)


def _dispatch_watcher_loop(plugin_data_dir: Path, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            dispatch_pending_tg_requests(plugin_data_dir)
        except Exception as exc:
            print(f"telegram_bridge dispatch error: {type(exc).__name__}", file=sys.stderr)
        stop_event.wait(1.0)


def _should_dispatch_async(upd: dict) -> bool:
    cb = upd.get("callback_query")
    if isinstance(cb, dict):
        data_s = str(cb.get("data") or "")
        return data_s.startswith(("inspect:", "act:", "subcancel:", "nudge:", "seteff:", "setmod:"))
    msg = upd.get("message") or upd.get("edited_message")
    if not isinstance(msg, dict):
        return False
    has_media = bool(msg.get("photo") or msg.get("document"))
    text = str(msg.get("text") or msg.get("caption") or "").strip()
    if not text and not has_media:
        return False
    if text.startswith("/"):
        cmd = text.split(None, 1)[0].lower().split("@", 1)[0]
        return cmd in ("/ask", "/deep", "/web") and len(text.split(None, 1)) > 1
    return True


def run_poller_loop(app_data_dir: Path, plugin_data_dir: Path, stop_event: threading.Event, live_hubs_fn=None) -> None:
    """Single-owner background loop polling Telegram getUpdates cleanly."""
    dispatcher = threading.Thread(target=_dispatch_watcher_loop, args=(plugin_data_dir, stop_event), daemon=True)
    dispatcher.start()
    last_cleanup = 0.0
    last_prewarm = 0.0
    while not stop_event.is_set():
        try:
            cfg = load_telegram_config(plugin_data_dir)
            if not cfg:
                stop_event.wait(5.0)
                continue

            if cfg.get("julesVoice", True) and (time.time() - last_prewarm) > 600:
                last_prewarm = time.time()
                threading.Thread(
                    target=lambda pdir=plugin_data_dir: get_shared_jules_worker(pdir).prewarm(),
                    daemon=True,
                ).start()

            token = str(cfg.get("botToken") or "").strip()
            state = load_telegram_state(plugin_data_dir)
            now_ms = int(time.time() * 1000)
            sync_request_message_map(plugin_data_dir, state, now_ms)
            if time.time() - last_cleanup > 300:
                cleanup_stale_ipc_files(plugin_data_dir, now_ms)
                last_cleanup = time.time()

            offset = int(state.get("lastUpdateId") or 0) + 1
            updates = call_telegram_api(
                token,
                "getUpdates",
                {"offset": offset, "timeout": 20, "allowed_updates": ["message", "callback_query"]},
                timeout=25.0,
            )
            if isinstance(updates, list) and updates:
                cfg_changed = False
                deferred_updates: list[tuple[dict, dict, dict]] = []
                with _STATE_LOCK:
                    state = load_telegram_state(plugin_data_dir)
                    sync_request_message_map(plugin_data_dir, state, int(time.time() * 1000))
                    for upd in updates:
                        uid = int(upd.get("update_id") or 0)
                        if uid > int(state.get("lastUpdateId") or 0):
                            state["lastUpdateId"] = uid
                        if _should_dispatch_async(upd):
                            snap = {
                                "messageToReq": dict(state.get("messageToReq") or {}),
                                "messageToMeta": dict(state.get("messageToMeta") or {}),
                                "pendingActions": dict(state.get("pendingActions") or {}),
                                "completionOutputs": dict(state.get("completionOutputs") or {}),
                                "telegramTriggered": dict(state.get("telegramTriggered") or {}),
                                "recentAlerts": list(state.get("recentAlerts") or []),
                                "userReminders": list(state.get("userReminders") or []),
                                "lastOpsTurnAtMs": int(state.get("lastOpsTurnAtMs") or 0),
                                "lastOpsMeta": dict(state["lastOpsMeta"]) if isinstance(state.get("lastOpsMeta"), dict) else None,
                                "lastActiveSession": dict(state["lastActiveSession"]) if isinstance(state.get("lastActiveSession"), dict) else None,
                                "awaitingOther": dict(state["awaitingOther"]) if isinstance(state.get("awaitingOther"), dict) else None,
                            }
                            deferred_updates.append((upd, dict(cfg), snap))
                            continue
                        try:
                            cfg, changed = handle_telegram_update(
                                upd, cfg, state, plugin_data_dir, app_data_dir, int(time.time() * 1000), live_hubs_fn=live_hubs_fn
                            )
                            if changed:
                                cfg_changed = True
                        except Exception as exc:
                            print(f"telegram_bridge handler error: {type(exc).__name__}", file=sys.stderr)
                    if cfg_changed:
                        atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
                    save_telegram_state(plugin_data_dir, state)

                for upd, cfg_snap, state_snap in deferred_updates:
                    def _run_bg(u=upd, c=cfg_snap, s=state_snap) -> None:
                        try:
                            before_acts = set((s.get("pendingActions") or {}).keys())
                            before_req = set((s.get("messageToReq") or {}).keys())
                            before_meta = set((s.get("messageToMeta") or {}).keys())
                            before_trig = set((s.get("telegramTriggered") or {}).keys())
                            before_ops_ts = int(s.get("lastOpsTurnAtMs") or 0)
                            before_active_sess = state_snap.get("lastActiveSession")
                            before_awaiting = state_snap.get("awaitingOther")
                            handle_telegram_update(
                                u, c, s, plugin_data_dir, app_data_dir, int(time.time() * 1000), live_hubs_fn=live_hubs_fn
                            )
                            new_acts = {k: v for k, v in (s.get("pendingActions") or {}).items() if k not in before_acts}
                            consumed_acts = before_acts - set((s.get("pendingActions") or {}).keys())
                            new_req = {k: v for k, v in (s.get("messageToReq") or {}).items() if k not in before_req}
                            new_meta = {k: v for k, v in (s.get("messageToMeta") or {}).items() if k not in before_meta}
                            new_trig = {k: v for k, v in (s.get("telegramTriggered") or {}).items() if k not in before_trig or v != (state_snap.get("telegramTriggered") or {}).get(k)}
                            ops_updated = int(s.get("lastOpsTurnAtMs") or 0) > before_ops_ts
                            active_sess_changed = s.get("lastActiveSession") != before_active_sess
                            awaiting_changed = s.get("awaitingOther") != before_awaiting
                            if new_acts or consumed_acts or new_req or new_meta or new_trig or ops_updated or active_sess_changed or awaiting_changed:
                                with _STATE_LOCK:
                                    cur = load_telegram_state(plugin_data_dir)
                                    if new_acts:
                                        cur.setdefault("pendingActions", {}).update(new_acts)
                                    for c_act in consumed_acts:
                                        (cur.get("pendingActions") or {}).pop(c_act, None)
                                    if new_req:
                                        cur.setdefault("messageToReq", {}).update(new_req)
                                    if new_meta:
                                        cur.setdefault("messageToMeta", {}).update(new_meta)
                                    if new_trig:
                                        cur.setdefault("telegramTriggered", {}).update(new_trig)
                                    if ops_updated:
                                        cur["lastOpsTurnAtMs"] = s["lastOpsTurnAtMs"]
                                        if s.get("lastOpsMeta"):
                                            cur["lastOpsMeta"] = s["lastOpsMeta"]
                                    if active_sess_changed and isinstance(s.get("lastActiveSession"), dict):
                                        la = s["lastActiveSession"]
                                        _set_last_active_session(cur, la.get("convId", ""), la.get("shortId", ""), la.get("title", ""), la.get("project", "general"), la.get("ts") or 0)
                                    if awaiting_changed:
                                        cur["awaitingOther"] = s.get("awaitingOther")
                                    save_telegram_state(plugin_data_dir, cur)
                        except Exception as exc:
                            print(f"telegram_bridge async error: {type(exc).__name__}: {exc}", file=sys.stderr)
                            traceback.print_exc(file=sys.stderr)
                            try:
                                m = u.get("message") or u.get("edited_message") or {}
                                tok = str(c.get("botToken") or "")
                                cid = str(c.get("chatId") or "").strip()
                                m_cid = str((m.get("chat") or {}).get("id") or "").strip()
                                uid_m = int(m["message_id"]) if m.get("message_id") is not None else None
                                if tok and cid and m_cid == cid:
                                    send_telegram_message(
                                        tok,
                                        cid,
                                        f"Hit an internal error ({type(exc).__name__}) handling that message; fast commands like /status and /send still work.",
                                        reply_to_message_id=uid_m,
                                    )
                            except Exception:
                                pass

                    threading.Thread(target=_run_bg, daemon=True).start()
            elif updates is None:
                stop_event.wait(3.0)
        except Exception as exc:
            print(f"telegram_bridge poller error: {type(exc).__name__}", file=sys.stderr)
            stop_event.wait(3.0)


def cmd_init(args: argparse.Namespace) -> int:
    plugin_data_dir = get_plugin_data_dir()
    token = str(args.token or "").strip()
    if not token or ":" not in token:
        print("Error: valid @BotFather bot token required (format <id>:<secret>).", file=sys.stderr)
        return 1
    me = call_telegram_api(token, "getMe", {}, timeout=10.0)
    if not me or not me.get("username"):
        print("Error: Telegram getMe check failed. Verify bot token and internet connectivity.", file=sys.stderr)
        return 1

    existing = read_json_safe(plugin_data_dir / "telegram_config.json") or {}
    chat_id = str(args.chat_id or existing.get("chatId") or "").strip()
    pair_code = "" if chat_id else (str(existing.get("pairCode") or "") or secrets.token_hex(3))
    cfg = dict(existing)
    cfg.setdefault("enabled", True)
    cfg["botToken"] = token
    cfg["chatId"] = chat_id
    cfg["pairCode"] = pair_code
    if args.notify_delay is not None:
        jules_config.set_pref(cfg, "timing.notifyDelaySec", int(args.notify_delay))
    else:
        cfg.setdefault("notifyDelaySeconds", DEFAULT_NOTIFY_DELAY_SEC)
    if args.ask_wait is not None:
        jules_config.set_pref(cfg, "timing.askWaitSec", int(args.ask_wait))
    else:
        cfg.setdefault("askWaitSeconds", DEFAULT_ASK_WAIT_SEC)
    # Materialize prefs + legacy mirrors without overwriting existing custom keys.
    prefs = jules_config.get_prefs(cfg)
    cfg["prefs"] = prefs
    jules_config._sync_legacy_keys(cfg, prefs)
    atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
    jules_config.invalidate_prefs_cache(plugin_data_dir)
    username = str(me["username"])
    print(f"Configured bot @{username} in {plugin_data_dir / 'telegram_config.json'}")
    if chat_id:
        print(f"Paired chatId: {chat_id}")
    else:
        print(f"Pair by opening https://t.me/{username}?start={pair_code} (or sending /start {pair_code} to @{username}).")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    plugin_data_dir = get_plugin_data_dir()
    cfg_path = plugin_data_dir / "telegram_config.json"
    cfg = read_json_safe(cfg_path) or {}
    action = str(args.config_cmd or "show").strip().lower()

    if action == "show":
        if getattr(args, "json", False):
            print(json.dumps(jules_config.export_profile(cfg), indent=2))
        else:
            print(jules_config.format_prefs_text(cfg))
        return 0

    if action == "get":
        try:
            val = jules_config.get_pref(cfg, args.key)
        except KeyError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(str(val).lower() if isinstance(val, bool) else str(val))
        return 0

    if action == "set":
        try:
            old_v, new_v = jules_config.set_pref(cfg, args.key, args.value)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        atomic_write_json(cfg_path, cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        print(f"{args.key}: {old_v!r} -> {new_v!r}")
        if jules_config.is_worker_pref_key(args.key):
            print("Note: restart Antigravity (or the sleep-guard sidecar) if already running so worker settings reload.")
        return 0

    if action == "reset":
        try:
            jules_config.reset_prefs(cfg, args.key or None)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        atomic_write_json(cfg_path, cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        print(f"Reset {args.key}." if args.key else "Reset all preferences to defaults (credentials preserved).")
        return 0

    if action == "preset":
        try:
            jules_config.apply_preset(cfg, args.name)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        atomic_write_json(cfg_path, cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        print(f"Applied preset {args.name!r}.")
        return 0

    if action == "save-preset":
        try:
            saved = jules_config.save_custom_preset(cfg, args.name, description=args.description or "Custom saved preset")
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        atomic_write_json(cfg_path, cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        print(f"Saved custom preset {saved!r}.")
        return 0

    if action == "export":
        profile = jules_config.export_profile(cfg)
        out_txt = json.dumps(profile, indent=2) + "\n"
        if args.path and args.path != "-":
            Path(args.path).write_text(out_txt, encoding="utf-8")
            print(f"Exported secret-scrubbed profile to {args.path}")
        else:
            print(out_txt, end="")
        return 0

    if action == "import":
        try:
            doc = json.loads(Path(args.path).read_text(encoding="utf-8"))
            jules_config.import_profile(cfg, doc)
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        atomic_write_json(cfg_path, cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        print(f"Imported profile from {args.path} (credentials preserved).")
        return 0

    print(f"Error: unknown config action {action!r}", file=sys.stderr)
    return 1


def cmd_status() -> int:
    plugin_data_dir = get_plugin_data_dir()
    cfg = read_json_safe(plugin_data_dir / "telegram_config.json")
    if not cfg:
        print("Telegram bridge: not configured (no telegram_config.json).")
        return 0
    state = load_telegram_state(plugin_data_dir)
    chat_id = str(cfg.get("chatId") or "")
    pair_code = str(cfg.get("pairCode") or "")
    print(
        json.dumps(
            {
                "enabled": bool(cfg.get("enabled", True)),
                "paired": bool(chat_id),
                "chatIdMasked": f"...{chat_id[-4:]}" if len(chat_id) >= 4 else bool(chat_id),
                "pendingPairCode": bool(pair_code),
                "notifyDelaySeconds": cfg.get("notifyDelaySeconds", DEFAULT_NOTIFY_DELAY_SEC),
                "askWaitSeconds": cfg.get("askWaitSeconds", DEFAULT_ASK_WAIT_SEC),
                "mutedUntilMs": state.get("mutedUntilMs", 0),
                "pendingRequests": len(list_active_pending_requests(plugin_data_dir)),
            },
            indent=2,
        )
    )
    return 0


def cmd_test() -> int:
    plugin_data_dir = get_plugin_data_dir()
    cfg = load_telegram_config(plugin_data_dir)
    if not cfg or not cfg.get("chatId"):
        print("Error: Telegram bridge not paired yet.", file=sys.stderr)
        return 1
    res = send_telegram_message(
        str(cfg["botToken"]),
        str(cfg["chatId"]),
        "Antigravity Telegram bridge test: notifications and quick replies are online.",
        buttons=[[{"text": "Open Remote Control", "url": "https://antigravity.google.com"}]],
    )
    print("Test notification sent." if res else "Failed to send test notification.", file=sys.stdout if res else sys.stderr)
    return 0 if res else 1


def cmd_sync_commands() -> int:
    plugin_data_dir = get_plugin_data_dir()
    cfg = load_telegram_config(plugin_data_dir)
    if not cfg:
        print("Error: Telegram bridge not configured.", file=sys.stderr)
        return 1
    ok = call_telegram_api(str(cfg["botToken"]), "setMyCommands", {"commands": BOT_COMMANDS}, timeout=10.0)
    print("Synced Telegram commands." if ok else "Failed to sync commands.", file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def run_self_test() -> int:
    from tests.test_bridge import (
        assert_glyph_and_variation_contracts,
        run_self_test as _run_tests,
    )

    assert_glyph_and_variation_contracts()
    return _run_tests()


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity Telegram notification & reply bridge.")
    sub = parser.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init", help="Save Telegram bot token and generate one-time pairing link.")
    p_init.add_argument("--token", required=True, help="Telegram bot token from @BotFather")
    p_init.add_argument("--chat-id", default="", help="Optional known Telegram chat_id")
    p_init.add_argument("--notify-delay", type=int, default=None)
    p_init.add_argument("--ask-wait", type=int, default=None)

    p_cfg = sub.add_parser("config", help="View, edit, preset, export, or import Jules preferences.")
    cfg_sub = p_cfg.add_subparsers(dest="config_cmd")
    p_cfg_show = cfg_sub.add_parser("show", help="Print effective preferences.")
    p_cfg_show.add_argument("--json", action="store_true", help="Output secret-scrubbed JSON.")
    p_cfg_get = cfg_sub.add_parser("get", help="Print one preference value.")
    p_cfg_get.add_argument("key")
    p_cfg_set = cfg_sub.add_parser("set", help="Validate and set one preference value.")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")
    p_cfg_reset = cfg_sub.add_parser("reset", help="Reset one key or all preferences (keeps credentials).")
    p_cfg_reset.add_argument("key", nargs="?", default="")
    p_cfg_preset = cfg_sub.add_parser("preset", help="Apply a built-in or saved custom preset.")
    p_cfg_preset.add_argument("name")
    p_cfg_save = cfg_sub.add_parser("save-preset", help="Save current preferences as a named custom preset.")
    p_cfg_save.add_argument("name")
    p_cfg_save.add_argument("--description", default="")
    p_cfg_exp = cfg_sub.add_parser("export", help="Export secret-scrubbed profile JSON.")
    p_cfg_exp.add_argument("path", nargs="?", default="-")
    p_cfg_imp = cfg_sub.add_parser("import", help="Import secret-scrubbed profile JSON.")
    p_cfg_imp.add_argument("path")

    sub.add_parser("status", help="Show sanitized Telegram bridge configuration and state.")
    sub.add_parser("test", help="Send a test notification to the paired Telegram chat.")
    sub.add_parser("sync-commands", help="Register the Telegram slash command menu via setMyCommands.")
    sub.add_parser("self-test", help="Run offline unit tests for pairing, callbacks, HTML, and QoL notices.")

    args = parser.parse_args()
    if args.cmd == "init":
        return cmd_init(args)
    if args.cmd == "config":
        return cmd_config(args)
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "test":
        return cmd_test()
    if args.cmd == "sync-commands":
        return cmd_sync_commands()
    if args.cmd == "self-test":
        return run_self_test()
    parser.print_help()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
