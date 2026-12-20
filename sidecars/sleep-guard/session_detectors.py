#!/usr/bin/env python3
"""Session activity state, native wait & stall detectors, subagents, and runtime HTML formatters."""

from __future__ import annotations

import concurrent.futures
import glob
import json
import re
import sqlite3
import time
import urllib.request
from pathlib import Path

from quota_telemetry import (
    fetch_live_model_catalog,
    format_session_bars_html,
    get_chat_metrics_map,
    get_recent_chat_metrics,
    resolve_effective_session_model,
)
from telemetry_core import (
    TELEMETRY_DATA_DIR,
    _CACHE_LOCK,
    _CONVS_CACHE,
    _NO_PROXY_OPENER,
    _is_dev_or_watch_command,
    _is_internal_cli_session,
    _load_db_conversation_meta,
    _match_project,
    _parse_iso_ms,
    _run_git_ro,
    format_count,
    format_duration_short,
    is_daemon_or_dev_command,
    list_projects,
    pick_variant,
    read_json_safe,
    resolve_hubs,
)
from transcript_rag import _read_last_transcript_turns
from voice_variants import _V_SUBAGENTS_EMPTY, _V_SUBAGENTS_OPEN


def _read_transcript_task_states(
    app_data_dir: Path,
    conv_id: str,
    max_tail_bytes: int = 131_072,
    daemon_cmds: list[str] | None = None,
) -> tuple[set[int], set[str], list[dict]]:
    """Inspect transcript.jsonl tail for live RUNNING background tasks and SYSTEM_MESSAGE completions."""
    logs_dir = app_data_dir / "brain" / str(conv_id) / ".system_generated" / "logs"
    target = logs_dir / "transcript.jsonl"
    if not target.exists():
        return set(), set(), []
    done_steps: set[int] = set()
    done_task_ids: set[str] = set()
    running_by_id: dict[str, dict] = {}
    unit_mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    try:
        size = target.stat().st_size
        with target.open("rb") as fh:
            if max_tail_bytes > 0 and size > max_tail_bytes:
                fh.seek(size - max_tail_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
        for raw_line in chunk.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if not any(
                tok in line
                for tok in ("SYSTEM_MESSAGE", "RUNNING", "DONE", "CANCELLED", "ERROR", "FAILED", "COMPLETED")
            ):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            step_idx = obj.get("step_index")
            typ = obj.get("type")
            status = str(obj.get("status") or "").upper()
            content = str(obj.get("content") or "")

            if typ == "SYSTEM_MESSAGE":
                for pat in (r'Task id "([^"]+)"', r"sender=([^\s\]\r\n]+)"):
                    for m in re.finditer(pat, content):
                        tid = m.group(1).strip()
                        if tid:
                            done_task_ids.add(tid)
                            running_by_id.pop(tid, None)
                            sm = re.search(r"/task-(\d+)$", tid)
                            if sm:
                                done_steps.add(int(sm.group(1)))
                continue

            if typ != "GENERIC" or not isinstance(step_idx, int):
                continue

            if status in ("DONE", "CANCELLED", "ERROR", "FAILED", "COMPLETED"):
                done_steps.add(step_idx)
                for tid in [k for k, v in running_by_id.items() if v.get("stepIdx") == step_idx]:
                    done_task_ids.add(tid)
                    running_by_id.pop(tid, None)
            elif status == "RUNNING":
                if "Tool is running as a background task" not in content:
                    continue
                tid_m = re.search(r"with task id:\s*([^\s\r\n]+)", content, re.IGNORECASE)
                desc_m = re.search(r"Task Description:\s*([^\r\n]+)", content, re.IGNORECASE)
                task_id = tid_m.group(1).strip() if tid_m else f"{conv_id}/step-{step_idx}"
                if task_id in done_task_ids or step_idx in done_steps:
                    continue
                desc = desc_m.group(1).strip() if desc_m else "background task"
                started_ms = _parse_iso_ms(str(obj.get("created_at") or ""))
                expires_ms = 0
                if desc.lower().startswith("timer:"):
                    kind = "timer"
                    dm = re.search(r"Timer:\s*(\d+)\s*([smhd])\b", desc, re.IGNORECASE)
                    if dm and started_ms > 0:
                        expires_ms = started_ms + int(dm.group(1)) * unit_mult.get(dm.group(2).lower(), 60) * 1000
                elif desc.lower().startswith("cron:"):
                    kind = "cron"
                else:
                    if is_daemon_or_dev_command(desc, daemon_cmds):
                        continue
                    kind = "script"
                running_by_id[task_id] = {
                    "taskId": task_id,
                    "convId": str(conv_id),
                    "stepIdx": step_idx,
                    "kind": kind,
                    "label": desc[:140],
                    "startedAtMs": started_ms,
                    "expiresAt": expires_ms,
                }
    except Exception:
        return set(), set(), []
    return done_steps, done_task_ids, list(running_by_id.values())


def _load_running_subagents(app_data_dir: Path) -> list[dict]:
    db_path = app_data_dir / "conversation_summaries.db"
    if not db_path.exists():
        return []
    out: list[dict] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            has_parent_col = "parent_conversation_id" in cols
            has_parents_tbl = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_parents'"
                ).fetchone()
            )
            parent_map: dict[str, str] = {}
            depth_map: dict[str, int] = {}
            if has_parent_col:
                for cid, pid, nd in conn.execute(
                    "SELECT conversation_id, parent_conversation_id, nesting_depth "
                    "FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 150"
                ).fetchall():
                    c_low = str(cid or "").strip().lower()
                    if c_low:
                        depth_map[c_low] = int(nd or 0)
                        if pid:
                            parent_map[c_low] = str(pid).strip()
            if has_parents_tbl:
                for cid, pid in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall():
                    c_low = str(cid or "").strip().lower()
                    if c_low and pid and c_low not in parent_map:
                        parent_map[c_low] = str(pid).strip()

            def _root_parent(cid: str) -> tuple[str, str]:
                direct = parent_map.get(cid.lower(), "")
                cur = direct
                seen: set[str] = {cid.lower()}
                while cur and cur.lower() not in seen:
                    seen.add(cur.lower())
                    nxt = parent_map.get(cur.lower(), "")
                    if not nxt or depth_map.get(cur.lower(), -1) == 0:
                        break
                    cur = nxt
                return direct, cur

            rows = conn.execute(
                "SELECT conversation_id, title, last_modified_time FROM conversation_summaries "
                "WHERE nesting_depth > 0 AND status LIKE '%RUNNING%' "
                "ORDER BY last_modified_time DESC LIMIT 20"
            ).fetchall()
            for cid, title, mod_time in rows:
                if not cid:
                    continue
                direct_parent, root_parent = _root_parent(str(cid))
                out.append(
                    {
                        "convId": str(cid),
                        "parentId": direct_parent,
                        "rootParentId": root_parent or direct_parent,
                        "title": str(title or str(cid)[:8]).strip(),
                        "startedAtMs": _parse_iso_ms(str(mod_time or "")),
                    }
                )
        finally:
            conn.close()
    except Exception:
        return []
    return out


def inspect_active_session_tasks(
    app_data_dir: Path,
    plugin_data_dir: Path | None = None,
    config_dir: Path | None = None,
    now_ms: int | None = None,
) -> dict:
    """Return active timers, crons, background scripts, subagents, and questions keyed by session."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    p_dir = plugin_data_dir
    if p_dir is None:
        cand = app_data_dir / "plugin_data" / "developer-standards"
        p_dir = cand if cand.exists() else None

    sg_state = read_json_safe(p_dir / "sleep_guard_state.json") if p_dir else None
    sg_state = sg_state or {}
    daemon_cmds = [
        str(d.get("cmd") or "")
        for d in (sg_state.get("daemonCommands") or [])
        if isinstance(d, dict) and now - int(d.get("ts") or 0) <= 24 * 3600 * 1000
    ]
    projects = list_projects(config_dir=config_dir)
    proj_name_by_id = {p["id"]: p["name"] for p in projects}
    proj_name_by_id["outside-of-project"] = "general"
    proj_name_by_id["default-cli-project"] = "cli"
    db_meta = _load_db_conversation_meta(app_data_dir, limit=60)

    def _meta_for(cid: str, fallback_title: str = "", fallback_proj: str = "") -> tuple[str, str]:
        row = db_meta.get(cid.lower()) or {}
        pid = row.get("projectId") or ""
        proj = proj_name_by_id.get(pid) or fallback_proj or ("general" if pid == "outside-of-project" else (pid[:12] if pid else "general"))
        title = (row.get("title") or fallback_title or cid[:8])[:70]
        return title, proj

    by_conv: dict[str, list[dict]] = {}
    seen_task_keys: set[tuple[str, str]] = set()
    transcript_cache: dict[str, tuple[set[int], set[str], list[dict]]] = {}

    def _get_tx(cid: str, deep: bool = False) -> tuple[set[int], set[str], list[dict]]:
        c_low = cid.lower()
        if c_low not in transcript_cache or deep:
            tail_bytes = 4_194_304 if deep else 131_072
            transcript_cache[c_low] = _read_transcript_task_states(
                app_data_dir,
                cid,
                max_tail_bytes=tail_bytes,
                daemon_cmds=daemon_cmds,
            )
        return transcript_cache[c_low]

    def _append_task(cid: str, task: dict) -> None:
        c_low = cid.lower()
        if not c_low:
            return
        t_key = (c_low, str(task.get("taskId") or f"{task.get('kind')}:{task.get('label')[:40]}"))
        if t_key in seen_task_keys:
            return
        seen_task_keys.add(t_key)
        by_conv.setdefault(c_low, []).append(task)

    for t in sg_state.get("activeTimers") or []:
        if not isinstance(t, dict):
            continue
        cid = str(t.get("convId") or "").strip()
        exp = int(t.get("expiresAt") or 0)
        if not cid or exp <= now:
            continue
        step_idx = t.get("stepIdx")
        task_id = str(t.get("taskId") or f"{cid}/step-{step_idx}" if isinstance(step_idx, int) else f"{cid}/timer-{exp}")
        done_steps, done_tids, _ = _get_tx(cid, deep=True)
        if (isinstance(step_idx, int) and step_idx in done_steps) or task_id in done_tids:
            continue
        title, proj = _meta_for(cid)
        _append_task(
            cid,
            {
                "taskId": task_id,
                "convId": cid,
                "shortId": cid[:8],
                "title": title,
                "project": proj,
                "kind": "timer",
                "stepIdx": step_idx,
                "secLeft": max(0, int((exp - now) / 1000)),
                "elapsedSec": max(0, int((now - int(t.get("ts") or now)) / 1000)),
                "label": str(t.get("prompt") or "scheduled timer").strip(),
            },
        )

    for tid, task in (sg_state.get("activeTasks") or {}).items():
        if not isinstance(task, dict):
            continue
        cid = str(task.get("convId") or "").strip()
        kind = str(task.get("kind") or "script").strip()
        label = str(task.get("label") or kind).strip()
        if kind == "script" and is_daemon_or_dev_command(label, daemon_cmds):
            continue
        exp = int(task.get("expiresAt") or 0)
        started = int(task.get("startedAtMs") or 0)
        if not cid or (exp > 0 and exp <= now) or (started > 0 and now - started > 6 * 3600 * 1000):
            continue
        step_idx = task.get("stepIdx")
        task_id = str(task.get("taskId") or tid)
        done_steps, done_tids, _ = _get_tx(cid, deep=True)
        if (isinstance(step_idx, int) and step_idx in done_steps) or task_id in done_tids:
            continue
        title, proj = _meta_for(cid)
        _append_task(
            cid,
            {
                "taskId": task_id,
                "convId": cid,
                "shortId": cid[:8],
                "title": title,
                "project": proj,
                "kind": kind,
                "stepIdx": step_idx,
                "secLeft": max(0, int((exp - now) / 1000)) if exp > 0 else None,
                "elapsedSec": max(0, int((now - (started or now)) / 1000)),
                "cron": str(task.get("cron") or ""),
                "label": str(task.get("label") or kind).strip(),
            },
        )

    # Scan tail of transcript.jsonl for recent root conversations to discover live RUNNING tasks even if hooks missed.
    scan_cids = [row["id"] for row in list(db_meta.values())[:10]]
    for cid in scan_cids:
        _, _, live_steps = _get_tx(cid)
        for st in live_steps:
            exp = int(st.get("expiresAt") or 0)
            if exp > 0 and exp <= now:
                continue
            started = int(st.get("startedAtMs") or 0)
            if st.get("kind") == "script":
                if is_daemon_or_dev_command(str(st.get("label") or ""), daemon_cmds):
                    continue
                if started > 0 and now - started > 6 * 3600 * 1000:
                    continue
            title, proj = _meta_for(cid)
            step_idx = st.get("stepIdx")
            c_low = cid.lower()
            existing_for_step = any(
                x.get("stepIdx") == step_idx or x.get("taskId") == st.get("taskId")
                for x in by_conv.get(c_low, [])
            )
            if existing_for_step:
                continue
            _append_task(
                cid,
                {
                    "taskId": str(st["taskId"]),
                    "convId": cid,
                    "shortId": cid[:8],
                    "title": title,
                    "project": proj,
                    "kind": str(st.get("kind") or "script"),
                    "stepIdx": step_idx,
                    "secLeft": max(0, int((exp - now) / 1000)) if exp > 0 else None,
                    "elapsedSec": max(0, int((now - (started or now)) / 1000)),
                    "label": str(st.get("label") or "background task"),
                },
            )

    for sub in _load_running_subagents(app_data_dir):
        owner = sub.get("rootParentId") or sub.get("parentId") or sub["convId"]
        title, proj = _meta_for(owner, fallback_title=sub["title"])
        _append_task(
            owner,
            {
                "taskId": f"sub:{sub['convId']}",
                "convId": owner,
                "shortId": owner[:8],
                "title": title,
                "project": proj,
                "kind": "subagent",
                "subagentId": sub["convId"][:8],
                "elapsedSec": max(0, int((now - (sub["startedAtMs"] or now)) / 1000)) if sub["startedAtMs"] else None,
                "label": sub["title"],
            },
        )

    def _append_pending_items(bucket: dict, kind: str, default_label: str) -> None:
        if not isinstance(bucket, dict):
            return
        for item_id, item in bucket.items():
            if not isinstance(item, dict):
                continue
            cid = str(item.get("convId") or "").strip()
            created = int(item.get("createdAtMs") or 0)
            if not cid or (created and now - created > 2 * 3600 * 1000):
                continue
            title, proj = _meta_for(cid, fallback_title=str(item.get("title") or ""), fallback_proj=str(item.get("project") or ""))
            _append_task(
                cid,
                {
                    "taskId": f"{kind[0]}:{item_id}",
                    "convId": cid,
                    "shortId": cid[:8],
                    "title": title,
                    "project": proj,
                    "kind": kind,
                    "elapsedSec": max(0, int((now - (created or now)) / 1000)),
                    "label": str(item.get("summary") or default_label).strip(),
                },
            )

    _append_pending_items(sg_state.get("pendingQuestions") or {}, "question", "clarification waiting")
    _append_pending_items(sg_state.get("pendingPermissions") or {}, "permission", "permission waiting")

    if p_dir and (p_dir / "tg_requests").exists():
        for p in sorted((p_dir / "tg_requests").glob("*.json"))[:10]:
            r = read_json_safe(p)
            if not r:
                continue
            cid = str(r.get("convId") or "").strip()
            exp = int(r.get("expiresAtMs") or 0)
            if not cid or (exp > 0 and exp <= now):
                continue
            req_kind = "permission" if r.get("kind") == "permission" else "question"
            title, proj = _meta_for(cid, fallback_title=str(r.get("title") or ""), fallback_proj=str(r.get("project") or ""))
            _append_task(
                cid,
                {
                    "taskId": f"tg:{r.get('reqId') or p.stem}",
                    "convId": cid,
                    "shortId": cid[:8],
                    "title": title,
                    "project": proj,
                    "kind": req_kind,
                    "secLeft": max(0, int((exp - now) / 1000)) if exp > 0 else None,
                    "elapsedSec": max(0, int((now - int(r.get("createdAtMs") or now)) / 1000)),
                    "label": str(r.get("questionSummary") or f"Telegram {req_kind} waiting").strip(),
                },
            )

    all_tasks = [item for items in by_conv.values() for item in items]
    return {
        "byConv": by_conv,
        "timers": [x for x in all_tasks if x["kind"] in ("timer", "cron")],
        "scripts": [x for x in all_tasks if x["kind"] == "script"],
        "subagents": [x for x in all_tasks if x["kind"] == "subagent"],
        "questions": [x for x in all_tasks if x["kind"] == "question"],
        "permissions": [x for x in all_tasks if x["kind"] == "permission"],
        "all": all_tasks,
    }


def get_conversations_snapshot(
    app_data_dir: Path,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    project_id: str | None = None,
    include_archived: bool = False,
    limit: int = 25,
    config_dir: Path | None = None,
    plugin_data_dir: Path | None = None,
    task_info: dict | None = None,
) -> list[dict]:
    """Return recent & running conversations enriched with project name, live wait/script state, and telemetry."""
    use_cache = telemetry_dir is None and config_dir is None
    cache_key = (str(app_data_dir), str(project_id or ""), bool(include_archived), int(limit))
    if use_cache:
        with _CACHE_LOCK:
            cached = _CONVS_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < 20.0:
                return [dict(item) for item in cached[1]]

    hubs = resolve_hubs(app_data_dir, live_hubs_fn=live_hubs_fn)
    projects = list_projects(config_dir=config_dir)
    proj_name_by_id = {p["id"]: p["name"] for p in projects}
    proj_name_by_id["outside-of-project"] = "general"
    proj_name_by_id["default-cli-project"] = "cli"
    db_meta = _load_db_conversation_meta(app_data_dir, limit=max(40, limit * 2))
    metrics_map = get_chat_metrics_map(telemetry_dir)
    if task_info is None:
        task_info = inspect_active_session_tasks(
            app_data_dir,
            plugin_data_dir=plugin_data_dir,
            config_dir=config_dir,
        )
    tasks_by_conv = task_info["byConv"]

    convs: list[dict] = []
    seen: set[str] = set()
    req_body: dict = {"pageSize": min(25, max(int(limit), int(limit) + 2)), "includeArchived": bool(include_archived)}
    if project_id:
        req_body["projectId"] = project_id

    for hub in hubs:
        url = f"http://127.0.0.1:{hub['port']}/product.v1.ConversationService/ListConversations"
        req = urllib.request.Request(
            url,
            data=json.dumps(req_body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": str(hub["csrf"]),
            },
            method="POST",
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for conv in data.get("conversations") or []:
                cid = str(conv.get("id") or "")
                cid_low = cid.lower()
                if not cid or cid_low in seen:
                    continue
                seen.add(cid_low)
                meta = conv.get("metadata") or {}
                ann = conv.get("annotations") or {}
                st = conv.get("state") or {}
                db_row = db_meta.get(cid_low) or {}
                pid = str(meta.get("projectId") or db_row.get("projectId") or "outside-of-project")
                explicit_title = str(ann.get("title") or db_row.get("title") or "").strip()
                ws_uris = str(meta.get("workspaceUris") or db_row.get("workspaceUris") or "")
                c_tasks = tasks_by_conv.get(cid_low) or []
                if _is_internal_cli_session(pid, explicit_title, ws_uris) and not c_tasks:
                    continue
                raw_title = (explicit_title or str(st.get("summary") or "") or cid[:8]).strip()
                m = metrics_map.get(cid_low) or {}
                sp = (m.get("speed") or {}).get("latestTps")
                ca = (m.get("cache") or {}).get("hitRate")
                cx = (m.get("context") or {}).get("usedFraction")
                rs = str(st.get("runState") or "RUN_STATE_IDLE")
                act_state = (
                    "cancelling" if rs == "RUN_STATE_CANCELLING"
                    else "running" if rs == "RUN_STATE_RUNNING"
                    else "script" if any(t.get("kind") == "script" for t in c_tasks)
                    else "waiting" if c_tasks
                    else "idle"
                )
                convs.append(
                    {
                        "id": cid,
                        "shortId": cid[:8],
                        "title": raw_title[:80],
                        "summary": str(st.get("summary") or "")[:160],
                        "projectId": pid,
                        "project": proj_name_by_id.get(pid, "general" if pid == "outside-of-project" else pid[:12]),
                        "runState": rs,
                        "activityState": act_state,
                        "activeTasks": c_tasks,
                        "archived": bool(ann.get("archived")),
                        "pinned": bool(ann.get("pinned")),
                        "starred": bool(ann.get("starred")),
                        "updateTime": str(st.get("updateTime") or ""),
                        "tps": round(sp, 1) if isinstance(sp, (int, float)) else None,
                        "cacheHitPct": round(ca * 100) if isinstance(ca, (int, float)) else None,
                        "ctxPct": round(cx * 100) if isinstance(cx, (int, float)) else None,
                        "model": str(m.get("model") or "").strip() or None,
                        "modelSavedAtMs": int(m.get("savedAtMs") or 0),
                    }
                )
        except Exception:
            continue

    if not convs and db_meta:
        for cid_low, row in db_meta.items():
            pid = row.get("projectId") or "outside-of-project"
            if project_id and pid != project_id:
                continue
            c_tasks = tasks_by_conv.get(cid_low) or []
            if _is_internal_cli_session(pid, row.get("title") or "", row.get("workspaceUris") or "") and not c_tasks:
                continue
            m = metrics_map.get(cid_low) or {}
            sp = (m.get("speed") or {}).get("latestTps")
            ca = (m.get("cache") or {}).get("hitRate")
            cx = (m.get("context") or {}).get("usedFraction")
            status = row.get("status") or ""
            rs = "RUN_STATE_RUNNING" if "RUNNING" in status else "RUN_STATE_IDLE"
            act_state = (
                "running" if rs == "RUN_STATE_RUNNING"
                else "script" if any(t.get("kind") == "script" for t in c_tasks)
                else "waiting" if c_tasks
                else "idle"
            )
            convs.append(
                {
                    "id": row["id"],
                    "shortId": row["id"][:8],
                    "title": (row["title"] or row["id"][:8])[:80],
                    "summary": "",
                    "projectId": pid,
                    "project": proj_name_by_id.get(pid, "general" if pid == "outside-of-project" else pid[:12]),
                    "runState": rs,
                    "activityState": act_state,
                    "activeTasks": c_tasks,
                    "archived": False,
                    "pinned": False,
                    "starred": False,
                    "updateTime": row.get("lastModifiedTime") or "",
                    "tps": round(sp, 1) if isinstance(sp, (int, float)) else None,
                    "cacheHitPct": round(ca * 100) if isinstance(ca, (int, float)) else None,
                    "ctxPct": round(cx * 100) if isinstance(cx, (int, float)) else None,
                    "model": str(m.get("model") or "").strip() or None,
                    "modelSavedAtMs": int(m.get("savedAtMs") or 0),
                }
            )
    out = convs[:limit]
    if use_cache:
        with _CACHE_LOCK:
            _CONVS_CACHE[cache_key] = (time.monotonic(), [dict(item) for item in out])
    return out


def get_running_conversations(app_data_dir: Path, live_hubs_fn=None, config_dir: Path | None = None) -> list[dict]:
    return [
        c
        for c in get_conversations_snapshot(app_data_dir, live_hubs_fn=live_hubs_fn, limit=12, config_dir=config_dir)
        if c.get("runState") in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING")
    ]


def _query_live_conversation_model(
    app_data_dir: Path,
    conv_id: str,
    live_hubs_fn=None,
) -> str | None:
    """Read newest generatorMetadata modelDisplayName/model for a single conversation from a live hub."""
    for hub in resolve_hubs(app_data_dir, live_hubs_fn=live_hubs_fn):
        url = f"http://127.0.0.1:{hub['port']}/exa.language_server_pb.LanguageServerService/GetCascadeTrajectory"
        req = urllib.request.Request(
            url,
            data=json.dumps({"cascadeId": str(conv_id)}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": str(hub["csrf"]),
            },
            method="POST",
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            gm = ((data.get("trajectory") or {}).get("generatorMetadata") or [])
            for g in reversed(gm):
                if not isinstance(g, dict):
                    continue
                cm = g.get("chatModel") or {}
                if not isinstance(cm, dict):
                    continue
                val = str(cm.get("modelDisplayName") or cm.get("model") or "").strip()
                if val:
                    return val
        except Exception:
            continue
    return None


def get_conversation_detail(
    app_data_dir: Path,
    conv_query: str,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
) -> dict | None:
    q = str(conv_query or "").strip().lower()
    if len(q) < 4:
        return None
    snaps = get_conversations_snapshot(
        app_data_dir,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        include_archived=True,
        limit=60,
        config_dir=config_dir,
    )
    match = next((c for c in snaps if c["id"].lower() == q or c["id"].lower().startswith(q)), None)
    if not match:
        db_meta = _load_db_conversation_meta(app_data_dir, limit=120)
        for cid_low, row in db_meta.items():
            if cid_low == q or cid_low.startswith(q):
                pid = str(row.get("projectId") or "outside-of-project")
                proj_name = "general"
                if pid != "outside-of-project":
                    projects = list_projects(config_dir=config_dir)
                    ws_low = str(row.get("workspaceUris") or "").lower()
                    matched_p = next(
                        (
                            p
                            for p in projects
                            if p["id"] == pid
                            or (p.get("folderPath") and Path(p["folderPath"]).name.lower() in ws_low)
                        ),
                        None,
                    )
                    proj_name = matched_p["name"] if matched_p else pid[:12]
                match = {
                    "id": row["id"],
                    "shortId": row["id"][:8],
                    "title": row["title"] or row["id"][:8],
                    "summary": "",
                    "projectId": pid,
                    "project": proj_name,
                    "runState": "RUN_STATE_IDLE",
                    "tps": None,
                    "cacheHitPct": None,
                    "ctxPct": None,
                }
                break
    if not match:
        return None
    if not match.get("model"):
        live_mod = _query_live_conversation_model(app_data_dir, str(match["id"]), live_hubs_fn=live_hubs_fn)
        if live_mod:
            match["model"] = live_mod
    last_user, last_resp = _read_last_transcript_turns(app_data_dir, str(match["id"]))
    return {**match, "lastUserInput": last_user, "lastResponse": last_resp}


def _format_task_brief(task: dict) -> str:
    kind = str(task.get("kind") or "task")
    label = str(task.get("label") or kind).strip()[:65]
    if kind == "timer" and isinstance(task.get("secLeft"), (int, float)):
        return f"waiting {format_duration_short(task['secLeft'] * 1000)} on timer ({label})"
    if kind == "cron":
        expr = str(task.get("cron") or "").strip()
        return f"cron schedule {expr} ({label})".strip()
    if kind == "script":
        el = format_duration_short((task.get("elapsedSec") or 0) * 1000) if isinstance(task.get("elapsedSec"), (int, float)) else ""
        prefix = f"running script ({el})" if el else "running script"
        return f"{prefix}: {label}"
    if kind == "subagent":
        sid = str(task.get("subagentId") or "").strip()
        prefix = f"subagent {sid}" if sid else "subagent"
        return f"waiting on {prefix}: {label}"
    if kind == "question":
        return f"waiting for your answer: {label}"
    return label


def format_chats_metrics_text(
    app_data_dir: Path,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    plugin_data_dir: Path | None = None,
    session_overrides: dict | None = None,
) -> str:
    import html as _html

    snaps = get_conversations_snapshot(
        app_data_dir,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        limit=25,
        plugin_data_dir=plugin_data_dir,
    )
    running = [c for c in snaps if c.get("runState") in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING")]
    waiting = [c for c in snaps if c.get("activityState") in ("waiting", "script")]
    title_by_id = {c["id"].lower(): c for c in snaps}
    metrics_map = get_chat_metrics_map(telemetry_dir)
    catalog = fetch_live_model_catalog(app_data_dir, live_hubs_fn=live_hubs_fn)
    lines = []
    if running:
        lines.append(f"▸ <b>Running ({len(running)})</b>")
        for c in running[:8]:
            m = metrics_map.get(c["id"].lower()) or {}
            sp = (m.get("speed") or {}).get("latestTps")
            ca = (m.get("cache") or {}).get("hitRate")
            cx = (m.get("context") or {}).get("usedFraction")
            stats = []
            if isinstance(sp, (int, float)):
                stats.append(f"{sp:.1f} tok/s")
            if isinstance(ca, (int, float)):
                stats.append(f"cache {round(ca * 100)}%")
            extra = f" · {' · '.join(stats)}" if stats else ""
            ctx_pct = round(cx * 100) if isinstance(cx, (int, float)) else None
            eff_model = resolve_effective_session_model(c["id"], m or {"model": c.get("model")}, session_overrides)
            ctx_blk = format_session_bars_html(ctx_pct, eff_model, catalog=catalog)
            lines.append(f"› <b>{_html.escape(c['title'])}</b> ({_html.escape(c['project'])}, <code>{_html.escape(c['shortId'])}</code>){extra}{ctx_blk}")
    else:
        lines.append("· No sessions actively generating.")

    if waiting:
        lines.append(f"\n◈ <b>Waiting or scripts ({len(waiting)})</b>")
        for c in waiting[:8]:
            tasks = c.get("activeTasks") or []
            brief = _format_task_brief(tasks[0]) if tasks else str(c.get("activityState") or "waiting")
            stats = []
            if c.get("tps") is not None:
                stats.append(f"{c['tps']} tok/s")
            extra = f" · {' · '.join(stats)}" if stats else ""
            m_w = metrics_map.get(c["id"].lower()) or {}
            eff_model_w = resolve_effective_session_model(c["id"], m_w or {"model": c.get("model")}, session_overrides)
            ctx_blk = format_session_bars_html(c.get("ctxPct"), eff_model_w, catalog=catalog)
            lines.append(
                f"› <b>{_html.escape(c['title'])}</b> ({_html.escape(c['project'])}, <code>{_html.escape(c['shortId'])}</code>){extra}\n"
                f"  ↳ {_html.escape(brief)}{ctx_blk}"
            )

    recent = get_recent_chat_metrics(telemetry_dir, limit=6)
    if recent:
        lines.append("\n<b>Recent metrics</b>")
        for r in recent:
            meta = None
            for cid_low, c_info in title_by_id.items():
                if cid_low.startswith(r["id"].lower()):
                    meta = c_info
                    break
            label = f"<b>{_html.escape(meta['title'][:38])}</b> ({_html.escape(meta['project'])})" if meta else _html.escape(r["model"])
            parts = [f"{label} (<code>{_html.escape(r['id'])}</code>)"]
            if r["tps"] is not None:
                parts.append(f"{r['tps']} tok/s")
            if r["cacheHitPct"] is not None:
                parts.append(f"cache {r['cacheHitPct']}%")
            full_cid = meta["id"] if meta else None
            m_r = metrics_map.get(full_cid.lower()) if full_cid else None
            eff_model_r = resolve_effective_session_model(full_cid, m_r or {"model": r.get("model")}, session_overrides)
            ctx_blk = format_session_bars_html(r.get("ctxPct"), eff_model_r, catalog=catalog)
            lines.append("· " + " · ".join(parts) + ctx_blk)
    return "\n".join(lines)


def _humanize_lock_reasons(reasons: list[str]) -> list[str]:
    parts: list[str] = []
    for r in reasons:
        k, _, cnt = str(r).partition(":")
        n = int(cnt) if cnt.isdigit() else 1
        if k == "running_conversations":
            parts.append(format_count(n, "active turn"))
        elif k == "active_hook_turns":
            parts.append(f"{format_count(n, 'tool turn')} in flight")
        elif k == "compute_children":
            parts.append(format_count(n, "local compute process", "local compute processes"))
        elif k == "background_scripts":
            parts.append(format_count(n, "background script"))
        elif k == "pending_schedule_timers":
            parts.append(format_count(n, "scheduled timer"))
        elif k == "pending_clarifications":
            parts.append(format_count(n, "pending clarification"))
        else:
            parts.append(str(r))
    return parts


def format_runs_html(app_data_dir: Path, plugin_data_dir: Path, live_hubs_fn=None) -> str:
    import html as _html

    sg = read_json_safe(plugin_data_dir / "sleep_guard_status.json") or {}
    running = get_running_conversations(app_data_dir, live_hubs_fn=live_hubs_fn)
    task_info = inspect_active_session_tasks(app_data_dir, plugin_data_dir=plugin_data_dir)
    waiting_tasks = task_info.get("all") or []
    human_reasons = _humanize_lock_reasons(sg.get("reasons") or [])

    if sg.get("preventSleep"):
        because = f" · {', '.join(human_reasons)}" if human_reasons else ""
        lines = [f"▸ <b>Sleep guard active</b>{_html.escape(because)}"]
    else:
        lines = ["· Sleep guard idle · Windows can sleep normally."]

    if running:
        lines.append(f"\n▸ <b>Running ({len(running)})</b>")
        for c in running[:8]:
            lines.append(f"› <b>{_html.escape(c['title'])}</b> ({_html.escape(c['project'])}, <code>{_html.escape(c['shortId'])}</code>)")

    if waiting_tasks:
        lines.append(f"\n◈ <b>Waiting / background ({len(waiting_tasks)})</b>")
        for t in waiting_tasks[:10]:
            lines.append(
                f"› <b>{_html.escape(t['title'])}</b> ({_html.escape(t['project'])}, <code>{_html.escape(t['shortId'])}</code>)\n"
                f"  ↳ {_html.escape(_format_task_brief(t))}"
            )

    cmds = sg.get("computeChildren") or []
    if cmds:
        lines.append(f"\n▸ <b>Local compute ({len(cmds)})</b>")
        for cmd in cmds[:6]:
            lines.append(f"› <code>{_html.escape(str(cmd))}</code>")

    return "\n".join(lines)


def detect_context_events(
    telemetry_dir: Path | None,
    prev_snapshots: dict[str, dict],
    app_data_dir: Path | None = None,
    live_hubs_fn=None,
    high_context_pct: int = 85,
) -> tuple[list[dict], dict[str, dict]]:
    """Detect session compactions (sharp token drops) and high-context warnings."""
    chats = (read_json_safe((telemetry_dir or TELEMETRY_DATA_DIR) / "chat-metrics.json") or {}).get("chats")
    if not isinstance(chats, list):
        return [], prev_snapshots

    events: list[dict] = []
    updated = dict(prev_snapshots)
    for ch in chats[:40]:
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("conversationId") or "").strip().lower()
        cx = ch.get("context") or {}
        used = cx.get("usedTokens")
        max_tok = cx.get("maxTokens")
        frac = cx.get("usedFraction")
        saved_at = int(ch.get("savedAtMs") or 0)
        if not cid or not isinstance(used, (int, float)) or not isinstance(max_tok, (int, float)) or max_tok <= 0:
            continue

        used_i = int(used)
        max_i = int(max_tok)
        frac_f = float(frac) if isinstance(frac, (int, float)) else (used_i / max_i)
        pct = round(frac_f * 100)
        prev = prev_snapshots.get(cid)
        label = cid[:8]

        if prev and isinstance(prev.get("usedTokens"), (int, float)):
            p_used = int(prev["usedTokens"])
            p_pct = round(float(prev.get("usedFraction") or 0) * 100)
            if p_used >= 100_000 and p_pct >= 35 and used_i <= int(p_used * 0.65) and (p_used - used_i) >= 40_000:
                events.append(
                    {
                        "type": "compacted",
                        "cid": cid,
                        "label": label,
                        "prevUsed": p_used,
                        "newUsed": used_i,
                        "prevPct": p_pct,
                        "newPct": pct,
                        "savedAtMs": saved_at,
                    }
                )
        if pct >= high_context_pct and (not prev or round(float(prev.get("usedFraction") or 0) * 100) < high_context_pct):
            events.append(
                {
                    "type": "high_context",
                    "cid": cid,
                    "label": label,
                    "usedTokens": used_i,
                    "maxTokens": max_i,
                    "pct": pct,
                    "model": str(ch.get("model") or "").strip() or None,
                    "savedAtMs": saved_at,
                }
            )

        updated[cid] = {"usedTokens": used_i, "usedFraction": frac_f, "savedAtMs": saved_at}

    if events and app_data_dir:
        title_by_id: dict[str, str] = {}
        for c in get_conversations_snapshot(app_data_dir, telemetry_dir=telemetry_dir, live_hubs_fn=live_hubs_fn, limit=15):
            title_by_id[c["id"].lower()] = f"{c['title']} ({c['project']})" if c.get("project") else c["title"]
        if any(ev["cid"] not in title_by_id for ev in events):
            for cid_low, row in _load_db_conversation_meta(app_data_dir, limit=60).items():
                if cid_low not in title_by_id and row.get("title"):
                    title_by_id[cid_low] = str(row["title"])[:60]
        for ev in events:
            if ev["cid"] in title_by_id:
                ev["label"] = title_by_id[ev["cid"]]

    if len(updated) > 120:
        trimmed = sorted(updated.items(), key=lambda kv: int((kv[1] or {}).get("savedAtMs") or 0))[-120:]
        updated = dict(trimmed)
    return events, updated


def list_active_subagents(app_data_dir: Path, config_dir: Path | None = None, now_ms: int | None = None) -> list[dict]:
    """Return currently running subagent conversations enriched with root title and project."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    raw = _load_running_subagents(app_data_dir)
    if not raw:
        return []
    projects = list_projects(config_dir=config_dir)
    proj_by_id = {p["id"]: p["name"] for p in projects}
    proj_by_id["outside-of-project"] = "general"
    db_meta = _load_db_conversation_meta(app_data_dir, limit=60)
    out: list[dict] = []
    for sub in raw:
        owner = str(sub.get("rootParentId") or sub.get("parentId") or sub["convId"])
        meta = db_meta.get(owner.lower()) or {}
        pid = str(meta.get("projectId") or "outside-of-project")
        out.append(
            {
                "convId": sub["convId"],
                "shortId": sub["convId"][:8],
                "title": sub["title"][:60],
                "rootId": owner[:8],
                "rootTitle": str(meta.get("title") or owner[:8])[:50],
                "project": proj_by_id.get(pid, "general" if pid == "outside-of-project" else pid[:12]),
                "elapsedSec": max(0, int((now - int(sub["startedAtMs"])) / 1000)) if sub.get("startedAtMs") else None,
            }
        )
    return out


def format_subagents_html(app_data_dir: Path, config_dir: Path | None = None, now_ms: int | None = None) -> tuple[str, list[dict]]:
    import html as _html

    subs = list_active_subagents(app_data_dir, config_dir=config_dir, now_ms=now_ms)
    if not subs:
        return pick_variant("subagents_empty", _V_SUBAGENTS_EMPTY), []
    lines = [pick_variant("subagents_open", _V_SUBAGENTS_OPEN, n=len(subs), count_label=format_count(len(subs), "subagent"))]
    for s in subs[:10]:
        el = format_duration_short((s["elapsedSec"] or 0) * 1000) if isinstance(s.get("elapsedSec"), int) else "?"
        lines.append(
            f"• <b>{_html.escape(s['title'])}</b> (<code>{_html.escape(s['shortId'])}</code>, {el})\n"
            f"\u2003\u21b3 parent: {_html.escape(s['rootTitle'])} ({_html.escape(s['project'])}, <code>{_html.escape(s['rootId'])}</code>)"
        )
    return "\n".join(lines), subs


def _compact_cmd_snippet(raw: str, max_len: int = 140) -> str:
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    one = " ; ".join(lines) if lines else str(raw or "").strip()
    one = re.sub(r"\s+", " ", one).strip()
    return (one[: max_len - 1] + "…") if len(one) > max_len else one


def _parse_mcp_arguments(raw_args) -> dict:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _extract_tool_call_summary(tc: dict) -> tuple[str, str]:
    """Return (tool_label, human_readable_target) including unwrapped fastsh/MCP commands."""
    if not isinstance(tc, dict):
        return "", ""
    tname = str(tc.get("name") or "").strip()
    raw_args = tc.get("args")
    if isinstance(raw_args, dict):
        args: dict = raw_args
    else:
        raw_json = tc.get("argumentsJson")
        args = _parse_mcp_arguments(raw_json)
    if tname == "call_mcp_tool":
        srv = str(args.get("ServerName") or "").strip()
        m_tool = str(args.get("ToolName") or "").strip()
        mcp_args = _parse_mcp_arguments(args.get("Arguments"))
        label = f"{srv}:{m_tool}" if srv and m_tool else (srv or m_tool or tname)
        if srv == "fastsh":
            if m_tool == "run_batch" and isinstance(mcp_args.get("cmds"), list) and mcp_args["cmds"]:
                first = mcp_args["cmds"][0]
                first_cmd = first.get("cmd") if isinstance(first, dict) else str(first)
                snip = _compact_cmd_snippet(str(first_cmd or ""), max_len=110)
                return "fastsh", f"fastsh: {len(mcp_args['cmds'])} cmds ({snip})"
            cmd_val = mcp_args.get("cmd") or mcp_args.get("CommandLine") or mcp_args.get("command") or ""
            if cmd_val:
                return "fastsh", f"fastsh: {_compact_cmd_snippet(str(cmd_val))}"
            return "fastsh", label
        arg_val = (
            mcp_args.get("cmd")
            or mcp_args.get("query")
            or mcp_args.get("url")
            or mcp_args.get("path")
            or mcp_args.get("Path")
            or ""
        )
        if arg_val:
            return label, f"{label}: {_compact_cmd_snippet(str(arg_val), max_len=120)}"
        return label, label
    target_arg = args.get("CommandLine") or args.get("cmd") or args.get("Path") or args.get("TargetFile") or ""
    if target_arg:
        return tname, f"{tname}: {_compact_cmd_snippet(str(target_arg), max_len=140)}"
    return tname, tname


def _pick_primary_tool_call(t_calls: list, ignored_tools: set[str]) -> dict | None:
    meta_tools = {"update_steps", "update_focus", "list_resources", "list_plugin_accounts"}
    fallback = None
    for item in t_calls:
        if not isinstance(item, dict):
            continue
        tname = str(item.get("name") or "").strip()
        if not tname or tname in ignored_tools:
            continue
        if tname in meta_tools:
            if fallback is None:
                fallback = item
            continue
        return item
    return fallback


def _read_last_transcript_tool_summary(logs_dir: Path) -> tuple[str, str]:
    target = logs_dir / "transcript.jsonl"
    if not target.exists():
        target = logs_dir / "transcript_full.jsonl"
    if not target.exists():
        return "", ""
    try:
        size = target.stat().st_size
        with target.open("rb") as fh:
            if size > 32_768:
                fh.seek(size - 32_768)
            lines = [ln.strip() for ln in fh.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return "", ""
    ignored = {"update_steps", "update_focus"}
    for raw_line in reversed(lines):
        try:
            obj = json.loads(raw_line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        t_calls = obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else []
        tc = _pick_primary_tool_call(t_calls, ignored)
        if tc:
            return _extract_tool_call_summary(tc)
    return "", ""


def _query_live_step_state(
    cid: str,
    step_idx: int | None,
    hubs: list[dict],
    live_traj_fn=None,
) -> tuple[str, str]:
    """Query live Antigravity trajectory to separate WAITING prompts from RUNNING commands."""
    traj = None
    if callable(live_traj_fn):
        traj = live_traj_fn(cid)
    elif hubs:
        body = json.dumps({"cascadeId": cid}).encode("utf-8")
        for hub in hubs:
            url = f"http://127.0.0.1:{hub['port']}/exa.language_server_pb.LanguageServerService/GetCascadeTrajectory"
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": str(hub["csrf"]),
                },
                method="POST",
            )
            try:
                with _NO_PROXY_OPENER.open(req, timeout=1.5) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("trajectory"), dict):
                        traj = parsed["trajectory"]
                        break
            except Exception:
                continue
    if not isinstance(traj, dict):
        return "", ""
    steps = traj.get("steps") if isinstance(traj.get("steps"), list) else []
    if not steps:
        return "", ""
    target_steps = []
    if isinstance(step_idx, int) and 0 <= step_idx < len(steps):
        target_steps.append(steps[step_idx])
    for st in reversed(steps[-8:]):
        if st not in target_steps:
            target_steps.append(st)
    for st in target_steps:
        if not isinstance(st, dict):
            continue
        st_status = str(st.get("status") or "").upper()
        if st_status == "CORTEX_STEP_STATUS_WAITING":
            tc = ((st.get("metadata") or {}).get("toolCall"))
            _, live_sum = _extract_tool_call_summary(tc) if isinstance(tc, dict) else ("", "")
            return "waiting", live_sum
        if st_status == "CORTEX_STEP_STATUS_RUNNING":
            tc = ((st.get("metadata") or {}).get("toolCall"))
            _, live_sum = _extract_tool_call_summary(tc) if isinstance(tc, dict) else ("", "")
            return "running", live_sum
    if isinstance(step_idx, int) and 0 <= step_idx < len(steps):
        st0 = str((steps[step_idx] or {}).get("status") or "").upper()
        if st0 in ("CORTEX_STEP_STATUS_DONE", "CORTEX_STEP_STATUS_ERROR", "CORTEX_STEP_STATUS_CANCELLED"):
            return "done", ""
    return "", ""


def detect_native_waiting_prompts(
    app_data_dir: Path,
    plugin_data_dir: Path | None = None,
    wait_sec: int = 120,
    now_ms: int | None = None,
    live_hubs_fn=None,
    long_run_sec: int = 300,
    live_traj_fn=None,
) -> list[dict]:
    """Identify RUNNING root sessions waiting on desktop confirmation or actively running long commands."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    running = get_running_conversations(app_data_dir, live_hubs_fn=live_hubs_fn)
    if not running:
        return []
    hubs = resolve_hubs(app_data_dir, live_hubs_fn=live_hubs_fn)
    task_info = inspect_active_session_tasks(app_data_dir, plugin_data_dir=plugin_data_dir, now_ms=now)
    by_conv = task_info.get("byConv") or {}
    ignored_tools = {"ask_question", "schedule", "invoke_subagent"}
    waiting: list[dict] = []

    for c in running:
        cid = c["id"]
        if by_conv.get(cid.lower()):
            continue
        logs_dir = app_data_dir / "brain" / cid / ".system_generated" / "logs"
        target = logs_dir / "transcript.jsonl"
        if not target.exists():
            target = logs_dir / "transcript_full.jsonl"
        if not target.exists():
            continue
        try:
            size = target.stat().st_size
            with target.open("rb") as fh:
                if size > 32_768:
                    fh.seek(size - 32_768)
                lines = [ln.strip() for ln in fh.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            continue
        last_obj = None
        for raw_line in reversed(lines):
            try:
                last_obj = json.loads(raw_line)
                break
            except Exception:
                continue
        if not isinstance(last_obj, dict):
            continue

        step_idx = last_obj.get("step_index")
        status = str(last_obj.get("status") or "").upper()
        t_calls = last_obj.get("tool_calls") if isinstance(last_obj.get("tool_calls"), list) else []
        created_ms = _parse_iso_ms(str(last_obj.get("created_at") or ""))
        if not created_ms:
            try:
                created_ms = int(target.stat().st_mtime * 1000)
            except OSError:
                created_ms = 0
        elapsed_ms = now - created_ms if created_ms > 0 else 0
        if elapsed_ms < max(15, int(wait_sec)) * 1000:
            continue

        kind = "waiting"
        tool_name = ""
        summary = ""
        if status == "WAITING":
            tool_name = str(last_obj.get("type") or "desktop_prompt").lower()
            summary = str(last_obj.get("content") or "Waiting for desktop confirmation")[:200]
        elif last_obj.get("type") == "PLANNER_RESPONSE" and t_calls:
            tc = _pick_primary_tool_call(t_calls, ignored_tools)
            if not tc:
                continue
            tool_name, summary = _extract_tool_call_summary(tc)
            if not tool_name:
                continue
            live_state, live_sum = _query_live_step_state(
                cid,
                int(step_idx) if isinstance(step_idx, int) else None,
                hubs,
                live_traj_fn=live_traj_fn,
            )
            if live_sum and (":" in live_sum or not summary or summary == tool_name):
                summary = live_sum
            if live_state == "done":
                continue
            if live_state == "running":
                if _is_dev_or_watch_command(summary):
                    continue
                if elapsed_ms < max(wait_sec, int(long_run_sec)) * 1000:
                    continue
                kind = "running"
        else:
            continue

        waiting.append(
            {
                "id": cid,
                "shortId": c["shortId"],
                "title": c["title"],
                "project": c["project"],
                "stepIdx": step_idx,
                "kind": kind,
                "toolName": tool_name,
                "summary": summary,
                "elapsedMin": max(1, int(elapsed_ms // 60_000)),
            }
        )
    return waiting


def detect_stalled_running_sessions(
    app_data_dir: Path,
    plugin_data_dir: Path | None = None,
    stale_sec: int = 900,
    now_ms: int | None = None,
    live_hubs_fn=None,
) -> list[dict]:
    """Identify RUNNING root sessions with zero transcript, hook, or subagent/timer activity for >= stale_sec."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    running = get_running_conversations(app_data_dir, live_hubs_fn=live_hubs_fn)
    if not running:
        return []
    sg_state = read_json_safe(plugin_data_dir / "sleep_guard_state.json") if plugin_data_dir else None
    sg_state = sg_state or {}
    active_turns = sg_state.get("activeTurns") or {}
    task_info = inspect_active_session_tasks(app_data_dir, plugin_data_dir=plugin_data_dir, now_ms=now)
    by_conv = task_info.get("byConv") or {}

    stalled: list[dict] = []
    for c in running:
        cid = c["id"]
        if by_conv.get(cid.lower()):
            continue
        hook_ts = int(active_turns.get(cid) or 0)
        if hook_ts and (now - hook_ts) < stale_sec * 1000:
            continue
        logs_dir = app_data_dir / "brain" / cid / ".system_generated" / "logs"
        latest_mtime_ms = 0
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            fp = logs_dir / fname
            if fp.exists():
                try:
                    latest_mtime_ms = max(latest_mtime_ms, int(fp.stat().st_mtime * 1000))
                except OSError:
                    pass
        last_activity_ms = max(latest_mtime_ms, hook_ts)
        if last_activity_ms <= 0 or (now - last_activity_ms) < stale_sec * 1000:
            continue
        last_tool, last_cmd = _read_last_transcript_tool_summary(logs_dir)
        stalled.append(
            {
                "id": cid,
                "shortId": c["shortId"],
                "title": c["title"],
                "project": c["project"],
                "stalledMin": max(1, round((now - last_activity_ms) / 60000)),
                "lastActivityMs": last_activity_ms,
                "lastTool": last_tool,
                "lastCmd": last_cmd,
            }
        )
    return stalled


def get_project_diff_payload(
    app_data_dir: Path,
    project_query: str = "",
    config_dir: Path | None = None,
    mode: str = "diff",
) -> dict:
    """Gather git diff or git status/files for a matching project (or top active/recent project)."""
    projects = list_projects(config_dir=config_dir)
    proj = _match_project(projects, project_query)
    if not proj and not project_query:
        snaps = get_conversations_snapshot(app_data_dir, limit=8, config_dir=config_dir)
        for c in snaps:
            pid = c.get("projectId")
            proj = next((p for p in projects if p["id"] == pid and p.get("folderPath")), None)
            if proj:
                break
        if not proj:
            proj = next((p for p in projects if p.get("folderPath")), None)
    if not proj:
        return {"ok": False, "error": "No matching project with a local folder found."}
    folder = str(proj.get("folderPath") or "")
    if not folder or not Path(folder).is_dir():
        return {"ok": False, "error": f"Project {proj['name']} has no readable local directory."}
    branch = _run_git_ro(folder, ["branch", "--show-current"]) or "(detached)"
    status_short = _run_git_ro(folder, ["status", "-sb"])
    if mode == "files":
        recent_commits = _run_git_ro(folder, ["log", "-n", "5", "--oneline"])
        return {
            "ok": True,
            "project": proj["name"],
            "folder": folder,
            "branch": branch,
            "status": status_short,
            "recentCommits": recent_commits,
            "diff": "",
        }
    stat = _run_git_ro(folder, ["diff", "--stat"])
    diff_txt = _run_git_ro(folder, ["diff", "--no-color"])
    if not diff_txt:
        diff_txt = _run_git_ro(folder, ["diff", "--cached", "--no-color"])
    return {
        "ok": True,
        "project": proj["name"],
        "folder": folder,
        "branch": branch,
        "status": status_short,
        "stat": stat,
        "diff": diff_txt,
    }


def format_git_diff_html(
    app_data_dir: Path,
    project_query: str = "",
    config_dir: Path | None = None,
    mode: str = "diff",
    inline_max_chars: int = 2200,
) -> tuple[str, str, str]:
    """Return (html_text, raw_diff_text, project_name) for /diff or /files."""
    import html as _html

    info = get_project_diff_payload(app_data_dir, project_query=project_query, config_dir=config_dir, mode=mode)
    if not info.get("ok"):
        return _html.escape(str(info.get("error") or "Git status unavailable.")), "", ""
    proj_name = str(info["project"])
    branch_h = _html.escape(str(info["branch"]))
    status_lines = [ln for ln in str(info.get("status") or "").splitlines() if ln.strip()]
    body_lines = status_lines[1:] if len(status_lines) > 1 else []
    if mode == "files":
        lines = [f"<b>{_html.escape(proj_name)}</b> on <code>{branch_h}</code> ({len(body_lines)} changed)"]
        if body_lines:
            lines.append("<pre><code>" + _html.escape("\n".join(body_lines[:25])) + "</code></pre>")
        else:
            lines.append("Working tree is clean.")
        if info.get("recentCommits"):
            lines.append("<b>Recent commits</b>\n<pre><code>" + _html.escape(str(info["recentCommits"])) + "</code></pre>")
        return "\n".join(lines), "", proj_name

    stat = str(info.get("stat") or "").strip()
    diff_txt = str(info.get("diff") or "").strip()
    lines = [f"<b>{_html.escape(proj_name)}</b> diff on <code>{branch_h}</code> ({len(body_lines)} changed)"]
    if stat:
        lines.append("<pre><code>" + _html.escape(stat[:1200]) + "</code></pre>")
    elif body_lines:
        lines.append("<pre><code>" + _html.escape("\n".join(body_lines[:15])) + "</code></pre>")
    else:
        lines.append("Working tree is clean.")
    if diff_txt and len(diff_txt) <= int(inline_max_chars):
        lines.append("<pre><code class=\"language-diff\">" + _html.escape(diff_txt) + "</code></pre>")
    return "\n".join(lines), diff_txt, proj_name
