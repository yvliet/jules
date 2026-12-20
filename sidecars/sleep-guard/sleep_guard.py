#!/usr/bin/env python3
"""Windows sleep-guard sidecar for Antigravity.

Holds ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED (required on Modern
Standby S0ix laptops so 3-minute display blanking does not suspend active agents)
on AC and DC (with a <=15% DC battery safety cutoff) while:
1. Any Antigravity conversation (root or recent subagent) is RUN_STATE_RUNNING / CANCELLING,
2. An active hook turn heartbeat is in progress,
3. A non-daemon child command under language_server.exe is running (filtering out dev servers), or
4. A non-daemon one-shot schedule timer is actively pending.

Allows Windows sleep whenever Antigravity is idle or only running dev servers/watchers.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import glob
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import jules_config
import telegram_bridge
import telemetry_reader

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_COMMAND_LINE_INFO = 60
STILL_ACTIVE = 259

POLL_INTERVAL_SEC = 5
ACTIVE_HOOK_STALE_SEC = 180
DAEMON_RECORD_TTL_MS = 12 * 3600 * 1000
MAX_TIMER_HOLD_MS = 4 * 3600 * 1000
BATTERY_SAFETY_MIN_PERCENT = 15

DEV_SERVER_RE = telemetry_reader._DEV_SERVER_RE
WATCH_FLAG_RE = telemetry_reader._WATCH_FLAG_RE

ANTIGRAVITY_INFRA_RE = re.compile(
    r"(?:"
    r"\\AppData\\Roaming\\Antigravity\\"
    r"|\\AppData\\Local\\Programs\\antigravity\\"
    r"|\\\.gemini\\antigravity\\"
    r"|\\\.gemini\\config\\"
    r"|mcp[-_]server"
    r"|@cloudflare[/\\]mcp-server"
    r"|mcp-turso"
    r"|chrome-devtools-mcp"
    r"|fastsh(?:\.exe)?[\"']?\s+mcp\b"
    r"|sleep_guard\.py"
    r"|telegram_bridge\.py"
    r"|jules_worker\.py"
    r"|jules_cwd"
    r"|hook_runner\.(?:exe|mjs)"
    r"|telemetry-daemon"
    r")",
    re.IGNORECASE,
)

POWERSHELL_WRAPPER_RE = re.compile(
    r"^\s*(?:[A-Za-z]:\\[^\s]*\\)?(?:powershell|pwsh)(?:\.exe)?\s+.*?-Command\s+\"?"
    r"(?:try\s*\{\s*\$OutputEncoding\s*=.*?catch\s*\{\s*\}\s*;\s*)?(.*?)\"?\s*$",
    re.IGNORECASE | re.DOTALL,
)

IGNORED_EXE_NAMES = {
    "conhost.exe",
    "antigravity.exe",
    "agy.exe",
    "language_server.exe",
    "crashpad_handler.exe",
}


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wt.USHORT),
        ("MaximumLength", wt.USHORT),
        ("Buffer", wt.LPWSTR),
    ]


def get_app_data_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity"


def get_plugin_data_dir() -> Path:
    env_dir = os.environ.get("PLUGIN_DATA")
    if env_dir:
        return Path(env_dir)
    return get_app_data_dir() / "plugin_data" / "developer-standards"


def atomic_write_json(target: Path, payload: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass


def read_json_safe(path: Path) -> dict | None:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def get_user_idle_seconds() -> float | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        elapsed_ms = (k32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
        return round(elapsed_ms / 1000.0, 2)
    except Exception:
        return None


def is_pid_alive(pid: int) -> bool:
    if sys.platform != "win32" or pid <= 0:
        return False
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wt.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def get_process_tree() -> tuple[dict[int, list[tuple[int, str]]], dict[int, str]]:
    """Return (parent_pid -> [(child_pid, exe_name)], pid -> exe_name)."""
    children: dict[int, list[tuple[int, str]]] = {}
    names: dict[int, str] = {}
    if sys.platform != "win32":
        return children, names
    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == wt.HANDLE(-1).value:
        return children, names
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            pid = int(pe.th32ProcessID)
            ppid = int(pe.th32ParentProcessID)
            exe = str(pe.szExeFile)
            names[pid] = exe
            children.setdefault(ppid, []).append((pid, exe))
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return children, names


def get_process_command_line(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    k32 = ctypes.windll.kernel32
    ntdll = ctypes.WinDLL("ntdll")
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        size = wt.ULONG(0)
        ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFO, None, 0, ctypes.byref(size))
        if not size.value:
            return ""
        buf = ctypes.create_string_buffer(size.value)
        status = ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFO, buf, size.value, ctypes.byref(size))
        if status != 0:
            return ""
        us = UNICODE_STRING.from_buffer(buf)
        return str(us.Buffer or "")
    except Exception:
        return ""
    finally:
        k32.CloseHandle(handle)


def unwrap_shell_command(cmdline: str) -> str:
    """Strip Antigravity's PowerShell UTF-8 preamble so we inspect the real command."""
    text = str(cmdline or "").strip()
    m = POWERSHELL_WRAPPER_RE.match(text)
    if m:
        return m.group(1).strip()
    return text


def is_ignored_or_daemon_command(exe_name: str, cmdline: str, daemon_cmds: list[str] | None = None) -> bool:
    """Return True if process is Antigravity infra or an idle/dev server that should allow sleep."""
    if exe_name.lower() in IGNORED_EXE_NAMES:
        return True
    if not cmdline:
        return True
    if ANTIGRAVITY_INFRA_RE.search(cmdline):
        return True
    inner = unwrap_shell_command(cmdline)
    if not inner:
        return True
    return telemetry_reader.is_daemon_or_dev_command(inner, daemon_cmds)


def discover_live_hubs(app_data_dir: Path, names: dict[int, str] | None = None) -> list[dict]:
    hubs = []
    daemon_dir = app_data_dir / "daemon"
    if not daemon_dir.exists():
        return hubs
    if names is None:
        _, names = get_process_tree()
    for raw_path in sorted(glob.glob(str(daemon_dir / "hub_*.json")), key=os.path.getmtime, reverse=True)[:12]:
        data = read_json_safe(Path(raw_path))
        if not data:
            continue
        pid = int(data.get("pid") or 0)
        port = int(data.get("httpPort") or 0)
        token = str(data.get("csrfToken") or "")
        exe = str(names.get(pid) or "").lower()
        if pid > 0 and port > 0 and token and exe == "language_server.exe" and is_pid_alive(pid):
            hubs.append({"pid": pid, "port": port, "csrf": token})
    return hubs


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_ls_json(port: int, csrf: str, method: str, body: dict, timeout: float = 2.5) -> dict | None:
    url = f"http://127.0.0.1:{port}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def find_running_conversations(hubs: list[dict], recent_parent_ids: list[str] | None = None) -> list[str]:
    running: list[str] = []
    checked_parents: set[str] = set()
    for hub in hubs:
        data = post_ls_json(hub["port"], hub["csrf"], "ListConversations", {"pageSize": 30})
        if not data:
            continue
        convs = data.get("conversations") or []
        candidate_parents: list[str] = []
        for idx, c in enumerate(convs):
            cid = str(c.get("id") or "")
            run_state = str((c.get("state") or {}).get("runState") or "")
            if run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
                running.append(cid)
            if idx < 2 and cid:
                candidate_parents.append(cid)
        for pid in (recent_parent_ids or []) + candidate_parents:
            if not pid or pid in checked_parents:
                continue
            checked_parents.add(pid)
            children_data = post_ls_json(
                hub["port"], hub["csrf"], "ListConversations", {"parentConversationId": pid, "pageSize": 30}
            )
            if not children_data:
                continue
            for child in children_data.get("conversations") or []:
                cstate = str((child.get("state") or {}).get("runState") or "")
                if cstate in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
                    running.append(str(child.get("id") or ""))
    return running


def find_active_compute_children(
    hubs: list[dict],
    daemon_cmds: list[str],
    cmd_cache: dict[int, str],
    children_map: dict[int, list[tuple[int, str]]] | None = None,
) -> list[str]:
    if not hubs:
        return []
    if children_map is None:
        children_map, _ = get_process_tree()
    active_cmds: list[str] = []
    live_pids: set[int] = set()
    shell_wrappers = {"powershell.exe", "pwsh.exe", "cmd.exe", "bash.exe", "sh.exe"}

    def _visit(pid: int, exe_name: str, depth: int) -> None:
        if depth > 3:
            return
        live_pids.add(pid)
        if pid not in cmd_cache:
            cmd_cache[pid] = get_process_command_line(pid)
        cmdline = cmd_cache[pid]
        if exe_name.lower() in IGNORED_EXE_NAMES:
            if exe_name.lower() != "cmd.exe":
                return
        if cmdline and (ANTIGRAVITY_INFRA_RE.search(cmdline) or telemetry_reader.is_daemon_or_dev_command(unwrap_shell_command(cmdline))):
            return
        if not is_ignored_or_daemon_command(exe_name, cmdline, daemon_cmds):
            active_cmds.append(f"{exe_name}({pid}): {unwrap_shell_command(cmdline)[:80]}")
            return
        if exe_name.lower() in shell_wrappers:
            for gpid, gexe in children_map.get(pid, []):
                _visit(gpid, gexe, depth + 1)

    for hub in hubs:
        for child_pid, exe_name in children_map.get(hub["pid"], []):
            _visit(child_pid, exe_name, 1)

    for cached_pid in list(cmd_cache):
        if cached_pid not in live_pids:
            del cmd_cache[cached_pid]
    return active_cmds


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", wt.BYTE),
        ("BatteryFlag", wt.BYTE),
        ("BatteryLifePercent", wt.BYTE),
        ("SystemStatusFlag", wt.BYTE),
        ("BatteryLifeTime", wt.DWORD),
        ("BatteryFullLifeTime", wt.DWORD),
    ]


def get_power_status() -> dict:
    if sys.platform != "win32":
        return {"acOnline": None, "batteryPercent": None, "hasBattery": False}
    try:
        sps = SYSTEM_POWER_STATUS()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
            return {"acOnline": None, "batteryPercent": None, "hasBattery": False}
        ac_online = True if sps.ACLineStatus == 1 else (False if sps.ACLineStatus == 0 else None)
        has_battery = (sps.BatteryFlag & 128) == 0
        pct = int(sps.BatteryLifePercent) if sps.BatteryLifePercent <= 100 else None
        return {"acOnline": ac_online, "batteryPercent": pct, "hasBattery": has_battery}
    except Exception:
        return {"acOnline": None, "batteryPercent": None, "hasBattery": False}


def should_cutoff_for_low_battery(power: dict, cutoff_pct: int = BATTERY_SAFETY_MIN_PERCENT) -> bool:
    return (
        power.get("acOnline") is False
        and power.get("batteryPercent") is not None
        and int(power["batteryPercent"]) <= int(cutoff_pct)
    )


def _resolve_sleep_override(plugin_data_dir: Path, now_ms: float) -> dict | None:
    tg_st = read_json_safe(plugin_data_dir / "telegram_state.json") or {}
    ov = tg_st.get("sleepOverride")
    if not isinstance(ov, dict):
        return None
    mode = str(ov.get("mode") or "").strip().lower()
    if mode not in ("hold", "hold_nodisplay", "allow"):
        return None
    until_ms = ov.get("untilMs")
    if isinstance(until_ms, (int, float)) and until_ms > 0 and now_ms >= until_ms:
        return None
    return {"mode": mode, "untilMs": int(until_ms) if isinstance(until_ms, (int, float)) and until_ms > 0 else None}


def evaluate_wake_state(
    app_data_dir: Path,
    plugin_data_dir: Path,
    cmd_cache: dict[int, str] | None = None,
    now_ms: float | None = None,
) -> dict:
    now_ms = now_ms if now_ms is not None else time.time() * 1000.0
    cache = cmd_cache if cmd_cache is not None else {}
    prefs = jules_config.load_prefs_cached(plugin_data_dir)
    power_enabled = bool(prefs.get("power.enabled", True))
    keep_display = bool(prefs.get("power.keepDisplayOn", True))
    ignore_dev = bool(prefs.get("power.ignoreDevServers", True))
    battery_cutoff_pct = int(prefs.get("power.batteryCutoffPct", BATTERY_SAFETY_MIN_PERCENT))
    override = _resolve_sleep_override(plugin_data_dir, now_ms)

    hook_state = read_json_safe(plugin_data_dir / "sleep_guard_state.json") or {}
    active_turns = hook_state.get("activeTurns") or {}
    fresh_turn_ids = [
        cid for cid, ts in active_turns.items() if now_ms - float(ts or 0) <= ACTIVE_HOOK_STALE_SEC * 1000.0
    ]

    daemon_cmds = [
        str(d.get("cmd") or "")
        for d in (hook_state.get("daemonCommands") or [])
        if now_ms - float(d.get("ts") or 0) <= DAEMON_RECORD_TTL_MS
    ] if ignore_dev else []

    children_map, names_map = get_process_tree()
    hubs = discover_live_hubs(app_data_dir, names_map)
    running_convs = find_running_conversations(hubs, recent_parent_ids=fresh_turn_ids)
    compute_children = find_active_compute_children(hubs, daemon_cmds, cache, children_map)
    task_info = telemetry_reader.inspect_active_session_tasks(
        app_data_dir,
        plugin_data_dir=plugin_data_dir,
        now_ms=int(now_ms),
    )
    active_subagents = task_info.get("subagents") or []
    waiting_timers = task_info.get("timers") or []
    bg_scripts = task_info.get("scripts") or []
    waiting_questions = task_info.get("questions") or []
    waiting_permissions = task_info.get("permissions") or []
    for sub in active_subagents:
        sub_cid = str(sub.get("taskId") or "").removeprefix("sub:")
        if sub_cid and sub_cid not in running_convs:
            running_convs.append(sub_cid)

    reasons: list[str] = []
    if running_convs:
        reasons.append(f"running_conversations:{len(running_convs)}")
    if fresh_turn_ids:
        reasons.append(f"active_hook_turns:{len(fresh_turn_ids)}")
    if compute_children:
        reasons.append(f"compute_children:{len(compute_children)}")
    if bg_scripts:
        reasons.append(f"background_scripts:{len(bg_scripts)}")
    if waiting_timers:
        reasons.append(f"pending_schedule_timers:{len(waiting_timers)}")
    if waiting_questions:
        reasons.append(f"pending_clarifications:{len(waiting_questions)}")
    if waiting_permissions:
        reasons.append(f"pending_permissions:{len(waiting_permissions)}")

    power = get_power_status()
    low_battery_cutoff = should_cutoff_for_low_battery(power, cutoff_pct=battery_cutoff_pct)
    eff_keep_display = keep_display
    if override:
        ov_mode = override["mode"]
        if ov_mode == "allow":
            prevent_sleep = False
            reasons = ["manual_override:allow"]
        elif ov_mode in ("hold", "hold_nodisplay"):
            eff_keep_display = False if ov_mode == "hold_nodisplay" else keep_display
            reasons.append(f"manual_override:{ov_mode}")
            prevent_sleep = not low_battery_cutoff
        else:
            prevent_sleep = power_enabled and bool(reasons) and not low_battery_cutoff
    elif not power_enabled:
        prevent_sleep = False
        reasons = ["power_guard_disabled"]
    else:
        prevent_sleep = bool(reasons) and not low_battery_cutoff

    if prevent_sleep:
        flags_str = (
            "ES_CONTINUOUS|ES_SYSTEM_REQUIRED|ES_DISPLAY_REQUIRED"
            if eff_keep_display
            else "ES_CONTINUOUS|ES_SYSTEM_REQUIRED"
        )
    else:
        flags_str = "ES_CONTINUOUS"
    idle_sec = get_user_idle_seconds()
    return {
        "updatedAtMs": int(now_ms),
        "liveHubCount": len(hubs),
        "userIdleSeconds": idle_sec,
        "acOnline": power["acOnline"],
        "batteryPercent": power["batteryPercent"],
        "batterySafetyCutoff": low_battery_cutoff,
        "batteryCutoffPct": battery_cutoff_pct,
        "powerEnabled": power_enabled,
        "keepDisplayOn": eff_keep_display,
        "sleepOverride": override,
        "executionFlags": flags_str,
        "preventSleep": prevent_sleep,
        "reasons": reasons,
        "computeChildren": compute_children[:5],
    }


def apply_execution_state(prevent_sleep: bool, keep_display_on: bool = True) -> None:
    if sys.platform != "win32":
        return
    if prevent_sleep:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | (ES_DISPLAY_REQUIRED if keep_display_on else 0)
    else:
        flags = ES_CONTINUOUS
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


MUTEX_MAIN = "Local\\AgySleepGuardMutex"
MUTEX_AUTO_EXIT = "Local\\AgySleepGuardAutoExitMutex"
EVENT_TAKEOVER = "Local\\AgySleepGuardTakeover"
SIDECAR_HEARTBEAT_STALE_SEC = 15.0


def _create_named_mutex(name: str) -> object | None:
    if sys.platform != "win32":
        return object()
    k32 = ctypes.windll.kernel32
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return None
    if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        k32.CloseHandle(handle)
        return None
    return handle


def _named_mutex_exists(name: str) -> bool:
    if sys.platform != "win32":
        return False
    k32 = ctypes.windll.kernel32
    SYNCHRONIZE = 0x00100000
    handle = k32.OpenMutexW(SYNCHRONIZE, False, name)
    if handle:
        k32.CloseHandle(handle)
        return True
    return False


def _signal_takeover_event() -> object | None:
    if sys.platform != "win32":
        return None
    k32 = ctypes.windll.kernel32
    handle = k32.CreateEventW(None, True, True, EVENT_TAKEOVER)
    if handle:
        k32.SetEvent(handle)
    return handle


def _wait_for_takeover_or_sleep(event_handle: object | None, timeout_sec: float) -> bool:
    """Sleep up to timeout_sec; return True immediately if sidecar takeover is signaled."""
    if sys.platform != "win32" or not event_handle:
        time.sleep(timeout_sec)
        return False
    k32 = ctypes.windll.kernel32
    res = k32.WaitForSingleObject(event_handle, int(timeout_sec * 1000))
    return res == 0  # WAIT_OBJECT_0


def is_sidecar_status_fresh(status_path: Path, now_ms: float | None = None) -> bool:
    data = read_json_safe(status_path)
    if not isinstance(data, dict) or data.get("mode") != "sidecar":
        return False
    ts = float(data.get("updatedAtMs") or 0)
    now = now_ms if now_ms is not None else time.time() * 1000.0
    return (now - ts) <= SIDECAR_HEARTBEAT_STALE_SEC * 1000.0


def acquire_single_instance_mutex(auto_exit: bool = False, status_path: Path | None = None) -> tuple[object | None, object | None, object | None]:
    """Return (main_mutex, auto_exit_mutex, takeover_event).

    - `--auto-exit` yields immediately if another instance holds `Local\\AgySleepGuardMutex`
      or if a persistent sidecar heartbeat is active.
    - Persistent sidecar (`auto_exit=False`) signals `Local\\AgySleepGuardTakeover` if an
      `--auto-exit` instance currently owns the mutex and waits briefly for handoff so
      Antigravity's sidecar supervisor does not enter a 61s restart loop.
    """
    if sys.platform != "win32":
        return object(), (object() if auto_exit else None), None
    k32 = ctypes.windll.kernel32

    if auto_exit:
        if status_path is not None and is_sidecar_status_fresh(status_path):
            return None, None, None
        auto_handle = _create_named_mutex(MUTEX_AUTO_EXIT)
        if auto_handle is None:
            return None, None, None
        main_handle = _create_named_mutex(MUTEX_MAIN)
        if main_handle is None:
            k32.CloseHandle(auto_handle)
            return None, None, None
        takeover_ev = k32.CreateEventW(None, True, False, EVENT_TAKEOVER)
        return main_handle, auto_handle, takeover_ev

    main_handle = _create_named_mutex(MUTEX_MAIN)
    if main_handle is not None:
        return main_handle, None, None

    if _named_mutex_exists(MUTEX_AUTO_EXIT):
        ev = _signal_takeover_event()
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                main_handle = _create_named_mutex(MUTEX_MAIN)
                if main_handle is not None:
                    return main_handle, None, None
                time.sleep(0.15)
        finally:
            if ev:
                k32.CloseHandle(ev)

    return None, None, None


def run_self_test() -> int:
    # 1. Dev servers and Antigravity infra must be ignored (allow sleep).
    assert is_ignored_or_daemon_command("conhost.exe", r"\??\C:\WINDOWS\system32\conhost.exe 0x4")
    assert is_ignored_or_daemon_command(
        "cmd.exe",
        r'C:\WINDOWS\system32\cmd.exe /c ""C:\Users\u\AppData\Roaming\Antigravity\bin\agy-node.cmd" foo"',
    )
    assert is_ignored_or_daemon_command(
        "node.exe",
        r'node "C:\Users\u\AppData\Roaming\npm\node_modules\@cloudflare\mcp-server-cloudflare\dist\index.js"',
    )
    assert is_ignored_or_daemon_command(
        "powershell.exe",
        'powershell.exe -Command "try { $OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
        '[Console]::OutputEncoding = $OutputEncoding } catch {}; pnpm dev"',
    )
    assert is_ignored_or_daemon_command("powershell.exe", "npm run dev")
    assert is_ignored_or_daemon_command("powershell.exe", "npm run app")
    assert is_ignored_or_daemon_command("rtk.exe", r'"C:\Users\u\.cargo\bin\rtk.exe" npm run app')
    assert is_ignored_or_daemon_command(
        "rtk.exe",
        r'"C:\Users\u\.cargo\bin\rtk.exe" python custom_app_daemon.py',
        ["rtk python custom_app_daemon.py"],
    )
    assert is_ignored_or_daemon_command("pnpm.exe", r'"C:\Users\u\AppData\Roaming\npm\pnpm.exe" dev')
    assert is_ignored_or_daemon_command("node.exe", r'node "C:\app\node_modules\astro\bin\astro.mjs" dev')
    assert is_ignored_or_daemon_command("powershell.exe", "uvicorn app:app --reload")
    assert is_ignored_or_daemon_command("powershell.exe", "python custom_daemon.py", ["custom_daemon.py"])
    assert is_ignored_or_daemon_command("fastsh.exe", r'"C:\Users\u\.cargo\bin\fastsh.exe" mcp')
    assert is_ignored_or_daemon_command("hook_runner.exe", r'"C:\Users\u\.gemini\config\plugins\developer-standards\bin\hook_runner.exe" pre-command')
    assert is_ignored_or_daemon_command("node.exe", r'node "C:\Users\u\scripts\hook_runner.mjs" pre-command')

    # 2. Compute/test/training workloads must hold wake lock.
    assert not is_ignored_or_daemon_command("fastsh.exe", r'"C:\Users\u\.cargo\bin\fastsh.exe" run --cmd "pytest"')
    assert not is_ignored_or_daemon_command(
        "powershell.exe",
        'powershell.exe -Command "try { $OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
        '[Console]::OutputEncoding = $OutputEncoding } catch {}; py -3 train.py --epochs 20"',
    )
    assert not is_ignored_or_daemon_command("powershell.exe", "cargo test --workspace")
    assert not is_ignored_or_daemon_command("powershell.exe", "pytest -q")

    # 3. Battery safety cutoff, idle API, and SetThreadExecutionState probe on Windows.
    assert should_cutoff_for_low_battery({"acOnline": False, "batteryPercent": 15})
    assert not should_cutoff_for_low_battery({"acOnline": False, "batteryPercent": 16})
    assert not should_cutoff_for_low_battery({"acOnline": True, "batteryPercent": 10})
    if sys.platform == "win32":
        power = get_power_status()
        assert "batteryPercent" in power
        idle = get_user_idle_seconds()
        assert idle is not None and idle >= 0
        apply_execution_state(True)
        apply_execution_state(False)

    print("sleep_guard.py self-test: PASS")
    return 0


def _redirect_stderr_to_log(plugin_data_dir: Path) -> None:
    """Capture sidecar stderr to plugin_data/sleep_guard.err.log with a 256 KB cap."""
    try:
        plugin_data_dir.mkdir(parents=True, exist_ok=True)
        err_path = plugin_data_dir / "sleep_guard.err.log"
        if err_path.exists() and err_path.stat().st_size > 256 * 1024:
            err_path.write_text("", encoding="utf-8")
        sys.stderr = open(err_path, "a", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity smart Windows sleep-guard sidecar.")
    parser.add_argument("--once", action="store_true", help="Evaluate once, print JSON status, and exit.")
    parser.add_argument("--auto-exit", action="store_true", help="Exit when no live Antigravity hub exists for >60s.")
    parser.add_argument("--self-test", action="store_true", help="Run internal classification and API self-tests.")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    app_data_dir = get_app_data_dir()
    plugin_data_dir = get_plugin_data_dir()
    status_path = plugin_data_dir / "sleep_guard_status.json"

    if args.once:
        status = evaluate_wake_state(app_data_dir, plugin_data_dir)
        atomic_write_json(status_path, status)
        print(json.dumps(status, indent=2))
        return 0

    _redirect_stderr_to_log(plugin_data_dir)
    mutex, auto_exit_mutex, takeover_event = acquire_single_instance_mutex(
        auto_exit=args.auto_exit,
        status_path=status_path,
    )
    if mutex is None:
        return 0

    cmd_cache: dict[int, str] = {}
    no_hub_since: float | None = None
    last_prevent: bool | None = None
    stop_event = threading.Event()
    tg_thread = threading.Thread(
        target=telegram_bridge.run_poller_loop,
        args=(app_data_dir, plugin_data_dir, stop_event, discover_live_hubs),
        daemon=True,
    )
    tg_thread.start()

    try:
        while True:
            status = evaluate_wake_state(app_data_dir, plugin_data_dir, cmd_cache)
            status["mode"] = "auto-exit" if args.auto_exit else "sidecar"
            status["pid"] = os.getpid()
            atomic_write_json(status_path, status)
            telegram_bridge.process_pending_notifications(
                plugin_data_dir,
                status.get("userIdleSeconds"),
                status.get("updatedAtMs"),
                app_data_dir=app_data_dir,
                live_hubs_fn=discover_live_hubs,
            )
            prevent = bool(status["preventSleep"])
            keep_disp = bool(status.get("keepDisplayOn", True))
            if prevent != last_prevent:
                apply_execution_state(prevent, keep_display_on=keep_disp)
                last_prevent = prevent
            elif prevent:
                apply_execution_state(True, keep_display_on=keep_disp)

            poll_sec = int(jules_config.load_prefs_cached(plugin_data_dir).get("power.pollIntervalSec", POLL_INTERVAL_SEC))
            if args.auto_exit:
                if _wait_for_takeover_or_sleep(takeover_event, poll_sec):
                    break
                if status["liveHubCount"] == 0:
                    if no_hub_since is None:
                        no_hub_since = time.time()
                    elif time.time() - no_hub_since > 60:
                        break
                else:
                    no_hub_since = None
            else:
                time.sleep(poll_sec)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        telegram_bridge.shutdown_worker()
        apply_execution_state(False)
        if sys.platform == "win32":
            k32 = ctypes.windll.kernel32
            for h in (takeover_event, auto_exit_mutex, mutex):
                if h:
                    k32.CloseHandle(h)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
