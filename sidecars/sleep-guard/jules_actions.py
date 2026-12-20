#!/usr/bin/env python3
"""Safe execution, Undo snapshots, quick buttons, and audit logging for Jules control actions."""

from __future__ import annotations

import html
import secrets
import time
from pathlib import Path
from typing import Any

import jules_config
from tg_state import (
    _record_action_log,
    atomic_write_json,
    load_jules_memory,
    reset_chat_workers,
    save_jules_memory,
)

CONTROL_ACTION_TYPES = frozenset({
    "sleep_guard",
    "mute",
    "unmute",
    "bedtime",
    "set_pref",
    "apply_preset",
    "focus",
    "remind",
    "remember",
    "forget",
    "reset_prefs",
})

UNDO_TTL_MS = 10 * 60 * 1000
DEFAULT_HOLD_MS = 4 * 3600 * 1000


def requires_confirmation(action: dict) -> bool:
    """Return True for destructive, permanent-off, or bulk reset actions."""
    atype = str(action.get("type") or "").strip().lower()
    if atype in ("cancel", "cancel_subagents", "archive", "unarchive", "forget", "reset_prefs"):
        return True
    if atype == "set_pref":
        target = str(action.get("target") or "").strip()
        raw_val = str(action.get("text") or "").strip().lower()
        if target == "power.enabled" and raw_val in ("0", "false", "no", "off", "disable", "disabled"):
            return True
    return False


def _save_undo(state: dict, payload: dict[str, Any], now_ms: int) -> str:
    undo_id = f"u_{secrets.token_hex(4)}"
    u_map = state.setdefault("undoActions", {})
    # Prune stale entries while recording.
    cutoff = now_ms - UNDO_TTL_MS
    for k in [k for k, v in u_map.items() if not isinstance(v, dict) or int(v.get("ts") or 0) < cutoff]:
        del u_map[k]
    u_map[undo_id] = {**payload, "ts": int(now_ms)}
    return undo_id


def _save_cfg(plugin_data_dir: Path, cfg: dict) -> None:
    atomic_write_json(plugin_data_dir / "telegram_config.json", cfg)
    jules_config.invalidate_prefs_cache(plugin_data_dir)


def _format_hold_until(until_ms: int | None) -> str:
    if not until_ms:
        return "until cleared"
    lt = time.localtime(until_ms / 1000.0)
    return f"until {lt.tm_hour:02d}:{lt.tm_min:02d}"


def _next_hhmm_ms(hhmm: str, now_ms: int) -> int:
    hh, mm = jules_config.parse_hhmm(hhmm)
    cur_sec = now_ms / 1000.0
    lt = time.localtime(cur_sec)
    target_tm = time.struct_time((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
    target_sec = time.mktime(target_tm)
    if target_sec <= cur_sec:
        target_sec += 86400
    return int(target_sec * 1000)


def execute_control_action(
    action: dict,
    cfg: dict,
    state: dict,
    plugin_data_dir: Path,
    now_ms: int | None = None,
) -> tuple[bool, str, bool, str | None]:
    """Execute a Jules control action and return `(ok, receipt_html, cfg_changed, undo_id)`."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    atype = str(action.get("type") or "").strip().lower()
    target = str(action.get("target") or "").strip()
    text = str(action.get("text") or "").strip()

    if atype == "sleep_guard":
        mode_raw = (target or "hold").lower()
        prev_ov = dict(state["sleepOverride"]) if isinstance(state.get("sleepOverride"), dict) else None
        if mode_raw in ("auto", "clear", "reset", "normal"):
            state["sleepOverride"] = None
            summary = "Sleep guard returned to auto."
        elif mode_raw in ("allow", "sleep", "off"):
            dur_ms = jules_config.parse_duration_ms(text, now_ms=now) if text else None
            until_ms = (now + dur_ms) if dur_ms else None
            state["sleepOverride"] = {"mode": "allow", "untilMs": until_ms, "ts": now}
            summary = f"Allowing PC sleep {_format_hold_until(until_ms)}."
        else:
            eff_mode = "hold_nodisplay" if mode_raw in ("hold_nodisplay", "nodisplay", "screen_off") else "hold"
            dur_ms = jules_config.parse_duration_ms(text, now_ms=now) if text else None
            if text.lower() in ("indefinite", "forever", "always"):
                until_ms = None
            else:
                until_ms = now + (dur_ms or DEFAULT_HOLD_MS)
            state["sleepOverride"] = {"mode": eff_mode, "untilMs": until_ms, "ts": now}
            kind_lbl = "awake (screen may turn off)" if eff_mode == "hold_nodisplay" else "awake"
            cutoff = int(jules_config.get_pref(cfg, "power.batteryCutoffPct"))
            summary = f"Holding PC {kind_lbl} {_format_hold_until(until_ms)} (still releases at <= {cutoff}% unplugged)."
        undo_id = _save_undo(state, {"kind": "sleep_override", "prev": prev_ov}, now)
        _record_action_log(state, "sleep_guard", summary, now)
        return True, html.escape(summary), False, undo_id

    if atype == "mute":
        prev_muted = int(state.get("mutedUntilMs") or 0)
        dur_ms = jules_config.parse_duration_ms(text or target or "1h", now_ms=now)
        dur_ms = max(60_000, min(24 * 3600 * 1000, dur_ms or 3600 * 1000))
        until_ms = now + dur_ms
        state["mutedUntilMs"] = until_ms
        mins = max(1, round(dur_ms / 60_000))
        summary = f"Non-urgent alerts muted for {mins}m ({_format_hold_until(until_ms)}). Clarifications still get through."
        undo_id = _save_undo(state, {"kind": "mute", "prev": prev_muted}, now)
        _record_action_log(state, "mute", summary, now)
        return True, html.escape(summary), False, undo_id

    if atype == "unmute":
        prev_muted = int(state.get("mutedUntilMs") or 0)
        state["mutedUntilMs"] = 0
        summary = "Notifications resumed."
        undo_id = _save_undo(state, {"kind": "mute", "prev": prev_muted}, now)
        _record_action_log(state, "unmute", summary, now)
        return True, html.escape(summary), False, undo_id

    if atype == "bedtime":
        prev_muted = int(state.get("mutedUntilMs") or 0)
        prev_ov = dict(state["sleepOverride"]) if isinstance(state.get("sleepOverride"), dict) else None
        prev_prefs = jules_config.get_prefs(cfg)
        end_hhmm = str(prev_prefs.get("quiet.end") or "07:30")
        until_ms = _next_hhmm_ms(end_hhmm, now)
        state["mutedUntilMs"] = until_ms
        jules_config.set_pref(cfg, "quiet.morningDigest", True)
        if target.lower() in ("hold_nodisplay", "nodisplay", "screen_off"):
            state["sleepOverride"] = {"mode": "hold_nodisplay", "untilMs": until_ms, "ts": now}
            sleep_note = "PC held awake (screen off allowed)"
        elif target.lower() in ("allow", "sleep"):
            state["sleepOverride"] = {"mode": "allow", "untilMs": until_ms, "ts": now}
            sleep_note = "PC allowed to sleep"
        else:
            sleep_note = "active builds still stay awake"
        _save_cfg(plugin_data_dir, cfg)
        summary = f"Bedtime mode on until {end_hhmm}: non-urgent pings muted, morning digest queued, {sleep_note}."
        undo_id = _save_undo(
            state,
            {"kind": "bedtime", "prevMuted": prev_muted, "prevOv": prev_ov, "prevDigest": bool(prev_prefs.get("quiet.morningDigest", True))},
            now,
        )
        _record_action_log(state, "bedtime", summary, now)
        return True, html.escape(summary), True, undo_id

    if atype == "set_pref":
        try:
            old_val, new_val = jules_config.set_pref(cfg, target, text)
        except ValueError as exc:
            return False, html.escape(str(exc)), False, None
        _save_cfg(plugin_data_dir, cfg)
        if jules_config.is_worker_pref_key(target):
            reset_chat_workers()
        summary = f"Set {target}: {old_val} -> {new_val}"
        undo_id = _save_undo(state, {"kind": "pref", "key": target, "prev": old_val}, now)
        _record_action_log(state, "set_pref", summary, now)
        return True, f"Set <code>{html.escape(target)}</code>: <code>{html.escape(str(old_val))}</code> → <code>{html.escape(str(new_val))}</code>", True, undo_id

    if atype == "apply_preset":
        prev_prefs = jules_config.get_prefs(cfg)
        prev_active = cfg.get("activePreset")
        p_name = (target or text).strip().lower()
        try:
            jules_config.apply_preset(cfg, p_name)
        except ValueError as exc:
            return False, html.escape(str(exc)), False, None
        _save_cfg(plugin_data_dir, cfg)
        reset_chat_workers()
        summary = f"Applied preset '{p_name}'."
        undo_id = _save_undo(state, {"kind": "preset", "prevPrefs": prev_prefs, "prevActive": prev_active}, now)
        _record_action_log(state, "apply_preset", summary, now)
        return True, f"Applied preset <code>{html.escape(p_name)}</code>.", True, undo_id

    if atype == "focus":
        prev_focus = dict(state["focusProject"]) if isinstance(state.get("focusProject"), dict) else None
        if not target or target.lower() in ("off", "clear", "none", "unfocus"):
            state["focusProject"] = None
            summary = "Project focus cleared."
        else:
            dur_ms = jules_config.parse_duration_ms(text, now_ms=now) if text else None
            until_ms = (now + dur_ms) if dur_ms else None
            state["focusProject"] = {"project": target, "untilMs": until_ms, "ts": now}
            summary = f"Focusing unaddressed replies on '{target}' ({_format_hold_until(until_ms)})."
        undo_id = _save_undo(state, {"kind": "focus", "prev": prev_focus}, now)
        _record_action_log(state, "focus", summary, now)
        return True, html.escape(summary), False, undo_id

    if atype == "remind":
        rems = state.setdefault("userReminders", [])
        rid = secrets.token_hex(2)
        if target and len(target) >= 6 and all(ch in "0123456789abcdefABCDEF-" for ch in target):
            entry = {"id": rid, "watchConvId": target[:36], "text": text or f"Watch {target[:8]}", "ts": now}
            summary = f"Watching session {target[:8]}: {entry['text']}"
        else:
            dur_ms = jules_config.parse_duration_ms(target or "15m", now_ms=now)
            if not dur_ms:
                return False, "Couldn't parse reminder time.", False, None
            entry = {"id": rid, "dueAtMs": now + dur_ms, "text": text or "Reminder", "ts": now}
            summary = f"Reminder set ({_format_hold_until(entry['dueAtMs'])}): {entry['text']}"
        rems.append(entry)
        undo_id = _save_undo(state, {"kind": "remind", "id": rid}, now)
        _record_action_log(state, "remind", summary, now)
        return True, html.escape(summary), False, undo_id

    if atype == "remember":
        fact = (text or target).strip()
        if not fact:
            return False, "Missing memory text.", False, None
        max_items = int(jules_config.get_pref(cfg, "memory.maxItems"))
        items = load_jules_memory(plugin_data_dir, now_ms=now, max_items=max_items)
        if len(items) >= max_items:
            return False, f"Memory cap ({max_items} items) reached. Run /forget first.", False, None
        mid = secrets.token_hex(2)
        items.append({"id": mid, "text": fact[:240], "ts": now, "pinned": False, "scope": None, "ttl_days": None})
        save_jules_memory(plugin_data_dir, items, max_items=max_items)
        reset_chat_workers()
        summary = f"Saved memory {mid}: {fact[:120]}"
        undo_id = _save_undo(state, {"kind": "remember", "id": mid}, now)
        _record_action_log(state, "remember", summary, now)
        return True, f"Saved memory <code>{mid}</code>: {html.escape(fact[:180])}", False, undo_id

    if atype == "forget":
        q = (target or text).strip().lower()
        max_items = int(jules_config.get_pref(cfg, "memory.maxItems"))
        items = load_jules_memory(plugin_data_dir, now_ms=now, max_items=max_items)
        kept = [it for it in items if it["id"].lower() != q and q not in it["text"].lower()]
        removed = len(items) - len(kept)
        if removed == 0:
            return False, f"No memory entry matched {html.escape(q)}.", False, None
        save_jules_memory(plugin_data_dir, kept, max_items=max_items)
        reset_chat_workers()
        summary = f"Forgot {removed} memory item(s) matching '{q}'."
        _record_action_log(state, "forget", summary, now)
        return True, html.escape(summary), False, None

    if atype == "reset_prefs":
        prev_prefs = jules_config.get_prefs(cfg)
        prev_active = cfg.get("activePreset")
        key = target if target and target.lower() != "all" else None
        try:
            jules_config.reset_prefs(cfg, key=key)
        except ValueError as exc:
            return False, html.escape(str(exc)), False, None
        _save_cfg(plugin_data_dir, cfg)
        reset_chat_workers()
        summary = f"Reset {key}." if key else "Reset all preferences to defaults (credentials kept)."
        undo_id = _save_undo(state, {"kind": "preset", "prevPrefs": prev_prefs, "prevActive": prev_active}, now)
        _record_action_log(state, "reset_prefs", summary, now)
        return True, html.escape(summary), True, undo_id

    return False, f"Unsupported control action: {html.escape(atype)}", False, None


def apply_undo(
    undo_id: str,
    cfg: dict,
    state: dict,
    plugin_data_dir: Path,
    now_ms: int | None = None,
) -> tuple[bool, str, bool]:
    """Revert one auto-executed action snapshot; returns `(ok, message, cfg_changed)`."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    u_map = state.get("undoActions")
    if not isinstance(u_map, dict) or undo_id not in u_map:
        return False, "Undo expired or already used.", False
    snap = u_map.pop(undo_id)
    if not isinstance(snap, dict) or now - int(snap.get("ts") or 0) > UNDO_TTL_MS:
        return False, "Undo expired.", False
    kind = str(snap.get("kind") or "")
    cfg_changed = False

    if kind == "sleep_override":
        state["sleepOverride"] = snap.get("prev")
        msg = "Reverted sleep guard override."
    elif kind == "mute":
        state["mutedUntilMs"] = int(snap.get("prev") or 0)
        msg = "Reverted mute state."
    elif kind == "bedtime":
        state["mutedUntilMs"] = int(snap.get("prevMuted") or 0)
        state["sleepOverride"] = snap.get("prevOv")
        jules_config.set_pref(cfg, "quiet.morningDigest", bool(snap.get("prevDigest", True)))
        _save_cfg(plugin_data_dir, cfg)
        cfg_changed = True
        msg = "Reverted bedtime mode."
    elif kind == "pref":
        jules_config.set_pref(cfg, str(snap["key"]), snap["prev"])
        _save_cfg(plugin_data_dir, cfg)
        if jules_config.is_worker_pref_key(str(snap["key"])):
            reset_chat_workers()
        cfg_changed = True
        msg = f"Restored {snap['key']} to {snap['prev']}."
    elif kind == "preset":
        cfg["prefs"] = dict(snap["prevPrefs"])
        if snap.get("prevActive"):
            cfg["activePreset"] = snap["prevActive"]
        else:
            cfg.pop("activePreset", None)
        jules_config._sync_legacy_keys(cfg, cfg["prefs"])
        _save_cfg(plugin_data_dir, cfg)
        reset_chat_workers()
        cfg_changed = True
        msg = "Restored previous preferences."
    elif kind == "focus":
        state["focusProject"] = snap.get("prev")
        msg = "Reverted project focus."
    elif kind == "remind":
        rid = str(snap.get("id") or "")
        state["userReminders"] = [r for r in (state.get("userReminders") or []) if str(r.get("id") or "") != rid]
        msg = "Removed reminder."
    elif kind == "remember":
        mid = str(snap.get("id") or "")
        max_items = int(jules_config.get_pref(cfg, "memory.maxItems"))
        items = load_jules_memory(plugin_data_dir, now_ms=now, max_items=max_items)
        save_jules_memory(plugin_data_dir, [it for it in items if it.get("id") != mid], max_items=max_items)
        reset_chat_workers()
        msg = "Removed saved memory item."
    else:
        return False, "Nothing to undo.", False

    _record_action_log(state, "undo", msg, now)
    return True, msg, cfg_changed


def build_brake_quick_buttons() -> list[list[dict]]:
    """1-tap fallback buttons shown when quota brake blocks LLM calls."""
    return [
        [
            {"text": "Stay Awake 4h", "callback_data": "qact:stayawake:4h"},
            {"text": "Allow Sleep", "callback_data": "qact:allowsleep"},
        ],
        [
            {"text": "Bedtime", "callback_data": "qact:bedtime"},
            {"text": "Mute 2h", "callback_data": "qact:mute:2h"},
            {"text": "Resume", "callback_data": "qact:unmute"},
        ],
    ]


def build_settings_buttons(cfg: dict) -> list[list[dict]]:
    prefs = jules_config.get_prefs(cfg)
    active = str(cfg.get("activePreset") or "balanced")
    presets = list(jules_config.list_presets(cfg).keys())
    preset_rows: list[list[dict]] = []
    cur_row: list[dict] = []
    for name in presets[:8]:
        mark = "✓ " if name == active else ""
        cur_row.append({"text": f"{mark}{name}", "callback_data": f"cfgp:{name}"})
        if len(cur_row) == 2:
            preset_rows.append(cur_row)
            cur_row = []
    if cur_row:
        preset_rows.append(cur_row)

    toggle_rows = [
        [
            {"text": f"Quiet: {'ON' if prefs['quiet.enabled'] else 'OFF'}", "callback_data": "cfgt:quiet.enabled"},
            {"text": f"Voice: {'ON' if prefs['worker.julesVoice'] else 'OFF'}", "callback_data": "cfgt:worker.julesVoice"},
        ],
        [
            {"text": f"Digest: {'ON' if prefs['quiet.morningDigest'] else 'OFF'}", "callback_data": "cfgt:quiet.morningDigest"},
            {"text": f"Display: {'ON' if prefs['power.keepDisplayOn'] else 'OFF'}", "callback_data": "cfgt:power.keepDisplayOn"},
        ],
        [
            {"text": "Reset defaults", "callback_data": "cfgt:reset"},
        ],
    ]
    return preset_rows + toggle_rows
