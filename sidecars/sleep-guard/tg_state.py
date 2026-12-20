#!/usr/bin/env python3
"""Telegram bridge configuration, atomic JSON state, memory, locks, and shared Jules workers."""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

import jules_config
import jules_worker
import telemetry_reader


DEFAULT_NOTIFY_DELAY_SEC = 60


DEFAULT_ASK_WAIT_SEC = 240


SAFE_REQ_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,80}$")


TELEGRAM_API_BASE = "https://api.telegram.org"


BOT_COMMANDS = [
    {"command": "status", "description": "Active sessions, compute jobs, power and active quota"},
    {"command": "projects", "description": "Registered projects and active/recent task counts"},
    {"command": "tasks", "description": "Recent and running sessions (optional project filter)"},
    {"command": "inspect", "description": "Inspect a session's last prompt, output and metrics"},
    {"command": "diff", "description": "Git diff summary (and .diff attachment if large)"},
    {"command": "files", "description": "Git working-tree status and recent commits"},
    {"command": "subagents", "description": "List running subagents with cancel controls"},
    {"command": "search", "description": "Search across past chat transcripts (/search <query>)"},
    {"command": "web", "description": "Live web lookup (/web <query>)"},
    {"command": "deep", "description": "Higher-reasoning Jules analysis (/deep <query>)"},
    {"command": "model", "description": "Switch or inspect a session's model (/model [name] [id])"},
    {"command": "effort", "description": "Change a session's reasoning effort (/effort [level] [id])"},
    {"command": "new", "description": "Start a new task (/new [--model name] [--effort lvl] <project> <prompt>)"},
    {"command": "send", "description": "Send a follow-up prompt to a session (/send <id> <msg>)"},
    {"command": "remind", "description": "Set a timer or completion watch (/remind <15m|watch id> <msg>)"},
    {"command": "remember", "description": "Save a standing rule/fact for Jules (/remember <fact>)"},
    {"command": "memory", "description": "List saved Jules memory facts"},
    {"command": "forget", "description": "Remove a saved memory fact (/forget <id|keyword>)"},
    {"command": "pool", "description": "Saved account pool quotas, reset timers and swap picks"},
    {"command": "chats", "description": "Live and recent tok/s, cache hit % and context window"},
    {"command": "runs", "description": "Sleep guard state, live compute jobs and pending timers"},
    {"command": "brief", "description": "Recent completions, clarifications and context/quota alerts"},
    {"command": "ask", "description": "Ask Jules about active sessions, quotas or project actions"},
    {"command": "pause", "description": "Pause non-urgent notifications for N minutes"},
    {"command": "resume", "description": "Resume all Telegram notifications"},
    {"command": "jules", "description": "Toggle or reset AI voice (on | off | reset)"},
    {"command": "settings", "description": "View or change defaults, quiet hours, alerts and presets"},
    {"command": "bedtime", "description": "Quiet alerts until morning while keeping active builds safe"},
    {"command": "stayawake", "description": "Hold PC awake temporarily (/stayawake [2h|nodisplay])"},
    {"command": "allowsleep", "description": "Clear manual sleep hold and return to auto guard"},
    {"command": "focus", "description": "Pin unaddressed replies to one project (/focus <proj|off>)"},
    {"command": "history", "description": "Recent autonomous actions and setting changes"},
    {"command": "help", "description": "List commands and reply behavior"},
]


_WORKER_LOCK = threading.Lock()


_STATE_LOCK = threading.RLock()


_NOTIF_LOCK = threading.Lock()


_COMPLETION_OUT_LOCK = threading.Lock()


_SLASH_CACHE_LOCK = threading.Lock()


_SHARED_WORKER: jules_worker.JulesWorker | None = None


_SHARED_BG_WORKER: jules_worker.JulesWorker | None = None


_SHARED_DEEP_WORKER: jules_worker.JulesWorker | None = None


def _worker_prefs(plugin_data_dir: Path) -> dict:
    return jules_config.load_prefs_cached(plugin_data_dir)


def get_shared_jules_worker(plugin_data_dir: Path) -> jules_worker.JulesWorker:
    global _SHARED_WORKER
    with _WORKER_LOCK:
        if _SHARED_WORKER is None or _SHARED_WORKER.plugin_data_dir != plugin_data_dir:
            prefs = _worker_prefs(plugin_data_dir)
            _SHARED_WORKER = jules_worker.JulesWorker(
                plugin_data_dir,
                quota_floor_fn=lambda: telemetry_reader.get_active_quota_floor(),
                idle_unload_sec=float(prefs["worker.idleUnloadSec"]),
                turn_timeout_sec=float(prefs["worker.turnTimeoutSec"]),
                model=str(prefs["worker.defaultModel"]),
                effort=str(prefs["worker.defaultEffort"]),
                min_quota_pct=int(prefs["alerts.llmBrakePct"]),
                max_turns=int(prefs["worker.maxTurns"]),
                active_account_fn=lambda: telemetry_reader.get_active_account_name(),
            )
        return _SHARED_WORKER


def get_shared_bg_jules_worker(plugin_data_dir: Path) -> jules_worker.JulesWorker:
    """Dedicated background lane for completion digests and clarifications so chat never blocks notifications."""
    global _SHARED_BG_WORKER
    with _WORKER_LOCK:
        if _SHARED_BG_WORKER is None or _SHARED_BG_WORKER.plugin_data_dir != plugin_data_dir:
            prefs = _worker_prefs(plugin_data_dir)
            _SHARED_BG_WORKER = jules_worker.JulesWorker(
                plugin_data_dir,
                quota_floor_fn=lambda: telemetry_reader.get_active_quota_floor(),
                idle_unload_sec=float(prefs["worker.idleUnloadSec"]),
                turn_timeout_sec=float(prefs["worker.turnTimeoutSec"]),
                model=str(prefs["worker.defaultModel"]),
                effort=str(prefs["worker.defaultEffort"]),
                min_quota_pct=int(prefs["alerts.llmBrakePct"]),
                max_turns=int(prefs["worker.maxTurns"]),
                active_account_fn=lambda: telemetry_reader.get_active_account_name(),
            )
        return _SHARED_BG_WORKER


def get_shared_deep_jules_worker(plugin_data_dir: Path) -> jules_worker.JulesWorker:
    """Escalated medium-reasoning worker for /deep and complex debugging queries."""
    global _SHARED_DEEP_WORKER
    with _WORKER_LOCK:
        if _SHARED_DEEP_WORKER is None or _SHARED_DEEP_WORKER.plugin_data_dir != plugin_data_dir:
            prefs = _worker_prefs(plugin_data_dir)
            _SHARED_DEEP_WORKER = jules_worker.JulesWorker(
                plugin_data_dir,
                quota_floor_fn=lambda: telemetry_reader.get_active_quota_floor(),
                idle_unload_sec=min(900.0, float(prefs["worker.idleUnloadSec"])),
                turn_timeout_sec=float(prefs["worker.deepTimeoutSec"]),
                model=str(prefs["worker.deepModel"]),
                effort=str(prefs["worker.deepEffort"]),
                min_quota_pct=int(prefs["alerts.llmBrakePct"]),
                max_turns=int(prefs["worker.maxTurns"]),
                active_account_fn=lambda: telemetry_reader.get_active_account_name(),
            )
        return _SHARED_DEEP_WORKER


def shutdown_worker() -> None:
    global _SHARED_WORKER, _SHARED_BG_WORKER, _SHARED_DEEP_WORKER
    with _WORKER_LOCK:
        for attr in ("_SHARED_WORKER", "_SHARED_BG_WORKER", "_SHARED_DEEP_WORKER"):
            w = globals().get(attr)
            if w is not None:
                w.close()
                globals()[attr] = None


def get_app_data_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity"


def get_plugin_data_dir() -> Path:
    env_dir = os.environ.get("PLUGIN_DATA")
    if env_dir:
        return Path(env_dir)
    return get_app_data_dir() / "plugin_data" / "developer-standards"


def read_json_safe(path: Path) -> dict | None:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def atomic_write_json(target: Path, payload: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass


def safe_child_path(base_dir: Path, name: str, suffix: str = ".json") -> Path | None:
    """Resolve `<base_dir>/<name><suffix>` safely, blocking path traversal."""
    if not SAFE_REQ_ID_RE.fullmatch(str(name or "")):
        return None
    resolved_base = base_dir.resolve()
    candidate = (resolved_base / f"{name}{suffix}").resolve()
    if not candidate.is_relative_to(resolved_base):
        return None
    return candidate


def is_night_quiet_window(local_tm: time.struct_time | None = None, cfg: dict | None = None) -> bool:
    return jules_config.is_in_quiet_window(local_tm=local_tm, cfg=cfg)


def load_telegram_config(plugin_data_dir: Path) -> dict | None:
    cfg = read_json_safe(plugin_data_dir / "telegram_config.json")
    if not cfg or cfg.get("enabled") is False:
        return None
    token = str(cfg.get("botToken") or "").strip()
    if not token:
        return None
    return cfg


def load_telegram_state(plugin_data_dir: Path) -> dict:
    raw = read_json_safe(plugin_data_dir / "telegram_state.json") or {}
    return {
        "lastUpdateId": int(raw.get("lastUpdateId") or 0),
        "mutedUntilMs": int(raw.get("mutedUntilMs") or 0),
        "notifiedKeys": raw.get("notifiedKeys") if isinstance(raw.get("notifiedKeys"), dict) else {},
        "dismissedKeys": raw.get("dismissedKeys") if isinstance(raw.get("dismissedKeys"), dict) else {},
        "messageToReq": raw.get("messageToReq") if isinstance(raw.get("messageToReq"), dict) else {},
        "messageToMeta": raw.get("messageToMeta") if isinstance(raw.get("messageToMeta"), dict) else {},
        "pendingActions": raw.get("pendingActions") if isinstance(raw.get("pendingActions"), dict) else {},
        "telegramTriggered": raw.get("telegramTriggered") if isinstance(raw.get("telegramTriggered"), dict) else {},
        "sessionModelOverrides": raw.get("sessionModelOverrides") if isinstance(raw.get("sessionModelOverrides"), dict) else {},
        "ctxSnapshots": raw.get("ctxSnapshots") if isinstance(raw.get("ctxSnapshots"), dict) else {},
        "completionOutputs": raw.get("completionOutputs") if isinstance(raw.get("completionOutputs"), dict) else {},
        "nudgeMeta": raw.get("nudgeMeta") if isinstance(raw.get("nudgeMeta"), dict) else {},
        "recentAlerts": raw.get("recentAlerts") if isinstance(raw.get("recentAlerts"), list) else [],
        "overnightQueue": raw.get("overnightQueue") if isinstance(raw.get("overnightQueue"), list) else [],
        "userReminders": raw.get("userReminders") if isinstance(raw.get("userReminders"), list) else [],
        "lastOpsTurnAtMs": int(raw.get("lastOpsTurnAtMs") or 0),
        "lastOpsMeta": raw.get("lastOpsMeta") if isinstance(raw.get("lastOpsMeta"), dict) else None,
        "lastActiveSession": raw.get("lastActiveSession") if isinstance(raw.get("lastActiveSession"), dict) else None,
        "awaitingOther": raw.get("awaitingOther") if isinstance(raw.get("awaitingOther"), dict) else None,
        "sleepOverride": raw.get("sleepOverride") if isinstance(raw.get("sleepOverride"), dict) else None,
        "focusProject": raw.get("focusProject") if isinstance(raw.get("focusProject"), dict) else None,
        "undoActions": raw.get("undoActions") if isinstance(raw.get("undoActions"), dict) else {},
        "recentActions": raw.get("recentActions") if isinstance(raw.get("recentActions"), list) else [],
        "snoozedAlerts": raw.get("snoozedAlerts") if isinstance(raw.get("snoozedAlerts"), dict) else {},
    }


def save_telegram_state(plugin_data_dir: Path, state: dict, now_ms: int | None = None) -> None:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cutoff = now - 24 * 3600 * 1000
    action_cutoff = now - 30 * 60 * 1000
    awaiting = state.get("awaitingOther")
    if isinstance(awaiting, dict) and now - int(awaiting.get("ts") or 0) > 15 * 60 * 1000:
        state["awaitingOther"] = None
    state["notifiedKeys"] = {k: v for k, v in state.get("notifiedKeys", {}).items() if int(v or 0) > cutoff}
    state["dismissedKeys"] = {k: v for k, v in state.get("dismissedKeys", {}).items() if int(v or 0) > cutoff}
    msg_map = state.get("messageToReq", {})
    if len(msg_map) > 100:
        items = sorted(msg_map.items(), key=lambda kv: int((kv[1] or {}).get("ts") or 0))[-100:]
        state["messageToReq"] = dict(items)
    meta_map = state.get("messageToMeta", {})
    meta_kept = {k: v for k, v in meta_map.items() if isinstance(v, dict) and int(v.get("ts") or 0) > cutoff}
    if len(meta_kept) > 100:
        meta_kept = dict(sorted(meta_kept.items(), key=lambda kv: int((kv[1] or {}).get("ts") or 0))[-100:])
    state["messageToMeta"] = meta_kept
    act_map = state.get("pendingActions", {})
    state["pendingActions"] = {
        k: v for k, v in act_map.items() if isinstance(v, dict) and int(v.get("ts") or 0) > action_cutoff
    }
    trig_map = state.get("telegramTriggered") or {}
    state["telegramTriggered"] = {
        str(k).lower(): int(v) for k, v in trig_map.items() if isinstance(v, (int, float)) and int(v) > cutoff
    }
    alerts = state.get("recentAlerts") or []
    state["recentAlerts"] = [a for a in alerts if int((a or {}).get("ts") or 0) > cutoff][-12:]
    overnight = state.get("overnightQueue") or []
    state["overnightQueue"] = [q for q in overnight if int((q or {}).get("ts") or 0) > cutoff][-20:]
    rems = state.get("userReminders") or []
    state["userReminders"] = [r for r in rems if isinstance(r, dict)][-20:]
    ctx_snaps = state.get("ctxSnapshots") or {}
    if isinstance(ctx_snaps, dict) and len(ctx_snaps) > 60:
        kept_ctx = sorted(
            ((k, v) for k, v in ctx_snaps.items() if isinstance(v, dict)),
            key=lambda kv: int(kv[1].get("savedAtMs") or 0),
        )[-60:]
        state["ctxSnapshots"] = dict(kept_ctx)
    mod_ov = state.get("sessionModelOverrides") or {}
    if isinstance(mod_ov, dict) and len(mod_ov) > 60:
        kept_mod = sorted(
            ((k, v) for k, v in mod_ov.items() if isinstance(v, dict)),
            key=lambda kv: int(kv[1].get("setAtMs") or 0),
        )[-60:]
        state["sessionModelOverrides"] = dict(kept_mod)
    comp_outs = state.get("completionOutputs") or {}
    if isinstance(comp_outs, dict):
        kept_outs = [
            (k, v)
            for k, v in comp_outs.items()
            if isinstance(v, dict) and int(v.get("ts") or 0) > cutoff
        ]
        if len(kept_outs) > 25:
            kept_outs = sorted(kept_outs, key=lambda kv: int(kv[1].get("ts") or 0))[-25:]
        state["completionOutputs"] = dict(kept_outs)
    nudge_map = state.get("nudgeMeta") or {}
    if isinstance(nudge_map, dict):
        kept_nudges = [
            (k, v)
            for k, v in nudge_map.items()
            if isinstance(v, dict) and int(v.get("ts") or 0) > cutoff
        ]
        state["nudgeMeta"] = dict(kept_nudges[-40:])
    atomic_write_json(plugin_data_dir / "telegram_state.json", state)


def _set_last_active_session(
    state: dict | None,
    conv_id: str,
    short_id: str,
    title: str,
    project: str,
    ts_ms: int,
) -> None:
    if state is None or not conv_id:
        return
    prev = state.get("lastActiveSession")
    if isinstance(prev, dict) and int(prev.get("ts") or 0) > int(ts_ms or 0):
        return
    state["lastActiveSession"] = {
        "convId": str(conv_id),
        "shortId": str(short_id or str(conv_id)[:8]),
        "title": str(title or short_id)[:80],
        "project": str(project or "general"),
        "ts": int(ts_ms or 0),
    }


def _set_session_model_override(
    state: dict | None,
    conv_id: str,
    variant: dict,
    now_ms: int | None = None,
) -> dict | None:
    if state is None or not conv_id or not isinstance(variant, dict):
        return None
    now_v = int(now_ms if now_ms is not None else time.time() * 1000)
    rec = {
        "modelId": str(variant.get("modelId") or ""),
        "placeholder": str(variant.get("placeholder") or ""),
        "label": str(variant.get("label") or variant.get("modelId") or ""),
        "family": str(variant.get("family") or ""),
        "effort": str(variant.get("effort") or ""),
        "setAtMs": now_v,
    }
    state.setdefault("sessionModelOverrides", {})[str(conv_id).lower()] = rec
    return rec


def _store_completion_output(
    state: dict | None,
    conv_id: str,
    short_id: str,
    title: str,
    project: str,
    prompt: str,
    full_output: str,
    ts_ms: int,
    state_tag: str = "done",
    tps: float | int | None = None,
    cache_hit: int | None = None,
    ctx_pct: int | None = None,
    model: str | None = None,
) -> str:
    if state is None or not full_output:
        return ""
    out_key = f"{short_id or 'sess'}_{secrets.token_hex(3)}"
    rec: dict = {
        "convId": str(conv_id),
        "shortId": str(short_id or str(conv_id)[:8]),
        "title": str(title or short_id)[:80],
        "project": str(project or "general"),
        "stateTag": state_tag,
        "prompt": str(prompt or "")[:300],
        "fullOutput": str(full_output or "")[:12000],
        "ts": int(ts_ms or 0),
    }
    if tps is not None:
        rec["tps"] = tps
    if cache_hit is not None:
        rec["cacheHitPct"] = cache_hit
    if ctx_pct is not None:
        rec["ctxPct"] = ctx_pct
    if model:
        rec["model"] = str(model)
    state.setdefault("completionOutputs", {})[out_key] = rec
    return out_key


def _normalize_memory_item(it: dict) -> dict:
    return {
        "id": str(it["id"]),
        "text": str(it["text"])[:240],
        "ts": int(it.get("ts") or 0),
        "pinned": bool(it.get("pinned", False)),
        "scope": str(it["scope"]).strip() if it.get("scope") else None,
        "ttl_days": int(it["ttl_days"]) if it.get("ttl_days") is not None else None,
    }


def _prune_expired_memory(items: list[dict], now_ms: int | None = None) -> list[dict]:
    cur_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    kept = []
    for it in items:
        ttl = it.get("ttl_days")
        ts = int(it.get("ts") or 0)
        if ttl is not None and ttl > 0 and ts > 0 and (cur_ms - ts) > ttl * 86_400_000:
            continue
        kept.append(it)
    return kept


def load_jules_memory(plugin_data_dir: Path, now_ms: int | None = None, max_items: int = 25) -> list[dict]:
    mem_path = plugin_data_dir / "jules_memory.json"
    if not mem_path.exists():
        return []
    doc = read_json_safe(mem_path) or {}
    items = doc.get("items") if isinstance(doc.get("items"), list) else []
    normalized = [_normalize_memory_item(it) for it in items if isinstance(it, dict) and it.get("id") and it.get("text")]
    return _prune_expired_memory(normalized, now_ms=now_ms)[: max(1, int(max_items))]


def save_jules_memory(plugin_data_dir: Path, items: list[dict], max_items: int = 25) -> None:
    atomic_write_json(plugin_data_dir / "jules_memory.json", {"items": [_normalize_memory_item(it) for it in items[: max(1, int(max_items))]]})


def format_memory_prompt(plugin_data_dir: Path, project_scope: str | None = None, limit: int = 15, now_ms: int | None = None, max_items: int = 25) -> str:
    items = load_jules_memory(plugin_data_dir, now_ms=now_ms, max_items=max_items)
    if not items:
        return ""
    scope_low = (project_scope or "").strip().lower()
    prioritized = [
        it for it in items
        if it.get("pinned") or not it.get("scope") or (scope_low and scope_low in str(it.get("scope")).lower())
    ]
    chosen = (prioritized or items)[:limit]
    return "\n".join(f"- [{it['id']}] {str(it['text'])[:180]}" for it in chosen)


def _record_alert(state: dict, alert_type: str, summary_html: str, now_ms: int) -> None:
    alerts = state.setdefault("recentAlerts", [])
    alerts.append({"type": alert_type, "text": summary_html, "ts": now_ms})
    if len(alerts) > 20:
        state["recentAlerts"] = alerts[-20:]

def _record_action_log(state: dict, action_type: str, summary: str, now_ms: int) -> None:
    log = state.setdefault("recentActions", [])
    log.append({"type": action_type, "summary": str(summary)[:180], "ts": int(now_ms)})
    if len(log) > 30:
        state["recentActions"] = log[-30:]


def reset_chat_workers() -> None:
    """Reset cached foreground/bg/deep workers (e.g., after /remember, /forget, or /settings updates)."""
    global _SHARED_WORKER, _SHARED_BG_WORKER, _SHARED_DEEP_WORKER
    with _WORKER_LOCK:
        for w in (_SHARED_WORKER, _SHARED_BG_WORKER, _SHARED_DEEP_WORKER):
            if w is not None:
                w.close()
        _SHARED_WORKER = None
        _SHARED_BG_WORKER = None
        _SHARED_DEEP_WORKER = None
