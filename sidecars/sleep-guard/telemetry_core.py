#!/usr/bin/env python3
"""Shared telemetry constants, filesystem/SQLite readers, hub discovery, and git diff helpers."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

from voice_variants import format_count, pick_variant


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


_CACHE_LOCK = threading.Lock()


_POOL_CACHE: dict[str, tuple[float, dict]] = {}


_CONVS_CACHE: dict[tuple, tuple[float, list[dict]]] = {}


AGY_STATS_DIR = Path.home() / "Downloads" / "agy-stats"


TELEMETRY_DATA_DIR = Path.home() / ".gemini" / "antigravity" / "sidecar_data" / "telemetry-bar"


_DEV_SERVER_RE = re.compile(
    r"(?:^|\s|&&|\|\||;|[\"\\/])"
    r"(?:"
    r"(?:npm|pnpm|yarn|bun)(?:\.cmd|\.exe)?[\"']?\s+(?:run\s+)?(?:dev|start|preview|serve|server|watch|storybook|app|web|desktop|client|ui|electron|tauri|studio|docs|api)\b"
    r"|(?:npx|pnpx|bunx)(?:\.cmd|\.exe)?[\"']?\s+(?:vite|next\s+dev|nuxt\s+dev|astro\s+dev|remix\s+dev|nodemon|tsx\s+watch|live-server|http-server|electron|tauri\s+dev|storybook|concurrently|wait-on|wrangler\s+dev)\b"
    r"|(?:vite|next\s+dev|nuxt\s+dev|astro\s+dev|remix\s+dev|svelte-kit\s+dev|webpack-dev-server|nodemon|tsx\s+watch|ts-node-dev|electron|tauri\s+dev|concurrently|expo\s+start|flutter\s+run|wrangler\s+dev|cf\s+dev)\b"
    r"|(?:cargo\s+(?:watch|tauri\s+dev)|air\b|bacon\b)"
    r"|(?:uvicorn|gunicorn|flask\s+run|manage\.py\s+runserver|streamlit\s+run|gradio|http\.server|live-server|browser-sync)\b"
    r"|(?:astro|vite|next|nuxt)[^\r\n]*\bdev\b"
    r"|(?:ngrok|cloudflared|localtunnel)\b"
    r")",
    re.IGNORECASE,
)


_WATCH_FLAG_RE = re.compile(r"\s--(?:watch|reload)\b", re.IGNORECASE)
_RTK_WRAPPER_RE = re.compile(r'^\s*(?:"[^"]*[/\\]rtk(?:\.exe)?"|\S*[/\\]rtk(?:\.exe)?|rtk(?:\.exe)?)\s+', re.IGNORECASE)
_CMD_WRAPPER_RE = re.compile(r'^\s*(?:"[^"]*[/\\]cmd(?:\.exe)?"|cmd(?:\.exe)?)\s+(?:/[a-z]+\s+)+', re.IGNORECASE)
_BIN_SUFFIX_RE = re.compile(r'\b(npm|pnpm|yarn|bun|npx|pnpx|bunx|node|python|python3|uv|cargo)\.(?:cmd|exe)\b', re.IGNORECASE)


def _normalize_cmd_for_daemon_match(cmd: str) -> str:
    """Strip rtk/cmd wrappers and .cmd/.exe suffixes so Windows cmdlines match hook daemonCommands."""
    s = " ".join(str(cmd or "").split()).strip()
    for _ in range(3):
        prev = s
        s = _CMD_WRAPPER_RE.sub("", s).strip().strip('"').strip()
        s = _RTK_WRAPPER_RE.sub("", s).strip()
        if s == prev:
            break
    s = _BIN_SUFFIX_RE.sub(r"\1", s)
    return " ".join(s.split()).lower()


def _is_dev_or_watch_command(cmd: str) -> bool:
    s = str(cmd or "").strip()
    if not s:
        return False
    norm = _normalize_cmd_for_daemon_match(s)
    return bool(_DEV_SERVER_RE.search(s) or _WATCH_FLAG_RE.search(s) or (norm and _DEV_SERVER_RE.search(norm)))


def is_daemon_or_dev_command(cmd: str, daemon_cmds: list[str] | None = None) -> bool:
    """Return True if cmd matches a dev/app/watch server or a recorded IsDaemon command."""
    s = str(cmd or "").strip()
    if not s:
        return False
    if _is_dev_or_watch_command(s):
        return True
    if not daemon_cmds:
        return False
    norm = _normalize_cmd_for_daemon_match(s)
    raw_low = " ".join(s.split()).lower()
    for dc in daemon_cmds:
        d_raw = " ".join(str(dc or "").split()).lower()
        if not d_raw:
            continue
        if d_raw in raw_low or raw_low in d_raw:
            return True
        d_norm = _normalize_cmd_for_daemon_match(d_raw)
        if d_norm and norm and (d_norm in norm or norm in d_norm):
            return True
    return False


def _win_subprocess_kwargs() -> dict:
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": si,
    }


def read_json_safe(path: Path) -> dict | None:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def quota_level(pct: float | int | None) -> str:
    """Match agy-stats thresholds: <=20 LOW, <=50 MED, >50 HIGH."""
    if not isinstance(pct, (int, float)):
        return "MED"
    if pct <= 20:
        return "LOW"
    if pct <= 50:
        return "MED"
    return "HIGH"


def context_level(pct: float | int | None) -> str:
    """Match agy-stats context usage thresholds: >=90 HIGH, >=80 MED, <80 LOW."""
    if not isinstance(pct, (int, float)):
        return "LOW"
    if pct >= 90:
        return "HIGH"
    if pct >= 80:
        return "MED"
    return "LOW"


def battery_level(pct: float | int | None) -> str:
    """Battery charge level: <=20 LOW, <=50 MED, >50 HIGH."""
    if not isinstance(pct, (int, float)):
        return "MED"
    if pct <= 20:
        return "LOW"
    if pct <= 50:
        return "MED"
    return "HIGH"


def format_duration_short(ms_delta: float | None) -> str:
    if ms_delta is None or ms_delta <= 0:
        return "ready"
    total_sec = int(ms_delta // 1000)
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h" if hours > 0 else f"{days}d"
    if hours > 0:
        return f"{hours}h {mins}m" if mins > 0 else f"{hours}h"
    return f"{max(1, mins)}m"


def format_reset_left(reset_at_ms: int | float | None, now_ms: int | None = None) -> str:
    if not reset_at_ms:
        return "?"
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    dur = format_duration_short(int(reset_at_ms) - now)
    return "ready" if dur == "ready" else f"{dur} left"


def get_projects_dir(config_dir: Path | None = None) -> Path:
    if config_dir is not None:
        return config_dir / "projects"
    return Path.home() / ".gemini" / "config" / "projects"


def _uri_to_local_path(uri: str) -> str:
    s = str(uri or "").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        raw = unquote(parsed.path or "")
        if sys.platform == "win32" and len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
            raw = raw[1:]
        return raw.replace("/", "\\") if sys.platform == "win32" else raw
    return s


def list_projects(config_dir: Path | None = None) -> list[dict]:
    """List saved Antigravity user projects from ~/.gemini/config/projects/*.json."""
    proj_dir = get_projects_dir(config_dir)
    if not proj_dir.exists():
        return []
    out: list[dict] = []
    for p in sorted(proj_dir.glob("*.json")):
        doc = read_json_safe(p)
        if not doc or doc.get("sidecar"):
            continue
        pid = str(doc.get("id") or p.stem).strip()
        if not pid or pid in ("outside-of-project", "default-cli-project"):
            continue
        name = str(doc.get("name") or pid).strip()
        resources = ((doc.get("projectResources") or {}).get("resources") or [])
        folder_uri = ""
        for res in resources:
            if not isinstance(res, dict):
                continue
            gf = res.get("gitFolder") or {}
            folder_uri = str(gf.get("folderUri") or res.get("folderUri") or "").strip()
            if folder_uri:
                break
        folder_path = _uri_to_local_path(folder_uri)
        out.append({"id": pid, "name": name, "folderPath": folder_path})
    out.sort(key=lambda x: x["name"].lower())
    return out


def _load_db_conversation_meta(app_data_dir: Path, limit: int = 50) -> dict[str, dict]:
    db_path = app_data_dir / "conversation_summaries.db"
    if not db_path.exists():
        return {}
    out: dict[str, dict] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        try:
            rows = conn.execute(
                "SELECT conversation_id, title, project_id, workspace_uris, status, last_modified_time "
                "FROM conversation_summaries WHERE nesting_depth = 0 "
                "ORDER BY last_modified_time DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            for cid, title, proj_id, ws_uris, status, mod_time in rows:
                c_low = str(cid or "").strip().lower()
                if not c_low:
                    continue
                out[c_low] = {
                    "id": str(cid),
                    "title": str(title or "").strip(),
                    "projectId": str(proj_id or "").strip(),
                    "workspaceUris": str(ws_uris or ""),
                    "status": str(status or ""),
                    "lastModifiedTime": str(mod_time or ""),
                }
        finally:
            conn.close()
    except Exception:
        return {}
    return out


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = wt.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_internal_cli_session(pid: str, title: str, workspace_uris: str = "") -> bool:
    """Exclude Jules's own worker turns and temporary CLI probes from user conversation lists."""
    ws_low = str(workspace_uris or "").lower()
    if "jules_cwd" in ws_low or "jules-ops" in ws_low:
        return True
    if str(pid or "") == "default-cli-project" and not str(title or "").strip():
        return True
    return False


def resolve_hubs(app_data_dir: Path, live_hubs_fn=None) -> list[dict]:
    if callable(live_hubs_fn):
        return live_hubs_fn(app_data_dir)
    daemon_dir = app_data_dir / "daemon"
    if not daemon_dir.exists():
        return []
    files = sorted(glob.glob(str(daemon_dir / "hub_*.json")), key=os.path.getmtime, reverse=True)[:4]
    hubs = []
    for raw_path in files:
        h = read_json_safe(Path(raw_path))
        if not h or not h.get("httpPort") or not h.get("csrfToken"):
            continue
        pid_val = h.get("pid")
        if isinstance(pid_val, int) and pid_val > 0 and not _is_pid_alive(pid_val):
            continue
        hubs.append({"pid": pid_val, "port": h["httpPort"], "csrf": h["csrfToken"]})
    return hubs


def _parse_iso_ms(iso_str: str) -> int:
    s = str(iso_str or "").strip()
    if not s:
        return 0
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return 0


def _strip_html_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", str(text or "")).strip()


def _run_git_ro(folder_path: str, args: list[str], timeout: float = 2.0) -> str:
    """Run a read-only git command inside folder_path safely without shell invocation."""
    p = str(folder_path or "").strip()
    if not p or not Path(p).is_dir():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", p, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **_win_subprocess_kwargs(),
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def get_project_git_summary(folder_path: str, max_stat_lines: int = 8) -> dict | None:
    """Return compact branch, dirty count, and diff --stat summary for a project directory."""
    status_out = _run_git_ro(folder_path, ["status", "-sb"])
    if not status_out:
        return None
    lines = status_out.splitlines()
    branch_line = lines[0].removeprefix("## ").strip() if lines else ""
    dirty_lines = [ln for ln in lines[1:] if ln.strip()]
    stat_out = _run_git_ro(folder_path, ["diff", "--stat"]) if dirty_lines else ""
    stat_lines = [ln.strip() for ln in stat_out.splitlines() if ln.strip()][:max_stat_lines] if stat_out else []
    return {
        "branch": branch_line[:80],
        "dirtyCount": len(dirty_lines),
        "dirtyFiles": [ln[:80] for ln in dirty_lines[:6]],
        "diffStat": stat_lines,
    }


def _match_project(projects: list[dict], project_query: str) -> dict | None:
    q = str(project_query or "").strip().lower()
    if not q:
        return None
    return next(
        (
            p
            for p in projects
            if p["name"].lower() == q
            or Path(p.get("folderPath") or "").name.lower() == q
            or p["id"].lower().startswith(q)
            or q in p["name"].lower()
        ),
        None,
    )


def get_project_git_summary(folder_path: str, max_stat_lines: int = 8) -> dict | None:
    """Return compact branch, dirty count, and diff --stat summary for a project directory."""
    p = str(folder_path or "").strip()
    if not p or not Path(p).is_dir():
        return None
    branch = _run_git_ro(p, ["branch", "--show-current"])
    status_out = _run_git_ro(p, ["status", "-s"])
    if not branch and not status_out:
        return None
    dirty = len([ln for ln in status_out.splitlines() if ln.strip()]) if status_out else 0
    stat = _run_git_ro(p, ["diff", "--stat"])
    stat_lines = [ln.strip() for ln in stat.splitlines() if ln.strip()][-max_stat_lines:] if stat else []
    return {
        "branch": branch or "HEAD",
        "dirtyFiles": dirty,
        "stat": " | ".join(stat_lines)[:320],
    }


def _match_project(projects: list[dict], project_query: str) -> dict | None:
    q = str(project_query or "").strip().lower()
    if not q:
        return None
    return next(
        (
            p
            for p in projects
            if p["name"].lower() == q
            or Path(p.get("folderPath") or "").name.lower() == q
            or p["id"].lower().startswith(q)
            or q in p["name"].lower()
        ),
        None,
    )


_GIT_QUERY_RE = re.compile(
    r"\b(?:git|diff|branch|branches|status|files?|dirty|commit|commits|changed|changes|merge|rebase|stash|push|pull|repo|working\s*tree)\b",
    re.IGNORECASE,
)
