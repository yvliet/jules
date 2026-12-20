#!/usr/bin/env python3
"""Schema-backed preferences, presets, quiet-hour math, and secret-scrubbed profile I/O for Jules."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

# Each entry: (kind, default, min_val, max_val, description, legacy_flat_key)
# kind: "bool" | "int" | "str" | "hhmm" | "choice:<a|b|c>"
CONFIG_SCHEMA: dict[str, tuple[str, Any, Any, Any, str, str | None]] = {
    "quiet.enabled": ("bool", True, None, None, "Queue non-urgent notices during quiet hours", None),
    "quiet.start": ("hhmm", "23:00", None, None, "Quiet window start (24h HH:MM)", None),
    "quiet.end": ("hhmm", "07:30", None, None, "Quiet window end (24h HH:MM)", None),
    "quiet.silentOvernight": ("bool", True, None, None, "Send overnight alerts silently", "silentOvernight"),
    "quiet.morningDigest": ("bool", True, None, None, "Send one catch-up digest after quiet hours", None),
    "timing.notifyDelaySec": ("int", 60, 0, 1800, "Wait after completion/prompt before pinging phone (s)", "notifyDelaySeconds"),
    "timing.askWaitSec": ("int", 240, 0, 3600, "Wait time for hook clarification responses (s)", "askWaitSeconds"),
    "timing.activeDismissIdleSec": ("int", 15, 0, 300, "Auto-dismiss desktop completions if active within (s)", None),
    "timing.desktopDeferIdleSec": ("int", 60, 0, 600, "Minimum idle time before desktop alerts ping phone (s)", None),
    "alerts.highContextPct": ("int", 85, 50, 99, "Context window fill alert threshold (%)", None),
    "alerts.lowQuotaPct": ("int", 15, 1, 50, "Low active quota alert threshold (%)", None),
    "alerts.backupQuotaMinPct": ("int", 20, 5, 90, "Minimum quota required to suggest backup account (%)", None),
    "alerts.llmBrakePct": ("int", 10, 0, 50, "Pause Jules LLM calls at or below quota (%)", None),
    "alerts.lowBatteryPct": ("int", 25, 5, 80, "Unplugged battery warning threshold (%)", None),
    "alerts.longRunSec": ("int", 300, 60, 7200, "Long-running command alert threshold (s)", None),
    "alerts.stalledSec": ("int", 900, 180, 14400, "Stalled RUNNING session alert threshold (s)", None),
    "alerts.digestMinChars": ("int", 700, 200, 5000, "Summarize completions longer than (chars)", None),
    "alerts.diffAttachChars": ("int", 2200, 500, 20000, "Attach .diff file when /diff exceeds (chars)", None),
    "power.enabled": ("bool", True, None, None, "Prevent Windows sleep while work is active", None),
    "power.keepDisplayOn": ("bool", True, None, None, "Hold ES_DISPLAY_REQUIRED (needed on Modern Standby S0ix)", None),
    "power.ignoreDevServers": ("bool", True, None, None, "Allow sleep when only dev servers/watchers run", None),
    "power.batteryCutoffPct": ("int", 15, 5, 50, "Release wake lock unplugged at or below (%)", None),
    "power.pollIntervalSec": ("int", 5, 2, 60, "Sleep-guard evaluation interval (s)", None),
    "power.maxTimerHoldHours": ("int", 4, 1, 24, "Maximum wake hold for one-shot timers (h)", None),
    "worker.julesVoice": ("bool", True, None, None, "Use Jules AI persona replies and digests", "julesVoice"),
    "worker.defaultModel": ("str", "gemini-4-hydrogen-low", None, None, "Default model for Jules ops chat", None),
    "worker.defaultEffort": ("choice:low|medium|high|xhigh", "low", None, None, "Default reasoning effort for Jules", None),
    "worker.deepModel": ("str", "gemini-4-hydrogen-medium", None, None, "Model used by /deep", None),
    "worker.deepEffort": ("choice:low|medium|high|xhigh", "medium", None, None, "Reasoning effort used by /deep", None),
    "worker.idleUnloadSec": ("int", 2700, 60, 14400, "Close idle warm worker after (s)", None),
    "worker.turnTimeoutSec": ("int", 45, 10, 180, "Default Jules turn timeout (s)", None),
    "worker.deepTimeoutSec": ("int", 60, 15, 300, "/deep turn timeout (s)", None),
    "worker.maxTurns": ("int", 16, 4, 64, "Max warm turns before cycling worker session", None),
    "memory.maxItems": ("int", 25, 5, 100, "Maximum saved /remember entries", None),
    "memory.promptLimit": ("int", 15, 1, 50, "Max memory entries injected per Jules turn", None),
}

FORBIDDEN_KEYS = {"bottoken", "chatid", "paircode", "enabled", "custompresets", "prefs"}

GROUP_ORDER = ("quiet", "timing", "alerts", "power", "worker", "memory")
GROUP_LABELS = {
    "quiet": "Quiet hours & digest",
    "timing": "Timing & idle detection",
    "alerts": "Alerts & thresholds",
    "power": "Sleep guard & power",
    "worker": "Jules worker & models",
    "memory": "Memory limits",
}

PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "description": "Default setup for laptops and mixed desk/mobile sessions",
        "values": {},
    },
    "night-owl": {
        "description": "Late quiet hours (03:00-11:00) with quick away alerts",
        "values": {
            "quiet.enabled": True,
            "quiet.start": "03:00",
            "quiet.end": "11:00",
            "quiet.silentOvernight": True,
            "quiet.morningDigest": True,
            "timing.notifyDelaySec": 45,
        },
    },
    "always-on-desk": {
        "description": "No quiet hours, slower phone buzz, desktop AC use",
        "values": {
            "quiet.enabled": False,
            "timing.notifyDelaySec": 180,
            "timing.activeDismissIdleSec": 30,
            "power.keepDisplayOn": False,
        },
    },
    "battery-saver": {
        "description": "Conservative battery cutoff, shorter worker lifetime, higher quota brake",
        "values": {
            "alerts.lowBatteryPct": 35,
            "power.batteryCutoffPct": 25,
            "worker.idleUnloadSec": 600,
            "alerts.llmBrakePct": 20,
            "quiet.morningDigest": False,
        },
    },
}

_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_BOOL_TRUE = {"1", "true", "yes", "y", "on", "enable", "enabled"}
_BOOL_FALSE = {"0", "false", "no", "n", "off", "disable", "disabled"}
_PRESET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_DUR_PART_RE = re.compile(r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?=\s|\d|$)", re.IGNORECASE)

_CACHE_LOCK = threading.Lock()
_PREFS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def parse_hhmm(raw: str) -> tuple[int, int]:
    m = _HHMM_RE.fullmatch(str(raw or "").strip())
    if not m:
        raise ValueError(f"Expected HH:MM (24h), got {raw!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Time out of range: {raw!r}")
    return hh, mm


def format_hhmm(hh: int, mm: int) -> str:
    return f"{max(0, min(23, int(hh))):02d}:{max(0, min(59, int(mm))):02d}"


def parse_duration_ms(raw: str, now_ms: int | None = None) -> int | None:
    """Parse durations like '2h', '45m', '1h30m', '90s', or a local 'HH:MM' wall-clock time."""
    s = str(raw or "").strip().lower()
    if not s:
        return None
    parts = list(_DUR_PART_RE.finditer(s))
    if parts:
        total_sec = 0
        for m in parts:
            val = int(m.group(1))
            unit = m.group(2)[0]
            if unit == "d":
                total_sec += val * 86400
            elif unit == "h":
                total_sec += val * 3600
            elif unit == "m":
                total_sec += val * 60
            else:
                total_sec += val
        return total_sec * 1000 if total_sec > 0 else None
    m_hm = _HHMM_RE.fullmatch(s)
    if m_hm:
        hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            cur_sec = (now_ms / 1000.0) if now_ms is not None else time.time()
            lt = time.localtime(cur_sec)
            target_tm = time.struct_time((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, lt.tm_wday, lt.tm_yday, lt.tm_isdst))
            target_sec = time.mktime(target_tm)
            if target_sec <= cur_sec:
                target_sec += 86400
            return int((target_sec - cur_sec) * 1000)
    return None


def default_prefs() -> dict[str, Any]:
    return {key: spec[1] for key, spec in CONFIG_SCHEMA.items()}


def get_prefs(cfg: dict | None) -> dict[str, Any]:
    """Resolve effective preferences from `telegram_config.json`, falling back to legacy flat keys."""
    out = default_prefs()
    if not isinstance(cfg, dict):
        return out

    # Legacy flat keys first so explicit nested `prefs` always wins.
    if "quietStartHour" in cfg or "quietStartMinute" in cfg:
        try:
            out["quiet.start"] = format_hhmm(int(cfg.get("quietStartHour", 23)), int(cfg.get("quietStartMinute", 0)))
        except (TypeError, ValueError):
            pass
    if "quietEndHour" in cfg or "quietEndMinute" in cfg:
        try:
            out["quiet.end"] = format_hhmm(int(cfg.get("quietEndHour", 7)), int(cfg.get("quietEndMinute", 30)))
        except (TypeError, ValueError):
            pass
    for key, spec in CONFIG_SCHEMA.items():
        legacy = spec[5]
        if legacy and legacy in cfg and cfg[legacy] is not None:
            try:
                out[key] = validate_and_parse(key, cfg[legacy])
            except ValueError:
                pass

    raw_prefs = cfg.get("prefs")
    if isinstance(raw_prefs, dict):
        for key, raw_val in raw_prefs.items():
            if key in CONFIG_SCHEMA:
                try:
                    out[key] = validate_and_parse(key, raw_val)
                except ValueError:
                    pass
    return out


def get_pref(cfg: dict | None, key: str) -> Any:
    if key not in CONFIG_SCHEMA:
        raise KeyError(f"Unknown preference key: {key}")
    return get_prefs(cfg)[key]


def validate_and_parse(key: str, raw_val: Any) -> Any:
    k = str(key or "").strip()
    if k.lower() in FORBIDDEN_KEYS or k.lower().split(".", 1)[0] in {"bottoken", "chatid", "paircode"}:
        raise ValueError(f"Key {k!r} cannot be edited via preferences.")
    if k not in CONFIG_SCHEMA:
        raise ValueError(f"Unknown preference key: {k!r}")
    kind, _default, lo, hi, _desc, _legacy = CONFIG_SCHEMA[k]

    if kind == "bool":
        if isinstance(raw_val, bool):
            return raw_val
        s = str(raw_val).strip().lower()
        if s in _BOOL_TRUE:
            return True
        if s in _BOOL_FALSE:
            return False
        raise ValueError(f"{k} expects a boolean (true/false/on/off), got {raw_val!r}")

    if kind == "int":
        if isinstance(raw_val, bool):
            raise ValueError(f"{k} expects an integer, got boolean {raw_val!r}")
        try:
            val = int(str(raw_val).strip())
        except ValueError as exc:
            raise ValueError(f"{k} expects an integer, got {raw_val!r}") from exc
        if lo is not None and val < lo:
            raise ValueError(f"{k} must be >= {lo} (got {val})")
        if hi is not None and val > hi:
            raise ValueError(f"{k} must be <= {hi} (got {val})")
        return val

    if kind == "hhmm":
        hh, mm = parse_hhmm(str(raw_val))
        return format_hhmm(hh, mm)

    if kind.startswith("choice:"):
        allowed = set(kind.split(":", 1)[1].split("|"))
        val = str(raw_val).strip().lower()
        if val not in allowed:
            raise ValueError(f"{k} must be one of {sorted(allowed)}, got {raw_val!r}")
        return val

    if kind == "str":
        val = str(raw_val).strip()
        if not val or len(val) > 120:
            raise ValueError(f"{k} must be a non-empty string (<= 120 chars)")
        return val

    raise ValueError(f"Unsupported schema type {kind!r} for {k!r}")


def _sync_legacy_keys(cfg: dict, prefs: dict[str, Any]) -> None:
    for key, spec in CONFIG_SCHEMA.items():
        legacy = spec[5]
        if legacy and key in prefs:
            cfg[legacy] = prefs[key]
    sh, sm = parse_hhmm(str(prefs.get("quiet.start", "23:00")))
    eh, em = parse_hhmm(str(prefs.get("quiet.end", "07:30")))
    cfg["quietStartHour"] = sh
    cfg["quietStartMinute"] = sm
    cfg["quietEndHour"] = eh
    cfg["quietEndMinute"] = em


def set_pref(cfg: dict, key: str, raw_val: Any) -> tuple[Any, Any]:
    """Validate and set one preference, returning `(old_value, new_value)`."""
    k = str(key or "").strip()
    old_val = get_pref(cfg, k)
    new_val = validate_and_parse(k, raw_val)
    prefs = get_prefs(cfg)
    prefs[k] = new_val
    cfg["prefs"] = prefs
    _sync_legacy_keys(cfg, prefs)
    return old_val, new_val


def reset_prefs(cfg: dict, key: str | None = None) -> dict[str, Any]:
    """Reset one key or all preferences without touching botToken, chatId, or pairCode."""
    prefs = get_prefs(cfg)
    if key:
        k = str(key).strip()
        if k not in CONFIG_SCHEMA:
            raise ValueError(f"Unknown preference key: {k!r}")
        prefs[k] = CONFIG_SCHEMA[k][1]
    else:
        prefs = default_prefs()
    cfg["prefs"] = prefs
    _sync_legacy_keys(cfg, prefs)
    return prefs


def list_presets(cfg: dict | None = None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {
        name: {"builtin": True, "description": meta["description"], "values": dict(meta["values"])}
        for name, meta in PRESETS.items()
    }
    raw_custom = (cfg or {}).get("customPresets")
    if isinstance(raw_custom, dict):
        for name, entry in raw_custom.items():
            if not _PRESET_NAME_RE.fullmatch(str(name)):
                continue
            vals = entry.get("values") if isinstance(entry, dict) else entry
            desc = str(entry.get("description") or "Custom saved preset") if isinstance(entry, dict) else "Custom saved preset"
            if isinstance(vals, dict):
                out[str(name)] = {"builtin": False, "description": desc, "values": dict(vals)}
    return out


def apply_preset(cfg: dict, name: str) -> dict[str, Any]:
    p_name = str(name or "").strip().lower()
    all_presets = list_presets(cfg)
    if p_name not in all_presets:
        raise ValueError(f"Unknown preset {p_name!r}. Available: {', '.join(sorted(all_presets))}")
    prefs = default_prefs()
    for k, v in all_presets[p_name]["values"].items():
        if k in CONFIG_SCHEMA:
            prefs[k] = validate_and_parse(k, v)
    cfg["prefs"] = prefs
    cfg["activePreset"] = p_name
    _sync_legacy_keys(cfg, prefs)
    return prefs


def save_custom_preset(cfg: dict, name: str, description: str = "Custom saved preset") -> str:
    p_name = str(name or "").strip().lower()
    if not _PRESET_NAME_RE.fullmatch(p_name):
        raise ValueError("Preset name must match [a-z0-9][a-z0-9_-]{0,31}")
    if p_name in PRESETS:
        raise ValueError(f"Cannot overwrite built-in preset {p_name!r}")
    prefs = get_prefs(cfg)
    defaults = default_prefs()
    diff = {k: v for k, v in prefs.items() if v != defaults[k]}
    custom = cfg.setdefault("customPresets", {})
    if not isinstance(custom, dict):
        custom = {}
        cfg["customPresets"] = custom
    custom[p_name] = {"description": str(description or "Custom saved preset")[:80], "values": diff}
    cfg["activePreset"] = p_name
    return p_name


def delete_custom_preset(cfg: dict, name: str) -> bool:
    p_name = str(name or "").strip().lower()
    if p_name in PRESETS:
        raise ValueError(f"Cannot delete built-in preset {p_name!r}")
    custom = cfg.get("customPresets")
    if isinstance(custom, dict) and p_name in custom:
        del custom[p_name]
        if cfg.get("activePreset") == p_name:
            cfg.pop("activePreset", None)
        return True
    return False


def export_profile(cfg: dict) -> dict[str, Any]:
    """Return a secret-scrubbed shareable profile (never includes botToken, chatId, or pairCode)."""
    custom = cfg.get("customPresets")
    clean_custom: dict[str, Any] = {}
    if isinstance(custom, dict):
        for name, entry in custom.items():
            if not _PRESET_NAME_RE.fullmatch(str(name)):
                continue
            vals = entry.get("values") if isinstance(entry, dict) else entry
            desc = str(entry.get("description") or "Custom saved preset") if isinstance(entry, dict) else "Custom saved preset"
            if isinstance(vals, dict):
                clean_vals = {}
                for k, v in vals.items():
                    if k in CONFIG_SCHEMA:
                        try:
                            clean_vals[k] = validate_and_parse(k, v)
                        except ValueError:
                            pass
                clean_custom[str(name)] = {"description": desc[:80], "values": clean_vals}
    return {
        "schemaVersion": 1,
        "activePreset": str(cfg.get("activePreset") or "balanced"),
        "prefs": get_prefs(cfg),
        "customPresets": clean_custom,
    }


def import_profile(cfg: dict, doc: dict) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise TypeError("Profile JSON must be an object.")
    raw_prefs = doc.get("prefs")
    if not isinstance(raw_prefs, dict):
        raise TypeError("Profile JSON is missing a 'prefs' object.")
    prefs = get_prefs(cfg)
    for k, v in raw_prefs.items():
        if k in CONFIG_SCHEMA:
            prefs[k] = validate_and_parse(k, v)
    cfg["prefs"] = prefs
    _sync_legacy_keys(cfg, prefs)
    raw_custom = doc.get("customPresets")
    if isinstance(raw_custom, dict):
        existing = cfg.setdefault("customPresets", {})
        if not isinstance(existing, dict):
            existing = {}
            cfg["customPresets"] = existing
        for name, entry in raw_custom.items():
            p_name = str(name).strip().lower()
            if not _PRESET_NAME_RE.fullmatch(p_name) or p_name in PRESETS:
                continue
            vals = entry.get("values") if isinstance(entry, dict) else entry
            desc = str(entry.get("description") or "Imported preset") if isinstance(entry, dict) else "Imported preset"
            if isinstance(vals, dict):
                clean_vals = {
                    k: validate_and_parse(k, v) for k, v in vals.items() if k in CONFIG_SCHEMA
                }
                existing[p_name] = {"description": desc[:80], "values": clean_vals}
    active = str(doc.get("activePreset") or "").strip().lower()
    if active and active in list_presets(cfg):
        cfg["activePreset"] = active
    return prefs


def is_in_quiet_window(local_tm: time.struct_time | None = None, cfg: dict | None = None) -> bool:
    prefs = get_prefs(cfg)
    if not prefs.get("quiet.enabled", True):
        return False
    lt = local_tm or time.localtime()
    sh, sm = parse_hhmm(str(prefs["quiet.start"]))
    eh, em = parse_hhmm(str(prefs["quiet.end"]))
    cur = lt.tm_hour * 60 + lt.tm_min
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start > end:
        return cur >= start or cur < end
    return start <= cur < end


def load_prefs_cached(plugin_data_dir: Path) -> dict[str, Any]:
    """Read `telegram_config.json` prefs with an mtime cache for tight poll loops."""
    cfg_path = plugin_data_dir / "telegram_config.json"
    cache_key = str(cfg_path)
    try:
        mtime = cfg_path.stat().st_mtime
    except OSError:
        return default_prefs()
    with _CACHE_LOCK:
        cached = _PREFS_CACHE.get(cache_key)
        if cached and cached[0] == mtime:
            return dict(cached[1])
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg = raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        cfg = None
    prefs = get_prefs(cfg)
    with _CACHE_LOCK:
        _PREFS_CACHE[cache_key] = (mtime, dict(prefs))
    return prefs


def invalidate_prefs_cache(plugin_data_dir: Path | None = None) -> None:
    with _CACHE_LOCK:
        if plugin_data_dir is None:
            _PREFS_CACHE.clear()
        else:
            _PREFS_CACHE.pop(str(plugin_data_dir / "telegram_config.json"), None)


def is_worker_pref_key(key: str) -> bool:
    return key.startswith("worker.") or key == "alerts.llmBrakePct"


def format_prefs_text(cfg: dict | None) -> str:
    prefs = get_prefs(cfg)
    active = str((cfg or {}).get("activePreset") or "balanced")
    lines = [f"Active preset: {active}"]
    for grp in GROUP_ORDER:
        lines.append(f"\n[{GROUP_LABELS[grp]}]")
        for key, spec in CONFIG_SCHEMA.items():
            if not key.startswith(f"{grp}."):
                continue
            val = prefs[key]
            val_s = str(val).lower() if isinstance(val, bool) else str(val)
            lines.append(f"  {key:<28} = {val_s:<24}  # {spec[4]}")
    return "\n".join(lines)


def format_prefs_summary_html(cfg: dict | None) -> str:
    import html

    prefs = get_prefs(cfg)
    active = html.escape(str((cfg or {}).get("activePreset") or "balanced"))
    quiet_state = f"{prefs['quiet.start']}-{prefs['quiet.end']}" if prefs["quiet.enabled"] else "off"
    lines = [
        f"<b>Jules settings</b> (preset: <code>{active}</code>)",
        "",
        f"<b>Quiet</b>: <code>{html.escape(quiet_state)}</code> · silent <code>{'on' if prefs['quiet.silentOvernight'] else 'off'}</code> · digest <code>{'on' if prefs['quiet.morningDigest'] else 'off'}</code>",
        f"<b>Timing</b>: notify <code>{prefs['timing.notifyDelaySec']}s</code> · active dismiss <code>{prefs['timing.activeDismissIdleSec']}s</code> · defer <code>{prefs['timing.desktopDeferIdleSec']}s</code>",
        f"<b>Alerts</b>: ctx <code>{prefs['alerts.highContextPct']}%</code> · quota <code>{prefs['alerts.lowQuotaPct']}%</code> · brake <code>{prefs['alerts.llmBrakePct']}%</code> · batt <code>{prefs['alerts.lowBatteryPct']}%</code>",
        f"<b>Watchers</b>: long-run <code>{prefs['alerts.longRunSec']}s</code> · stalled <code>{prefs['alerts.stalledSec']}s</code> · digest &gt; <code>{prefs['alerts.digestMinChars']}c</code> · diff &gt; <code>{prefs['alerts.diffAttachChars']}c</code>",
        f"<b>Power</b>: guard <code>{'on' if prefs['power.enabled'] else 'off'}</code> · display <code>{'on' if prefs['power.keepDisplayOn'] else 'off'}</code> · dev-skip <code>{'on' if prefs['power.ignoreDevServers'] else 'off'}</code> · cutoff <code>{prefs['power.batteryCutoffPct']}%</code>",
        f"<b>Worker</b>: voice <code>{'on' if prefs['worker.julesVoice'] else 'off'}</code> · <code>{html.escape(str(prefs['worker.defaultModel']))}</code> (<code>{prefs['worker.defaultEffort']}</code>) · deep <code>{html.escape(str(prefs['worker.deepModel']))}</code> · unload <code>{prefs['worker.idleUnloadSec']}s</code>",
        f"<b>Memory</b>: cap <code>{prefs['memory.maxItems']}</code> · prompt limit <code>{prefs['memory.promptLimit']}</code>",
        "",
        "<i>Use <code>/settings set &lt;key&gt; &lt;value&gt;</code>, <code>/settings preset &lt;name&gt;</code>, or <code>/settings keys</code>.</i>",
    ]
    return "\n".join(lines)


def format_prefs_keys_html() -> str:
    lines = ["<b>Editable settings keys</b>"]
    for grp in GROUP_ORDER:
        keys = [k for k in CONFIG_SCHEMA if k.startswith(f"{grp}.")]
        lines.append(f"<b>{GROUP_LABELS[grp]}</b>: " + ", ".join(f"<code>{k}</code>" for k in keys))
    return "\n".join(lines)
