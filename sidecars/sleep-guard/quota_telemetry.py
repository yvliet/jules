#!/usr/bin/env python3
"""Account plan classification, projected quota pools, chat metrics, and quota bars."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from telemetry_core import (
    AGY_STATS_DIR,
    TELEMETRY_DATA_DIR,
    _CACHE_LOCK,
    _NO_PROXY_OPENER,
    _POOL_CACHE,
    _win_subprocess_kwargs,
    battery_level,
    context_level,
    format_duration_short,
    format_reset_left,
    quota_level,
    read_json_safe,
    resolve_hubs,
)


_STARTER_TIER_RE = re.compile(r"\b(?:free|starter)\b", re.IGNORECASE)


_FIVE_HOUR_RE = re.compile(r"5h|five", re.IGNORECASE)


_WEEKLY_RE = re.compile(r"week|7d", re.IGNORECASE)


_THIRD_PARTY_RE = re.compile(r"\b3p\b|third", re.IGNORECASE)


def _is_starter_or_free_tier(tier: str | None) -> bool:
    return bool(tier and _STARTER_TIER_RE.search(str(tier)))


def _is_5h_bucket(b: dict) -> bool:
    txt = f"{b.get('window', '')} {b.get('id', '')}"
    return bool(_FIVE_HOUR_RE.search(txt))


def _is_weekly_bucket(b: dict) -> bool:
    txt = f"{b.get('window', '')} {b.get('id', '')}"
    return bool(_WEEKLY_RE.search(txt))


def _is_3p_group(g: dict) -> bool:
    if not isinstance(g, dict):
        return False
    if g.get("shortLabel") == "3P":
        return True
    return bool(_THIRD_PARTY_RE.search(f"{g.get('displayName', '')} {g.get('id', '')}"))


def _group_has_available_bucket(g: dict | None) -> bool:
    if not isinstance(g, dict):
        return False
    for b in g.get("buckets") or []:
        if not isinstance(b, dict) or b.get("disabled"):
            continue
        if (
            isinstance(b.get("remainingPct"), (int, float))
            or bool(b.get("resetDone"))
            or isinstance(b.get("resetAtMs"), (int, float))
        ):
            return True
    return False


def _classify_account_plan(tier: str | None, has_5h: bool, has_weekly: bool) -> dict:
    raw = str(tier or "").strip()
    low = raw.lower()
    if "ultra" in low:
        return {"key": "ultra", "label": "Ultra", "rank": 4, "paid": True}
    if "trial" in low:
        return {"key": "trial", "label": "Pro · Trial", "rank": 2, "paid": True}
    if "enterprise" in low:
        return {"key": "enterprise", "label": "Enterprise", "rank": 3, "paid": True}
    if "pro" in low:
        return {"key": "pro", "label": "Pro", "rank": 3, "paid": True}
    if _is_starter_or_free_tier(raw) or (has_weekly and not has_5h):
        label = "Starter · Free" if ("starter" in low or not raw) else "Free"
        return {"key": "starter", "label": label, "rank": 1, "paid": False}
    clean = raw.replace("Google AI ", "").strip() or "Google AI"
    return {"key": "unknown", "label": clean, "rank": 2 if has_5h else 1, "paid": bool(has_5h)}


def _format_plan_tag(acc: dict) -> str:
    base = str(acc.get("planLabel") or acc.get("tier") or "").replace("Google AI ", "").strip()
    if acc.get("has3p"):
        return f"{base} · +3P" if base else "+3P"
    return base


def _backup_rank_key(acc: dict) -> tuple[int, float]:
    pct = acc.get("minPct")
    if not isinstance(pct, (int, float)):
        return (-1, -1.0)
    plan_rank = int(acc.get("planRank") or (2 if acc.get("has5h", True) else 1))
    tier_weight = plan_rank if float(pct) > 20 else 0
    return (tier_weight, float(pct))


def pick_best_backup_account(items: list[dict], min_pct_gt: float = -1.0) -> dict | None:
    best: dict | None = None
    best_key = (-1, -1.0)
    for acc in items or []:
        if not isinstance(acc, dict) or acc.get("active"):
            continue
        pct = acc.get("minPct")
        if not isinstance(pct, (int, float)) or float(pct) <= min_pct_gt:
            continue
        key = _backup_rank_key(acc)
        if best is None or key > best_key:
            best = acc
            best_key = key
    return best


def _sanitize_account_item(raw: dict, idx: int) -> dict:
    groups = raw.get("groups") or []
    gem = next(
        (
            g
            for g in groups
            if isinstance(g, dict)
            and not _is_3p_group(g)
            and (g.get("shortLabel") == "G" or "gemini" in str(g.get("displayName", "")).lower())
        ),
        next((g for g in groups if isinstance(g, dict) and not _is_3p_group(g)), {}),
    )
    third = next((g for g in groups if _is_3p_group(g)), None)
    has_3p = _group_has_available_bucket(third)

    buckets = [b for b in (gem.get("buckets") or []) if isinstance(b, dict)]
    tier_raw = str(raw.get("tier") or "").strip()
    starter_hint = _is_starter_or_free_tier(tier_raw)

    b5h = next((b for b in buckets if _is_5h_bucket(b)), None)
    if b5h is None and not starter_hint:
        b5h = next((b for b in buckets if not _is_weekly_bucket(b)), None)
    b7d = next((b for b in buckets if _is_weekly_bucket(b)), None)
    if b7d is None and not starter_hint:
        b7d = next((b for b in buckets if b is not b5h), None)

    has_5h = b5h is not None
    has_weekly = b7d is not None
    plan = _classify_account_plan(tier_raw, has_5h=has_5h, has_weekly=has_weekly)

    tp_buckets = [b for b in ((third or {}).get("buckets") or []) if isinstance(b, dict)] if has_3p else []
    tp5 = next((b for b in tp_buckets if _is_5h_bucket(b)), {})
    tp7 = next((b for b in tp_buckets if _is_weekly_bucket(b)), {})

    raw_name = str(raw.get("name") or "").strip()
    if not raw_name:
        email_local = str(raw.get("email") or "").split("@", 1)[0].strip()
        raw_name = email_local or f"acct-{idx + 1}"

    pct_5h = None
    if has_5h:
        g5_raw = raw.get("gemini5hPct")
        pct_5h = g5_raw if g5_raw is not None else (b5h or {}).get("remainingPct")
    pct_wk = raw.get("geminiWeeklyPct") if raw.get("geminiWeeklyPct") is not None else (b7d or {}).get("remainingPct")

    item = {
        "name": raw_name,
        "tier": tier_raw or plan["label"],
        "plan": plan["key"],
        "planLabel": plan["label"],
        "planRank": plan["rank"],
        "has5h": has_5h,
        "has3p": has_3p,
        "active": bool(raw.get("active")),
        "savedAtMs": int(raw.get("savedAtMs") or 0),
        "pct5h": pct_5h,
        "reset5hAtMs": (b5h or {}).get("resetAtMs") if has_5h else None,
        "pctWeekly": pct_wk,
        "resetWeeklyAtMs": (b7d or {}).get("resetAtMs"),
        "resetDone": bool(((b5h or {}).get("resetDone") if has_5h else False) or (b7d or {}).get("resetDone")),
        "minPct": raw.get("minPct"),
    }
    if has_3p:
        item["pct3p5h"] = tp5.get("remainingPct")
        item["pct3pWeekly"] = tp7.get("remainingPct")
    return item


def _project_pool_python_fallback(telemetry_dir: Path, now_ms: int) -> dict:
    raw = read_json_safe(telemetry_dir / "accounts.json") or {}
    active_email = str(raw.get("activeEmail") or "").strip().lower()
    raw_accounts = raw.get("accounts") if isinstance(raw.get("accounts"), list) else []
    resets_doc = read_json_safe(telemetry_dir / "global-resets.json") or {}
    global_resets = resets_doc.get("resets") if isinstance(resets_doc.get("resets"), list) else []

    items: list[dict] = []
    for idx, acc in enumerate(raw_accounts):
        if not isinstance(acc, dict):
            continue
        email = str(acc.get("email") or "").strip().lower()
        is_active = bool(active_email and email == active_email)
        saved_at = int(acc.get("savedAtMs") or 0)
        tier = str(acc.get("tier") or "")
        paid = bool(tier and not _is_starter_or_free_tier(tier))

        groups_out = []
        min_pct = None
        for g in acc.get("groups") or []:
            matched_global = False
            if not is_active and saved_at > 0:
                for ev in global_resets:
                    if not isinstance(ev, dict) or ev.get("retractedAtMs"):
                        continue
                    ann = ev.get("announcedAtMs")
                    if not isinstance(ann, (int, float)) or saved_at >= ann or ann > now_ms:
                        continue
                    plans = [str(p).lower() for p in (ev.get("plans") or ["all"])]
                    if "all" not in plans and not ("paid" in plans and paid):
                        continue
                    mods = [str(m).lower() for m in (ev.get("models") or [])]
                    if "all" in mods or "gemini" in mods:
                        matched_global = True
                        break
            b_out = []
            for b in g.get("buckets") or []:
                reset_at = b.get("resetAtMs")
                elapsed = not is_active and isinstance(reset_at, (int, float)) and reset_at > 0 and now_ms >= reset_at
                done = elapsed or (not is_active and matched_global)
                pct = 100 if done else b.get("remainingPct")
                if isinstance(pct, (int, float)):
                    min_pct = pct if min_pct is None else min(min_pct, pct)
                b_out.append({**b, "remainingPct": pct, "resetDone": done})
            groups_out.append({**g, "buckets": b_out})

        san = _sanitize_account_item(
            {
                **acc,
                "active": is_active,
                "minPct": min_pct,
                "groups": groups_out,
            },
            idx,
        )
        items.append(san)

    items.sort(key=lambda x: (0 if x["active"] else 1, -_backup_rank_key(x)[0], -_backup_rank_key(x)[1]))
    return {"activeAccount": next((x["name"] for x in items if x["active"]), None), "items": items, "source": "python"}


def get_projected_account_pool(
    telemetry_dir: Path | None = None,
    agy_stats_dir: Path | None = None,
    now_ms: int | None = None,
) -> dict:
    """Return sanitized account pool using agy-stats AccountStore.listProjected when available."""
    use_cache = telemetry_dir is None and agy_stats_dir is None and now_ms is None
    if use_cache:
        with _CACHE_LOCK:
            cached = _POOL_CACHE.get("default")
            if cached and (time.monotonic() - cached[0]) < 12.0:
                return cached[1]
    t_dir = telemetry_dir or TELEMETRY_DATA_DIR
    a_dir = agy_stats_dir or AGY_STATS_DIR
    now = int(now_ms if now_ms is not None else time.time() * 1000)

    store_mjs = a_dir / "src" / "telemetry" / "account-store.mjs"
    json_store_mjs = a_dir / "src" / "telemetry" / "json-store.mjs"
    accounts_file = t_dir / "accounts.json"
    resets_file = t_dir / "global-resets.json"

    if store_mjs.exists() and json_store_mjs.exists() and accounts_file.exists():
        script = (
            "import { pathToFileURL } from 'node:url';"
            "const { AccountStore } = await import(pathToFileURL(process.env.AG_STORE_PATH).href);"
            "const { readJsonSafeSync } = await import(pathToFileURL(process.env.AG_JSON_PATH).href);"
            "const store = new AccountStore({ storePath: process.env.AG_ACCOUNTS_FILE });"
            "const resetsDoc = readJsonSafeSync(process.env.AG_RESETS_FILE);"
            "const res = store.listProjected(null, Number(process.env.AG_NOW_MS), { globalResets: resetsDoc?.resets || null });"
            "console.log(JSON.stringify(res));"
        )
        env = {
            **os.environ,
            "AG_STORE_PATH": str(store_mjs),
            "AG_JSON_PATH": str(json_store_mjs),
            "AG_ACCOUNTS_FILE": str(accounts_file),
            "AG_RESETS_FILE": str(resets_file),
            "AG_NOW_MS": str(now),
        }
        try:
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=3.5,
                check=False,
                env=env,
                **_win_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                raw_items = parsed.get("items") or []
                items = [_sanitize_account_item(it, idx) for idx, it in enumerate(raw_items) if isinstance(it, dict)]
                items.sort(key=lambda x: (0 if x["active"] else 1, -_backup_rank_key(x)[0], -_backup_rank_key(x)[1]))
                res_obj = {
                    "activeAccount": next((x["name"] for x in items if x["active"]), None),
                    "items": items,
                    "source": "agy-stats",
                }
                if use_cache:
                    with _CACHE_LOCK:
                        _POOL_CACHE["default"] = (time.monotonic(), res_obj)
                return res_obj
        except Exception:
            pass

    res_obj = _project_pool_python_fallback(t_dir, now)
    if use_cache:
        with _CACHE_LOCK:
            _POOL_CACHE["default"] = (time.monotonic(), res_obj)
    return res_obj


def get_live_usage_snapshot() -> dict | None:
    try:
        proc = subprocess.run(
            ["agy", "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=6.0,
            check=False,
            **_win_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        parsed = json.loads(proc.stdout.strip())
        groups = ((parsed.get("command") or {}).get("data") or {}).get("groups") or []
        if not groups:
            return None
        buckets = groups[0].get("buckets") or []
        b5 = next((b for b in buckets if _is_5h_bucket(b)), None)
        b7 = next((b for b in buckets if _is_weekly_bucket(b)), {})
        has_5h = isinstance(b5, dict) and b5.get("remaining_fraction") is not None
        return {
            "has5h": has_5h,
            "pct5h": round(float(b5["remaining_fraction"]) * 100) if has_5h else None,
            "reset5h": b5.get("reset_time") if isinstance(b5, dict) else None,
            "pctWeekly": round(float(b7["remaining_fraction"]) * 100) if b7.get("remaining_fraction") is not None else None,
            "resetWeekly": b7.get("reset_time"),
        }
    except Exception:
        return None


def get_chat_metrics_map(telemetry_dir: Path | None = None) -> dict[str, dict]:
    t_dir = telemetry_dir or TELEMETRY_DATA_DIR
    doc = read_json_safe(t_dir / "chat-metrics.json") or {}
    chats = doc.get("chats") if isinstance(doc.get("chats"), list) else []
    by_cid: dict[str, dict] = {}
    for ch in chats:
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("conversationId") or "").strip().lower()
        if cid:
            by_cid[cid] = ch
    return by_cid


def get_recent_chat_metrics(telemetry_dir: Path | None = None, limit: int = 6) -> list[dict]:
    t_dir = telemetry_dir or TELEMETRY_DATA_DIR
    doc = read_json_safe(t_dir / "chat-metrics.json") or {}
    chats = doc.get("chats") if isinstance(doc.get("chats"), list) else []
    sorted_chats = sorted(
        [c for c in chats if isinstance(c, dict)],
        key=lambda c: int(c.get("savedAtMs") or 0),
        reverse=True,
    )
    out = []
    for ch in sorted_chats[:limit]:
        sp = ch.get("speed") or {}
        ca = ch.get("cache") or {}
        cx = ch.get("context") or {}
        out.append(
            {
                "id": str(ch.get("conversationId") or "")[:8],
                "model": str(ch.get("model") or "auto"),
                "tps": round(sp["latestTps"], 1) if isinstance(sp.get("latestTps"), (int, float)) else None,
                "cacheHitPct": round(ca["hitRate"] * 100) if isinstance(ca.get("hitRate"), (int, float)) else None,
                "ctxPct": round(cx["usedFraction"] * 100) if isinstance(cx.get("usedFraction"), (int, float)) else None,
                "usedTokens": cx.get("usedTokens"),
                "maxTokens": cx.get("maxTokens"),
            }
        )
    return out


def get_active_account_name(telemetry_dir: Path | None = None) -> str | None:
    pool = get_projected_account_pool(telemetry_dir=telemetry_dir)
    name = pool.get("activeAccount")
    return str(name).strip() if name else None


def get_active_quota_floor(telemetry_dir: Path | None = None) -> int | None:
    pool = get_projected_account_pool(telemetry_dir=telemetry_dir)
    active = next((x for x in pool.get("items") or [] if x.get("active")), None)
    if not active:
        return None
    vals = [v for v in (active.get("pct5h"), active.get("pctWeekly")) if isinstance(v, (int, float))]
    return int(min(vals)) if vals else None


def format_quota_inline(acc: dict) -> str:
    parts: list[str] = []
    p5 = acc.get("pct5h")
    pw = acc.get("pctWeekly")
    if isinstance(p5, (int, float)):
        parts.append(f"5h {p5}%")
    if isinstance(pw, (int, float)):
        parts.append(f"wk {pw}%")
    return " · ".join(parts) or "quota ?"


def format_quota_pool_text(pool: dict, live_usage: dict | None = None, now_ms: int | None = None) -> str:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    items = pool.get("items") or []
    lines = [f"Account Pool ({len(items)} saved | src: {pool.get('source', 'local')}):"]
    if live_usage:
        lines.append(f"Live CLI usage: {format_quota_inline(live_usage)}")

    best_alt = pick_best_backup_account(items)
    for acc in items:
        mark = "* " if acc["active"] else "  "
        p5 = acc.get("pct5h")
        pw = acc.get("pctWeekly")
        plan_tag = _format_plan_tag(acc)
        win_parts: list[str] = []
        if acc.get("has5h", True) and (isinstance(p5, (int, float)) or acc.get("reset5hAtMs")):
            r5 = format_duration_short((acc.get("reset5hAtMs") or 0) - now) if acc.get("reset5hAtMs") else "?"
            win_parts.append(f"5h {f'{p5}%' if p5 is not None else '?'} ({r5})")
        rw = format_duration_short((acc.get("resetWeeklyAtMs") or 0) - now) if acc.get("resetWeeklyAtMs") else "?"
        win_parts.append(f"wk {f'{pw}%' if pw is not None else '?'} ({rw})")
        lines.append(f"{mark}{acc['name']} ({plan_tag}): {' | '.join(win_parts)}")

    active = next((x for x in items if x["active"]), None)
    if active and best_alt and (active.get("minPct") or 100) <= 30 and (best_alt.get("minPct") or 0) > (active.get("minPct") or 0):
        b_tag = _format_plan_tag(best_alt)
        lines.append(f"\nBest backup right now: {best_alt['name']} ({b_tag}: {format_quota_inline(best_alt)})")
    return "\n".join(lines)


def format_quota_bar(pct: int | float | None, width: int = 10) -> str:
    if not isinstance(pct, (int, float)):
        return "[" + ("?" * width) + "]"
    clamped = max(0.0, min(100.0, float(pct)))
    filled = round((clamped / 100.0) * width)
    return "[" + ("█" * filled) + ("░" * (width - filled)) + "]"


def format_bar_line(label: str, pct: int | float | None, suffix: str = "", width: int = 10) -> str:
    lbl = str(label or "").ljust(3)[:3]
    pct_s = f"{round(float(pct))}%".rjust(4) if isinstance(pct, (int, float)) else "   ?"
    bar = format_quota_bar(pct, width=width)
    tail = f" {suffix.strip()}" if str(suffix or "").strip() else ""
    return f"{lbl} {pct_s} {bar}{tail}"


def format_quota_lines(acc: dict, now_ms: int | None = None) -> list[str]:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    lines: list[str] = []
    p5 = acc.get("pct5h")
    pw = acc.get("pctWeekly")
    r5_ms = acc.get("reset5hAtMs")
    rw_ms = acc.get("resetWeeklyAtMs")
    has_5h = acc.get("has5h")
    if has_5h is True or (has_5h is None and (isinstance(p5, (int, float)) or bool(r5_ms))):
        lines.append(format_bar_line("5h", p5, format_reset_left(r5_ms, now)))
    if isinstance(pw, (int, float)) or rw_ms or not lines:
        lines.append(format_bar_line("wk", pw, format_reset_left(rw_ms, now)))
    return lines


def format_quota_block_html(acc: dict, now_ms: int | None = None, header: str | None = None) -> str:
    import html as _html

    lvl = quota_level(acc.get("minPct"))
    head = header if header is not None else f"› Quota · <b>{_html.escape(str(acc.get('name') or 'account'))}</b> ({lvl})"
    body = "\n".join(_html.escape(ln) for ln in format_quota_lines(acc, now_ms=now_ms))
    return f"{head}\n<pre>{body}</pre>"


def format_ctx_line(pct: int | float | None, extra: str = "") -> str:
    lvl = context_level(pct) if isinstance(pct, (int, float)) else ""
    tail = " · ".join(p for p in (lvl, str(extra or "").strip()) if p)
    return format_bar_line("ctx", pct, tail)


_EFFORT_ORDER = ("none", "low", "medium", "high", "xhigh", "max")

_EFFORT_DISPLAY = {
    "none": "NONE",
    "low": "LOW",
    "medium": "MED",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "MAX",
}

_EFFORT_ALIASES = {
    "none": "none",
    "off": "none",
    "low": "low",
    "lo": "low",
    "l": "low",
    "medium": "medium",
    "med": "medium",
    "m": "medium",
    "high": "high",
    "hi": "high",
    "h": "high",
    "xhigh": "xhigh",
    "x-high": "xhigh",
    "xh": "xhigh",
    "extra": "xhigh",
    "extra_high": "xhigh",
    "extrahigh": "xhigh",
    "max": "max",
}

_EFFORT_PCT_BY_TIERS = {
    ("low", "medium", "high"): {"low": 30, "medium": 70, "high": 100},
    ("low", "medium", "high", "xhigh"): {"low": 30, "medium": 50, "high": 80, "xhigh": 100},
    ("low", "medium", "high", "xhigh", "max"): {"low": 20, "medium": 40, "high": 60, "xhigh": 80, "max": 100},
}

_STATIC_FAMILY_DEFS = {
    "gemini-4-neon": {
        "displayName": "Gemini 4 Neon",
        "levels": ["low", "medium", "high", "xhigh"],
        "defaultEffort": "high",
        "variants": {
            "low": ("gemini-4-neon-low", "MODEL_PLACEHOLDER_M534", "Gemini 4 Neon (Low)"),
            "medium": ("gemini-4-neon-medium", "MODEL_PLACEHOLDER_M533", "Gemini 4 Neon (Medium)"),
            "high": ("gemini-4-neon-high", "MODEL_PLACEHOLDER_M532", "Gemini 4 Neon (High)"),
            "xhigh": ("gemini-4-neon-xhigh", "MODEL_PLACEHOLDER_M535", "Gemini 4 Neon (XHigh)"),
        },
    },
    "gemini-4-hydrogen": {
        "displayName": "Gemini 4 Hydrogen",
        "levels": ["low", "medium", "high", "xhigh"],
        "defaultEffort": "high",
        "variants": {
            "low": ("gemini-4-hydrogen-low", "MODEL_PLACEHOLDER_M527", "Gemini 4 Hydrogen (Low)"),
            "medium": ("gemini-4-hydrogen-medium", "MODEL_PLACEHOLDER_M526", "Gemini 4 Hydrogen (Medium)"),
            "high": ("gemini-4-hydrogen-high", "MODEL_PLACEHOLDER_M525", "Gemini 4 Hydrogen (High)"),
            "xhigh": ("gemini-4-hydrogen-xhigh", "MODEL_PLACEHOLDER_M528", "Gemini 4 Hydrogen (XHigh)"),
        },
    },
    "gemini-4-carbon": {
        "displayName": "Gemini 4 Carbon",
        "levels": ["low", "medium", "high"],
        "defaultEffort": "medium",
        "variants": {
            "low": ("gemini-4-carbon-low", "MODEL_PLACEHOLDER_M438", "Gemini 4 Carbon (Low)"),
            "medium": ("gemini-4-carbon-medium", "MODEL_PLACEHOLDER_M437", "Gemini 4 Carbon (Medium)"),
            "high": ("gemini-4-carbon-high", "MODEL_PLACEHOLDER_M427", "Gemini 4 Carbon (High)"),
        },
    },
    "claude-opus-5-5": {
        "displayName": "Claude Opus 5.5",
        "levels": ["low", "medium", "high"],
        "defaultEffort": "high",
        "variants": {
            "low": ("claude-opus-5-5-low", "MODEL_PLACEHOLDER_M400", "Claude Opus 5.5 (Low)"),
            "medium": ("claude-opus-5-5-medium", "MODEL_PLACEHOLDER_M401", "Claude Opus 5.5 (Medium)"),
            "high": ("claude-opus-5-5-high", "MODEL_PLACEHOLDER_M402", "Claude Opus 5.5 (High)"),
        },
    },
    "claude-sonnet-5-5": {
        "displayName": "Claude Sonnet 5.5",
        "levels": ["low", "medium", "high"],
        "defaultEffort": "high",
        "variants": {
            "low": ("claude-sonnet-5-5-low", "MODEL_PLACEHOLDER_M403", "Claude Sonnet 5.5 (Low)"),
            "medium": ("claude-sonnet-5-5-medium", "MODEL_PLACEHOLDER_M404", "Claude Sonnet 5.5 (Medium)"),
            "high": ("claude-sonnet-5-5-high", "MODEL_PLACEHOLDER_M405", "Claude Sonnet 5.5 (High)"),
        },
    },
}

_STATIC_FIXED_MODELS = {
    "gemini-pro-orchestrator-neon": {
        "modelId": "gemini-pro-orchestrator-neon",
        "label": "Orchestrator (Neon)",
        "placeholder": "MODEL_PLACEHOLDER_M537",
        "fixedEffort": "xhigh",
        "adjustable": False,
    },
    "gemini-pro-orchestrator": {
        "modelId": "gemini-pro-orchestrator",
        "label": "Orchestrator (Carbon)",
        "placeholder": "MODEL_PLACEHOLDER_M667",
        "fixedEffort": "high",
        "adjustable": False,
    },
}

_FAMILY_ALIASES = {
    "neon": "gemini-4-neon",
    "gemini-4-neon": "gemini-4-neon",
    "gemini4-neon": "gemini-4-neon",
    "hydrogen": "gemini-4-hydrogen",
    "hydro": "gemini-4-hydrogen",
    "gemini-4-hydrogen": "gemini-4-hydrogen",
    "gemini4-hydrogen": "gemini-4-hydrogen",
    "carbon": "gemini-4-carbon",
    "gemini-4-carbon": "gemini-4-carbon",
    "gemini4-carbon": "gemini-4-carbon",
    "opus": "claude-opus-5-5",
    "opus-5.5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
    "claude-opus": "claude-opus-5-5",
    "claude-opus-5-5": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "sonnet-5.5": "claude-sonnet-5-5",
    "sonnet-5-5": "claude-sonnet-5-5",
    "claude-sonnet": "claude-sonnet-5-5",
    "claude-sonnet-5-5": "claude-sonnet-5-5",
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orch": "gemini-pro-orchestrator-neon",
    "orch-neon": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator (neon)": "gemini-pro-orchestrator-neon",
    "orch-carbon": "gemini-pro-orchestrator",
    "orchestrator-carbon": "gemini-pro-orchestrator",
    "orchestrator (carbon)": "gemini-pro-orchestrator",
}

_MODEL_CATALOG_CACHE: dict[str, tuple[float, dict]] = {}


def normalize_effort_token(raw: str | None) -> str | None:
    key = re.sub(r"[\s_]+", "", str(raw or "").strip().lower())
    if not key:
        return None
    if key in _EFFORT_ALIASES:
        return _EFFORT_ALIASES[key]
    raw_low = str(raw or "").strip().lower()
    return _EFFORT_ALIASES.get(raw_low)


def _split_family_and_suffix(model_id: str) -> tuple[str, str | None]:
    mid = str(model_id or "").strip().lower()
    for suf in _EFFORT_ORDER:
        if mid.endswith(f"-{suf}"):
            return mid[: -(len(suf) + 1)], suf
    return mid, None


def _short_model_label(label: str) -> str:
    s = re.sub(r"\s*\([^)]*\)\s*$", "", str(label or "").strip())
    s = re.sub(r"^Gemini\s+4\s+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^Claude\s+", "", s, flags=re.IGNORECASE)
    return s.strip() or str(label or "").strip()


def build_model_catalog(raw_config_data: dict | None = None) -> dict:
    """Build normalized model/effort catalog from Hub GetCascadeModelConfigData (with static fallback)."""
    families: dict[str, dict] = {}
    for fam_id, fdef in _STATIC_FAMILY_DEFS.items():
        variants: dict[str, dict] = {}
        raw_variants = fdef["variants"]
        assert isinstance(raw_variants, dict)
        for eff, (mid, ph, lbl) in raw_variants.items():
            variants[eff] = {
                "modelId": mid,
                "placeholder": ph,
                "label": lbl,
                "family": fam_id,
                "effort": eff,
                "adjustable": True,
            }
        families[fam_id] = {
            "family": fam_id,
            "displayName": str(fdef["displayName"]),
            "levels": list(fdef["levels"]),
            "defaultEffort": str(fdef["defaultEffort"]),
            "adjustable": True,
            "variants": variants,
        }

    fixed: dict[str, dict] = {
        mid: {
            "modelId": info["modelId"],
            "label": info["label"],
            "placeholder": info["placeholder"],
            "family": info["modelId"],
            "effort": info["fixedEffort"],
            "levels": [],
            "adjustable": False,
        }
        for mid, info in _STATIC_FIXED_MODELS.items()
    }

    if isinstance(raw_config_data, dict):
        grouped = raw_config_data.get("groupedModels")
        if isinstance(grouped, dict):
            for fam_id, ginfo in grouped.items():
                if not isinstance(ginfo, dict):
                    continue
                fam_low = str(fam_id).strip().lower()
                levels = [
                    eff
                    for lv in (ginfo.get("supportedThinkingLevels") or [])
                    if isinstance(lv, dict)
                    and (eff := normalize_effort_token(lv.get("thinkingSuffix") or lv.get("thinkingDisplayName")))
                ]
                fam_entry = families.setdefault(
                    fam_low,
                    {
                        "family": fam_low,
                        "displayName": str(ginfo.get("displayName") or fam_low),
                        "levels": [],
                        "defaultEffort": "high" if "high" in levels else (levels[-1] if levels else "medium"),
                        "adjustable": bool(levels),
                        "variants": {},
                    },
                )
                if ginfo.get("displayName"):
                    fam_entry["displayName"] = str(ginfo["displayName"]).strip()
                if levels:
                    fam_entry["levels"] = levels
                    fam_entry["adjustable"] = True

        configs = raw_config_data.get("clientModelConfigs")
        if isinstance(configs, list):
            for cfg_item in configs:
                if not isinstance(cfg_item, dict):
                    continue
                mid = str(cfg_item.get("modelId") or "").strip().lower()
                label = str(cfg_item.get("label") or mid).strip()
                ph = str(((cfg_item.get("modelOrAlias") or {}).get("model")) or "").strip()
                if not mid:
                    continue
                base_fam, suf = _split_family_and_suffix(mid)
                if base_fam in families and suf:
                    fam_entry = families[base_fam]
                    if suf not in fam_entry["levels"]:
                        fam_entry["levels"].append(suf)
                    fam_entry["variants"][suf] = {
                        "modelId": mid,
                        "placeholder": ph,
                        "label": label,
                        "family": base_fam,
                        "effort": suf,
                        "adjustable": True,
                    }
                else:
                    prev_f = fixed.get(mid) or {}
                    fixed_eff = prev_f.get("effort")
                    if not fixed_eff:
                        m_lbl = re.search(r"\(([^)]+)\)\s*$", label)
                        fixed_eff = normalize_effort_token(m_lbl.group(1)) if m_lbl else None
                    fixed[mid] = {
                        "modelId": mid,
                        "label": label,
                        "placeholder": ph,
                        "family": mid,
                        "effort": fixed_eff,
                        "levels": [],
                        "adjustable": False,
                    }

    by_model_id: dict[str, dict] = {}
    by_placeholder: dict[str, dict] = {}
    by_label_low: dict[str, dict] = {}
    for fam_id, fam_entry in families.items():
        fam_entry["levels"] = sorted(
            fam_entry["levels"],
            key=lambda e: _EFFORT_ORDER.index(e) if e in _EFFORT_ORDER else 99,
        )
        for eff, var in fam_entry["variants"].items():
            entry = {**var, "levels": list(fam_entry["levels"]), "displayName": fam_entry["displayName"]}
            by_model_id[var["modelId"].lower()] = entry
            if var.get("placeholder"):
                by_placeholder[var["placeholder"]] = entry
            by_label_low[var["label"].lower()] = entry
    for mid, f_entry in fixed.items():
        entry = {**f_entry, "displayName": f_entry["label"]}
        by_model_id[mid.lower()] = entry
        if f_entry.get("placeholder"):
            by_placeholder[f_entry["placeholder"]] = entry
        by_label_low[f_entry["label"].lower()] = entry

    default_ph = str(
        (((raw_config_data or {}).get("defaultOverrideModelConfig") or {}).get("modelOrAlias") or {}).get("model") or ""
    ).strip()
    default_entry = by_placeholder.get(default_ph) or by_model_id.get("gemini-4-neon-high")
    return {
        "families": families,
        "fixed": fixed,
        "byModelId": by_model_id,
        "byPlaceholder": by_placeholder,
        "byLabelLow": by_label_low,
        "defaultModel": dict(default_entry) if default_entry else None,
        "live": bool(raw_config_data),
    }


def fetch_live_model_catalog(
    app_data_dir: Path | None = None,
    live_hubs_fn=None,
    hub_rpc_fn=None,
    ttl_sec: float = 60.0,
) -> dict:
    """Fetch GetCascadeModelConfigData from a live hub with short cache and static fallback."""
    use_cache = app_data_dir is not None and live_hubs_fn is None and hub_rpc_fn is None
    cache_key = str(app_data_dir or "default")
    if use_cache:
        with _CACHE_LOCK:
            cached = _MODEL_CATALOG_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < ttl_sec:
                return cached[1]

    raw_data = None
    if callable(hub_rpc_fn):
        try:
            res, _ = hub_rpc_fn("exa.language_server_pb.LanguageServerService", "GetCascadeModelConfigData", {})
            if isinstance(res, dict) and res.get("clientModelConfigs"):
                raw_data = res
        except Exception:
            raw_data = None
    elif app_data_dir is not None:
        for hub in resolve_hubs(app_data_dir, live_hubs_fn=live_hubs_fn):
            url = f"http://127.0.0.1:{hub['port']}/exa.language_server_pb.LanguageServerService/GetCascadeModelConfigData"
            req = urllib.request.Request(
                url,
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": str(hub["csrf"]),
                },
                method="POST",
            )
            try:
                with _NO_PROXY_OPENER.open(req, timeout=2.0) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("clientModelConfigs"):
                    raw_data = parsed
                    break
            except Exception:
                continue

    catalog = build_model_catalog(raw_data)
    if use_cache and raw_data is not None:
        with _CACHE_LOCK:
            _MODEL_CATALOG_CACHE[cache_key] = (time.monotonic(), catalog)
    return catalog


def parse_model_effort(
    model_str: str | None,
    effort_override: str | None = None,
    catalog: dict | None = None,
) -> dict:
    """Resolve model label/ID/placeholder + optional effort into normalized family, effort, and tiers."""
    cat = catalog or build_model_catalog(None)
    raw = str(model_str or "").strip()
    eff_ov = normalize_effort_token(effort_override)
    entry = None
    if raw:
        entry = (
            cat["byPlaceholder"].get(raw)
            or cat["byModelId"].get(raw.lower())
            or cat["byLabelLow"].get(raw.lower())
        )
        if not entry:
            base_fam, suf = _split_family_and_suffix(raw)
            fam_key = _FAMILY_ALIASES.get(base_fam, base_fam)
            fam = cat["families"].get(fam_key)
            if fam:
                chosen_eff = eff_ov or suf or fam.get("defaultEffort")
                if chosen_eff in fam["variants"]:
                    var = fam["variants"][chosen_eff]
                    entry = {**var, "levels": list(fam["levels"]), "displayName": fam["displayName"]}
                else:
                    entry = {
                        "modelId": fam_key,
                        "placeholder": "",
                        "label": fam["displayName"],
                        "family": fam_key,
                        "effort": chosen_eff,
                        "levels": list(fam["levels"]),
                        "adjustable": fam.get("adjustable", True),
                        "displayName": fam["displayName"],
                    }

    if entry:
        levels = list(entry.get("levels") or [])
        eff = eff_ov if (eff_ov and entry.get("adjustable", True) and (not levels or eff_ov in levels)) else entry.get("effort")
        if eff and eff != entry.get("effort") and entry.get("family") in cat["families"]:
            var = cat["families"][entry["family"]]["variants"].get(eff)
            if var:
                entry = {**var, "levels": levels, "displayName": entry.get("displayName", var["label"])}
        lbl = str(entry.get("label") or raw or entry.get("modelId") or "")
        return {
            "modelId": entry.get("modelId") or raw,
            "placeholder": entry.get("placeholder") or "",
            "label": lbl,
            "shortModel": _short_model_label(lbl),
            "family": entry.get("family") or "",
            "effort": eff,
            "supportedEfforts": levels,
            "adjustable": bool(entry.get("adjustable", True)),
        }

    # Unrecognized or legacy model strings (e.g., "Gemini 3.8 Flash (High)", "Claude Sonnet 4.6 (Thinking)")
    m_paren = re.search(r"\(([^)]+)\)\s*$", raw)
    parsed_eff = eff_ov or (normalize_effort_token(m_paren.group(1)) if m_paren else None)
    if not parsed_eff:
        _, suf = _split_family_and_suffix(raw)
        parsed_eff = suf
    if not parsed_eff and m_paren and "thinking" in m_paren.group(1).lower():
        parsed_eff = "high"
    return {
        "modelId": raw,
        "placeholder": "",
        "label": raw,
        "shortModel": _short_model_label(raw),
        "family": "",
        "effort": parsed_eff,
        "supportedEfforts": [],
        "adjustable": True,
    }


def resolve_model_selection(
    raw_model: str | None,
    raw_effort: str | None = None,
    catalog: dict | None = None,
    current_effort: str | None = None,
) -> tuple[dict | None, str | None]:
    """Resolve user model/effort inputs against catalog; returns (variant_dict, error_text)."""
    cat = catalog or build_model_catalog(None)
    m_raw = str(raw_model or "").strip()
    m_low = m_raw.lower()
    eff_req = normalize_effort_token(raw_effort)
    if raw_effort and not eff_req:
        return None, f"Unknown effort '{raw_effort}'. Valid: none, low, medium, high, xhigh, max."

    # Backward-compatible effort-only aliases on Hydrogen when passed as model arg
    if m_low in ("low", "medium", "med", "high", "pro", "xhigh") and not eff_req:
        eff_mapped = "high" if m_low == "pro" else ("medium" if m_low == "med" else m_low)
        var = cat["families"].get("gemini-4-hydrogen", {}).get("variants", {}).get(eff_mapped)
        if var:
            fam = cat["families"]["gemini-4-hydrogen"]
            return {**var, "levels": list(fam["levels"]), "displayName": fam["displayName"]}, None

    if m_low == "flash":
        if eff_req:
            return None, "Model 'flash' uses fixed server routing; pick a model family like hydrogen or neon to set effort."
        return {
            "modelId": "flash",
            "placeholder": "",
            "label": "Flash",
            "family": "flash",
            "effort": None,
            "levels": [],
            "adjustable": False,
            "displayName": "Flash",
        }, None

    # Exact variant match by placeholder, modelId, or label
    exact = (
        cat["byPlaceholder"].get(m_raw)
        or cat["byModelId"].get(m_low)
        or cat["byLabelLow"].get(m_low)
    )
    if exact:
        if not exact.get("adjustable", True):
            if eff_req:
                return None, f"{exact['label']} has fixed effort ({(exact.get('effort') or 'fixed').upper()}) and does not support changing effort."
            return dict(exact), None
        fam = cat["families"].get(exact.get("family") or "")
        if not fam:
            return dict(exact), None
        target_eff = eff_req or exact.get("effort")
        if target_eff not in fam["levels"]:
            avail = ", ".join(fam["levels"])
            return None, f"{fam['displayName']} has no '{target_eff}' effort (available: {avail})."
        var = fam["variants"][target_eff]
        return {**var, "levels": list(fam["levels"]), "displayName": fam["displayName"]}, None

    # Family/alias lookup (e.g. "neon", "carbon", "opus", "sonnet", "orch-neon", "claude opus 5.5")
    norm_key = re.sub(r"[\s_]+", "-", m_low)
    fam_id = _FAMILY_ALIASES.get(m_low) or _FAMILY_ALIASES.get(norm_key)
    if not fam_id:
        for fid, fobj in cat["families"].items():
            if m_low and (m_low == fobj["displayName"].lower() or m_low in fid or m_low in fobj["displayName"].lower()):
                fam_id = fid
                break
    if not fam_id:
        for fid, fobj in cat["fixed"].items():
            if m_low and (m_low == fobj["label"].lower() or m_low in fid or m_low in fobj["label"].lower()):
                fam_id = fid
                break

    if fam_id and fam_id in cat["fixed"]:
        fx = cat["fixed"][fam_id]
        if eff_req:
            return None, f"{fx['label']} has fixed effort ({(fx.get('effort') or 'fixed').upper()}) and does not support changing effort."
        return {**fx, "displayName": fx["label"]}, None

    if fam_id and fam_id in cat["families"]:
        fam = cat["families"][fam_id]
        levels = fam["levels"]
        if eff_req:
            if eff_req not in levels:
                return None, f"{fam['displayName']} has no '{eff_req}' effort (available: {', '.join(levels)})."
            chosen_eff = eff_req
        else:
            cur_norm = normalize_effort_token(current_effort)
            if cur_norm and cur_norm in levels:
                chosen_eff = cur_norm
            elif cur_norm and levels:
                # Clamp down to highest supported tier when moving from e.g. xhigh -> carbon
                cur_rank = _EFFORT_ORDER.index(cur_norm) if cur_norm in _EFFORT_ORDER else 99
                below = [lv for lv in levels if (_EFFORT_ORDER.index(lv) if lv in _EFFORT_ORDER else 0) <= cur_rank]
                chosen_eff = below[-1] if below else fam["defaultEffort"]
            else:
                chosen_eff = fam["defaultEffort"] if fam["defaultEffort"] in levels else levels[-1]
        var = fam["variants"].get(chosen_eff) or next(iter(fam["variants"].values()))
        return {**var, "levels": list(levels), "displayName": fam["displayName"]}, None

    return None, f"Unknown model '{m_raw}'."


def effort_bar_pct(effort: str | None, supported_efforts: list[str] | tuple[str, ...] | None = None) -> int | None:
    eff = normalize_effort_token(effort)
    if not eff:
        return None
    if eff == "none":
        return 0
    pos_tiers = tuple(
        lv
        for lv in (supported_efforts or ())
        if (lv_n := normalize_effort_token(lv)) and lv_n != "none"
    )
    if pos_tiers in _EFFORT_PCT_BY_TIERS and eff in _EFFORT_PCT_BY_TIERS[pos_tiers]:
        return _EFFORT_PCT_BY_TIERS[pos_tiers][eff]
    if pos_tiers and eff in pos_tiers:
        idx = pos_tiers.index(eff)
        return max(10, min(100, round(((idx + 1) / len(pos_tiers)) * 10) * 10))
    if not pos_tiers:
        # Fixed-effort models (e.g. Orchestrator) or unrecognized models with parsed suffix
        return {"low": 30, "medium": 60, "high": 100, "xhigh": 100, "max": 100}.get(eff)
    return {"low": 30, "medium": 50, "high": 80, "xhigh": 100, "max": 100}.get(eff)


def format_eff_line(
    model_or_effort: str | None,
    effort_override: str | None = None,
    extra: str = "",
    catalog: dict | None = None,
    include_model: bool = False,
) -> str | None:
    info = parse_model_effort(model_or_effort, effort_override=effort_override, catalog=catalog)
    eff = info.get("effort")
    if not eff:
        return None
    pct = effort_bar_pct(eff, info.get("supportedEfforts"))
    lvl = _EFFORT_DISPLAY.get(eff, eff.upper())
    parts = [lvl]
    if not info.get("adjustable", True):
        parts.append("fixed")
    if include_model and info.get("shortModel"):
        parts.append(info["shortModel"])
    if str(extra or "").strip():
        parts.append(str(extra).strip())
    return format_bar_line("eff", pct, " · ".join(parts))


def resolve_effective_session_model(
    conv_id: str | None,
    metrics_entry: dict | None = None,
    session_overrides: dict | None = None,
) -> str | None:
    """Pick newest model label for a session between Telegram override and chat-metrics.json."""
    cid_low = str(conv_id or "").strip().lower()
    ov = (session_overrides or {}).get(cid_low) if cid_low and isinstance(session_overrides, dict) else None
    m_model = str((metrics_entry or {}).get("model") or "").strip() if isinstance(metrics_entry, dict) else ""
    m_saved = int((metrics_entry or {}).get("savedAtMs") or 0) if isinstance(metrics_entry, dict) else 0
    if isinstance(ov, dict) and (ov.get("label") or ov.get("modelId")):
        ov_at = int(ov.get("setAtMs") or 0)
        if not m_model or ov_at >= m_saved:
            return str(ov.get("label") or ov.get("modelId"))
    return m_model or None


def format_session_bars_html(
    ctx_pct: int | float | None = None,
    model_str: str | None = None,
    catalog: dict | None = None,
    include_model: bool = True,
    prefix: str = "\n",
) -> str:
    import html as _html

    lines: list[str] = []
    if isinstance(ctx_pct, (int, float)):
        lines.append(format_ctx_line(ctx_pct))
    if model_str:
        eff_ln = format_eff_line(model_str, catalog=catalog, include_model=include_model)
        if eff_ln:
            lines.append(eff_ln)
    if not lines:
        return ""
    body = "\n".join(_html.escape(ln) for ln in lines)
    return f"{prefix}<pre>{body}</pre>"


def format_quota_pool_html(pool: dict, live_usage: dict | None = None, now_ms: int | None = None) -> str:
    import html as _html

    now = int(now_ms if now_ms is not None else time.time() * 1000)
    items = pool.get("items") or []
    active = next((x for x in items if x.get("active")), None)
    lines: list[str] = []
    if active:
        lines.append(f"▸ Active: <b>{_html.escape(active['name'])}</b> ({quota_level(active.get('minPct'))})")
    else:
        lines.append(f"▸ Account pool ({len(items)} saved):")
    if live_usage:
        l_vals = [v for v in (live_usage.get("pct5h"), live_usage.get("pctWeekly")) if isinstance(v, (int, float))]
        l_lvl = quota_level(min(l_vals)) if l_vals else "MED"
        lines.append(format_quota_block_html(live_usage, now_ms=now, header=f"› Live ({l_lvl})"))

    best_alt = pick_best_backup_account(items)
    lines.append("")
    for acc in items:
        lvl = quota_level(acc.get("minPct"))
        plan_tag = _format_plan_tag(acc)
        mark = "▸" if acc["active"] else "·"
        role = ", active" if acc["active"] else ""
        header = f"{mark} <b>{_html.escape(acc['name'])}</b> ({_html.escape(plan_tag)}{role}) ({lvl})"
        lines.append(format_quota_block_html(acc, now_ms=now, header=header))

    if active and best_alt and (active.get("minPct") or 100) <= 50 and (best_alt.get("minPct") or 0) > (active.get("minPct") or 0):
        b_lvl = quota_level(best_alt.get("minPct"))
        b_tag = _format_plan_tag(best_alt)
        lines.append(
            "\n"
            + format_quota_block_html(
                best_alt,
                now_ms=now,
                header=f"» Best swap · <b>{_html.escape(best_alt['name'])}</b> ({_html.escape(b_tag)}) ({b_lvl})",
            )
        )
    return "\n".join(lines)
