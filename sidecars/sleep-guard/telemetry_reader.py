#!/usr/bin/env python3
"""Read-only telemetry & account-pool facade re-exporting focused submodules."""

from __future__ import annotations

import concurrent.futures
import json
import re
import time
from pathlib import Path

from quota_telemetry import (
    _FIVE_HOUR_RE,
    _STARTER_TIER_RE,
    _THIRD_PARTY_RE,
    _WEEKLY_RE,
    _backup_rank_key,
    _classify_account_plan,
    _format_plan_tag,
    _group_has_available_bucket,
    _is_3p_group,
    _is_5h_bucket,
    _is_starter_or_free_tier,
    _is_weekly_bucket,
    _project_pool_python_fallback,
    _sanitize_account_item,
    build_model_catalog,
    effort_bar_pct,
    fetch_live_model_catalog,
    format_bar_line,
    format_ctx_line,
    format_eff_line,
    format_quota_bar,
    format_quota_block_html,
    format_quota_inline,
    format_quota_lines,
    format_quota_pool_html,
    format_quota_pool_text,
    format_session_bars_html,
    get_active_account_name,
    get_active_quota_floor,
    get_chat_metrics_map,
    get_live_usage_snapshot,
    get_projected_account_pool,
    get_recent_chat_metrics,
    normalize_effort_token,
    parse_model_effort,
    pick_best_backup_account,
    resolve_effective_session_model,
    resolve_model_selection,
)
from session_detectors import (
    _compact_cmd_snippet,
    _extract_tool_call_summary,
    _format_task_brief,
    _humanize_lock_reasons,
    _load_running_subagents,
    _parse_mcp_arguments,
    _pick_primary_tool_call,
    _query_live_step_state,
    _read_last_transcript_tool_summary,
    _read_transcript_task_states,
    detect_context_events,
    detect_native_waiting_prompts,
    detect_stalled_running_sessions,
    format_chats_metrics_text,
    format_git_diff_html,
    format_runs_html,
    format_subagents_html,
    get_conversation_detail,
    get_conversations_snapshot,
    get_project_diff_payload,
    get_running_conversations,
    inspect_active_session_tasks,
    list_active_subagents,
)
from telemetry_core import (
    AGY_STATS_DIR,
    TELEMETRY_DATA_DIR,
    _CACHE_LOCK,
    _CONVS_CACHE,
    _DEV_SERVER_RE,
    _GIT_QUERY_RE,
    _NO_PROXY_OPENER,
    _POOL_CACHE,
    _WATCH_FLAG_RE,
    _is_dev_or_watch_command,
    _is_internal_cli_session,
    _is_pid_alive,
    _load_db_conversation_meta,
    _match_project,
    _normalize_cmd_for_daemon_match,
    _parse_iso_ms,
    _run_git_ro,
    _strip_html_tags,
    _uri_to_local_path,
    _win_subprocess_kwargs,
    battery_level,
    context_level,
    format_duration_short,
    format_reset_left,
    get_project_git_summary,
    get_projects_dir,
    is_daemon_or_dev_command,
    list_projects,
    quota_level,
    read_json_safe,
    resolve_hubs,
)
from transcript_rag import (
    _MD_FILE_LINK_RE,
    _RAG_STOPWORDS,
    _clean_transcript_user_text,
    _compact_transcript_text,
    _extract_rag_keywords,
    _extract_step_window_snippets,
    _read_last_transcript_turns,
    _read_recent_transcript_turns,
    _resolve_query_target_sessions,
    _snippet_around_keywords,
    format_search_html,
    search_transcripts_rag,
)
from voice_variants import (
    _V_INSPECT_CAPTURED,
    _V_INSPECT_STATE,
    _V_PROJECTS_OPEN,
    _V_SUBAGENTS_EMPTY,
    _V_SUBAGENTS_OPEN,
    _V_TASKS_OPEN,
    _V_TASKS_PROJ_OPEN,
    format_count,
    pick_variant,
)


def build_compact_jules_context(
    app_data_dir: Path,
    plugin_data_dir: Path,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
    query_text: str = "",
    reply_to_meta: dict | None = None,
    deep: bool = False,
) -> dict:
    """Build a compact state snapshot to ground Jules without bloat, hydrating targeted transcript turns and FTS5 hits."""
    sg = read_json_safe(plugin_data_dir / "sleep_guard_status.json") or {}
    sg_state = read_json_safe(plugin_data_dir / "sleep_guard_state.json") or {}
    tg_state = read_json_safe(plugin_data_dir / "telegram_state.json") or {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        f_pool = ex.submit(get_projected_account_pool, telemetry_dir=telemetry_dir)
        f_proj = ex.submit(list_projects, config_dir=config_dir)
        f_tasks = ex.submit(
            inspect_active_session_tasks,
            app_data_dir,
            plugin_data_dir=plugin_data_dir,
            config_dir=config_dir,
        )
        pool = f_pool.result()
        projects = f_proj.result()
        task_info = f_tasks.result()

    all_convs = get_conversations_snapshot(
        app_data_dir,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        limit=8,
        config_dir=config_dir,
        plugin_data_dir=plugin_data_dir,
        task_info=task_info,
    )

    now = int(time.time() * 1000)
    pool_summary = []
    for a in (pool.get("items") or [])[:8]:
        entry = {
            "name": a["name"],
            "active": a["active"],
            "plan": a.get("planLabel") or a.get("tier"),
            "has5h": bool(a.get("has5h", True)),
            "has3p": bool(a.get("has3p")),
            "wk": a.get("pctWeekly"),
            "wkLeft": format_reset_left(a.get("resetWeeklyAtMs"), now),
            "lvl": quota_level(a.get("minPct")),
        }
        if entry["has5h"]:
            entry["5h"] = a.get("pct5h")
            entry["5hLeft"] = format_reset_left(a.get("reset5hAtMs"), now)
        elif a.get("plan") == "starter":
            entry["note"] = "weekly-only free tier (~1 prompt cap)"
        if entry["has3p"] and a.get("pct3pWeekly") is not None:
            entry["3pWk"] = a.get("pct3pWeekly")
        pool_summary.append(entry)
    running_summary = [
        {"id": c["shortId"], "title": c["title"], "project": c["project"], "tps": c["tps"], "ctxPct": c["ctxPct"]}
        for c in all_convs
        if c.get("runState") in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING")
    ][:6]

    recent_convs = [
        {
            "id": c["shortId"],
            "title": c["title"],
            "project": c["project"],
            "state": c.get("activityState") or "idle",
            "tps": c["tps"],
            "ctxPct": c["ctxPct"],
        }
        for c in all_convs[:5]
    ]

    waiting_sessions = [
        {
            "id": t["shortId"],
            "title": t["title"],
            "project": t["project"],
            "kind": t["kind"],
            "secLeft": t.get("secLeft"),
            "elapsedSec": t.get("elapsedSec"),
            "label": str(t.get("label") or "")[:60],
        }
        for t in (task_info.get("all") or [])[:6]
    ]

    req_dir = plugin_data_dir / "tg_requests"
    pending_reqs = []
    if req_dir.exists():
        for p in sorted(req_dir.glob("*.json"))[:5]:
            r = read_json_safe(p)
            if r:
                pending_reqs.append(
                    {
                        "reqId": r.get("reqId"),
                        "project": r.get("project"),
                        "title": r.get("title"),
                        "prompt": str(r.get("questionSummary") or r.get("telegramText") or "")[:180],
                    }
                )

    now = int(time.time() * 1000)
    active_timers = [
        {
            "id": t["shortId"],
            "title": t["title"],
            "project": t["project"],
            "secLeft": t.get("secLeft"),
            "prompt": str(t.get("label") or "")[:70],
        }
        for t in (task_info.get("timers") or [])
    ]

    raw_comps = [c for c in (sg_state.get("pendingCompletions") or {}).values() if isinstance(c, dict)]
    raw_comps.sort(key=lambda c: int(c.get("stoppedAtMs") or 0), reverse=True)
    recent_completions = [
        {
            "id": str(c.get("convId") or "")[:8],
            "title": str(c.get("title") or "")[:60],
            "project": str(c.get("project") or "general"),
            "reason": str(c.get("reason") or "NO_TOOL_CALL"),
            "agoSec": max(0, int((now - int(c.get("stoppedAtMs") or now)) / 1000)),
            "prompt": str(c.get("summary") or "")[:140],
            "response": _compact_transcript_text(c.get("responsePreview") or "")[:480],
        }
        for c in raw_comps[:3]
    ]

    raw_alerts = [a for a in (tg_state.get("recentAlerts") or []) if isinstance(a, dict)]
    recent_alerts = [
        {
            "type": a.get("type"),
            "agoSec": max(0, int((now - int(a.get("ts") or now)) / 1000)),
            "text": _strip_html_tags(a.get("text") or "")[:120],
        }
        for a in raw_alerts[-3:]
    ]

    git_summaries: list[dict] = []
    if deep or not query_text or _GIT_QUERY_RE.search(str(query_text)):
        seen_proj_dirs: set[str] = set()
        proj_by_id = {p["id"]: p for p in projects}
        git_targets: list[tuple[str, str]] = []
        for c in all_convs[:6]:
            p_obj = proj_by_id.get(c.get("projectId") or "")
            folder = str((p_obj or {}).get("folderPath") or "")
            if not folder or folder.lower() in seen_proj_dirs:
                continue
            seen_proj_dirs.add(folder.lower())
            git_targets.append((p_obj["name"], folder))
            if len(git_targets) >= 2:
                break
        if len(git_targets) == 1:
            gs = get_project_git_summary(git_targets[0][1])
            if gs:
                git_summaries.append({"project": git_targets[0][0], **gs})
        elif git_targets:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as gex:
                futs = [(nm, gex.submit(get_project_git_summary, fld)) for nm, fld in git_targets]
                for nm, fut in futs:
                    gs = fut.result()
                    if gs:
                        git_summaries.append({"project": nm, **gs})

    ctx_out = {
        "userIdleMin": round((sg.get("userIdleSeconds") or 0) / 60.0, 1) if isinstance(sg.get("userIdleSeconds"), (int, float)) else None,
        "power": "AC" if sg.get("acOnline") else f"Battery {sg.get('batteryPercent')}%",
        "sleepGuard": bool(sg.get("preventSleep")),
        "guardReasons": sg.get("reasons") or [],
        "computeProcesses": (sg.get("computeChildren") or [])[:4],
        "pendingTimers": active_timers[:4],
        "waitingSessions": waiting_sessions,
        "projects": [p["name"] for p in projects[:12]],
        "gitSummary": git_summaries,
        "accountCount": len(pool_summary),
        "activeAccount": pool.get("activeAccount"),
        "accounts": pool_summary,
        "running": running_summary,
        "recentConversations": recent_convs,
        "recentCompletions": recent_completions,
        "recentAlerts": recent_alerts,
        "pendingClarifications": pending_reqs,
    }
    for _opt_k in ("guardReasons", "computeProcesses", "pendingTimers", "waitingSessions", "recentAlerts", "pendingClarifications"):
        if not ctx_out.get(_opt_k):
            ctx_out.pop(_opt_k, None)

    if query_text or reply_to_meta:
        target_conv, proj_filter = _resolve_query_target_sessions(app_data_dir, query_text, reply_to_meta, all_convs, projects)
        excluded_ids: set[str] = set()
        if target_conv and target_conv.get("id"):
            deep_req = bool(
                deep
                or (reply_to_meta and reply_to_meta.get("convId"))
                or re.search(r"\b(?:explain|message|messages|history|detail|details|recap|summarize|transcript|turns?|did|happened)\b", str(query_text or ""), re.IGNORECASE)
            )
            turns = _read_recent_transcript_turns(
                app_data_dir,
                str(target_conv["id"]),
                max_turns=10 if deep else (6 if deep_req else 3),
                max_response_chars=1600 if deep else (1400 if deep_req else 1100),
                latest_response_chars=4000 if (deep or deep_req) else 2400,
                max_total_chars=8500 if deep else (6200 if deep_req else 3200),
            )
            if turns:
                excluded_ids.add(str(target_conv["id"]).lower())
                ctx_out["focusedTranscript"] = {
                    "id": str(target_conv.get("shortId") or str(target_conv["id"])[:8]),
                    "convId": str(target_conv["id"]),
                    "title": str(target_conv.get("title") or "")[:70],
                    "project": str(target_conv.get("project") or "general"),
                    "turns": turns,
                }
        rag_hits = search_transcripts_rag(
            app_data_dir,
            query_text,
            project_filter=proj_filter,
            config_dir=config_dir,
            limit=3,
            exclude_conv_ids=excluded_ids,
        )
        if rag_hits:
            ctx_out["transcriptHits"] = rag_hits

    return ctx_out


def format_projects_html(
    app_data_dir: Path,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
    plugin_data_dir: Path | None = None,
) -> str:
    import html as _html

    projects = list_projects(config_dir=config_dir)
    convs = get_conversations_snapshot(
        app_data_dir,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        limit=40,
        config_dir=config_dir,
        plugin_data_dir=plugin_data_dir,
    )
    counts_by_pid: dict[str, dict[str, int]] = {}
    for c in convs:
        pid = str(c.get("projectId") or "outside-of-project")
        bucket = counts_by_pid.setdefault(pid, {"running": 0, "waiting": 0, "total": 0})
        bucket["total"] += 1
        act = c.get("activityState") or "idle"
        if act in ("running", "cancelling"):
            bucket["running"] += 1
        elif act in ("waiting", "script"):
            bucket["waiting"] += 1

    if not projects:
        return "No user projects are registered in <code>~/.gemini/config/projects</code> yet."

    lines = [pick_variant("projects_open", _V_PROJECTS_OPEN, n=len(projects))]
    for p in projects[:20]:
        st = counts_by_pid.get(p["id"], {"running": 0, "waiting": 0, "total": 0})
        status_bits = []
        if st["running"]:
            status_bits.append(f"{st['running']} running")
        if st["waiting"]:
            status_bits.append(f"{st['waiting']} wait/bg")
        badge = f" · {', '.join(status_bits)}" if status_bits else ""
        rec = f" ({st['total']} recent)" if st["total"] else ""
        folder = Path(p["folderPath"]).name if p.get("folderPath") else ""
        loc = f" · <code>{_html.escape(folder)}</code>" if folder and folder.lower() != p["name"].lower() else ""
        lines.append(f"• <b>{_html.escape(p['name'])}</b>{loc}{badge}{rec}")
    lines.append("\nTry <code>/tasks &lt;project&gt;</code> or <code>/new &lt;project&gt; &lt;prompt&gt;</code>.")
    return "\n".join(lines)


def format_tasks_html(
    app_data_dir: Path,
    project_query: str = "",
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
    plugin_data_dir: Path | None = None,
    session_overrides: dict | None = None,
) -> str:
    import html as _html

    projects = list_projects(config_dir=config_dir)
    q = str(project_query or "").strip().lower()
    matched_proj = None
    if q:
        matched_proj = next(
            (p for p in projects if p["name"].lower() == q or p["id"].lower().startswith(q) or q in p["name"].lower()),
            None,
        )
    convs = get_conversations_snapshot(
        app_data_dir,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        project_id=matched_proj["id"] if matched_proj else None,
        limit=25,
        config_dir=config_dir,
        plugin_data_dir=plugin_data_dir,
    )
    if q and not matched_proj:
        convs = [c for c in convs if q in c["project"].lower() or q in c["title"].lower()]

    header = (
        pick_variant("tasks_proj_open", _V_TASKS_PROJ_OPEN, proj=_html.escape(matched_proj["name"]))
        if matched_proj
        else pick_variant("tasks_open", _V_TASKS_OPEN)
    )
    if not convs:
        empty_ctx = f" in <b>{_html.escape(matched_proj['name'])}</b>" if matched_proj else ""
        return f"No matching tasks found{empty_ctx}."

    catalog = fetch_live_model_catalog(app_data_dir, live_hubs_fn=live_hubs_fn)
    lines = [header]
    for c in convs[:10]:
        act = str(c.get("activityState") or "idle")
        tasks = c.get("activeTasks") or []
        if act in ("running", "cancelling"):
            glyph = "▸"
            dot_tag = "running"
        elif act == "script":
            glyph = "▸"
            dot_tag = "script"
        elif act == "waiting":
            glyph = "◈"
            first_t = tasks[0] if tasks else {}
            if first_t.get("kind") == "timer" and isinstance(first_t.get("secLeft"), (int, float)):
                dot_tag = f"waiting {format_duration_short(first_t['secLeft'] * 1000)}"
            else:
                dot_tag = "waiting"
        else:
            glyph = "·"
            dot_tag = "idle"
        flags = []
        if c.get("pinned"):
            flags.append("★")
        if c.get("tps") is not None:
            flags.append(f"{c['tps']} tok/s")
        meta = f" · {' · '.join(flags)}" if flags else ""
        task_note = f"\n  ↳ {_html.escape(_format_task_brief(tasks[0]))}" if tasks else ""
        eff_model = resolve_effective_session_model(
            c.get("id"),
            {"model": c.get("model"), "savedAtMs": c.get("modelSavedAtMs") or 0} if c.get("model") else None,
            session_overrides,
        )
        ctx_blk = format_session_bars_html(c.get("ctxPct"), eff_model, catalog=catalog)
        lines.append(
            f"{glyph} <b>{_html.escape(c['title'][:50])}</b> ({_html.escape(c['project'])}, <code>{_html.escape(c['shortId'])}</code>) · {_html.escape(dot_tag)}{meta}{task_note}{ctx_blk}"
        )
    lines.append("\n<code>/inspect &lt;id&gt;</code> · <code>/send &lt;id&gt; &lt;msg&gt;</code>")
    return "\n".join(lines)


def _render_inspect_body_html(
    title: str,
    project: str,
    short_id: str,
    status_desc: str,
    tps: float | int | None = None,
    cache_hit_pct: float | int | None = None,
    ctx_pct: float | int | None = None,
    last_prompt: str = "",
    full_output: str = "",
    summary: str = "",
    tasks: list[dict] | None = None,
    md_to_html_fn=None,
    model: str | None = None,
    catalog: dict | None = None,
) -> str:
    import html as _html

    lines = [
        f"<b>{_html.escape(str(title or short_id))}</b> ({_html.escape(str(project or 'general'))}, <code>{_html.escape(str(short_id))}</code>) {status_desc}.",
    ]
    for t in (tasks or [])[:3]:
        lines.append(f"• Active: {_html.escape(_format_task_brief(t))}")
    metrics = []
    if tps is not None:
        metrics.append(f"<code>{tps} tok/s</code>")
    if cache_hit_pct is not None:
        metrics.append(f"<code>cache {cache_hit_pct}%</code>")
    if metrics:
        lines.append(f"• Metrics: {' · '.join(metrics)}")
    bars_html = format_session_bars_html(ctx_pct, model, catalog=catalog, prefix="")
    if bars_html:
        lines.append(bars_html)
    if last_prompt:
        lines.append(f"• Prompt: {_html.escape(str(last_prompt)[:300])}")
    if full_output:
        body_html = md_to_html_fn(full_output) if callable(md_to_html_fn) else _html.escape(full_output)
        lines.append(f"\n{body_html}")
    elif summary:
        lines.append(f"• Summary: {_html.escape(str(summary)[:300])}")
    return "\n".join(lines)


def format_inspect_snapshot_html(
    snap: dict,
    md_to_html_fn=None,
    live_note: str = "",
    session_overrides: dict | None = None,
    catalog: dict | None = None,
) -> str:
    """Render Full Output from the captured completion turn rather than overwriting with a newer running turn."""
    status = pick_variant("inspect_captured", _V_INSPECT_CAPTURED)
    if live_note:
        status = f"{status} ({live_note})"
    eff_model = resolve_effective_session_model(
        snap.get("convId"),
        {"model": snap.get("model"), "savedAtMs": snap.get("ts") or 0} if snap.get("model") else None,
        session_overrides,
    )
    return _render_inspect_body_html(
        title=str(snap.get("title") or snap.get("shortId") or "session"),
        project=str(snap.get("project") or "general"),
        short_id=str(snap.get("shortId") or str(snap.get("convId") or "")[:8]),
        status_desc=status,
        tps=snap.get("tps"),
        cache_hit_pct=snap.get("cacheHitPct"),
        ctx_pct=snap.get("ctxPct"),
        last_prompt=str(snap.get("prompt") or ""),
        full_output=str(snap.get("fullOutput") or ""),
        md_to_html_fn=md_to_html_fn,
        model=eff_model,
        catalog=catalog,
    )


def format_inspect_html(
    app_data_dir: Path,
    conv_query: str,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
    md_to_html_fn=None,
    plugin_data_dir: Path | None = None,
    session_overrides: dict | None = None,
) -> str:
    import html as _html

    detail = get_conversation_detail(
        app_data_dir,
        conv_query,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        config_dir=config_dir,
    )
    if not detail:
        return f"I couldn't find a session matching <code>{_html.escape(str(conv_query or ''))}</code>. Run <code>/tasks</code> to see recent IDs."

    tasks = detail.get("activeTasks") or inspect_active_session_tasks(
        app_data_dir, plugin_data_dir=plugin_data_dir, config_dir=config_dir
    )["byConv"].get(detail["id"].lower(), [])
    act = str(detail.get("activityState") or "")
    rs = str(detail.get("runState") or "RUN_STATE_IDLE")
    if rs == "RUN_STATE_RUNNING":
        state_key = "running"
    elif rs == "RUN_STATE_CANCELLING":
        state_key = "cancelling"
    elif act == "script":
        state_key = "script"
    elif act == "waiting" or tasks:
        state_key = "waiting"
    else:
        state_key = "idle"
    state_desc = pick_variant(f"inspect_state_{state_key}", _V_INSPECT_STATE[state_key])

    catalog = fetch_live_model_catalog(app_data_dir, live_hubs_fn=live_hubs_fn)
    eff_model = resolve_effective_session_model(
        detail["id"],
        {"model": detail.get("model"), "savedAtMs": detail.get("modelSavedAtMs") or 0} if detail.get("model") else None,
        session_overrides,
    )
    return _render_inspect_body_html(
        title=detail["title"],
        project=detail["project"],
        short_id=detail["shortId"],
        status_desc=state_desc,
        tps=detail.get("tps"),
        cache_hit_pct=detail.get("cacheHitPct"),
        ctx_pct=detail.get("ctxPct"),
        last_prompt=detail.get("lastUserInput") or "",
        full_output=detail.get("lastResponse") or "",
        summary=detail.get("summary") or "",
        tasks=tasks,
        md_to_html_fn=md_to_html_fn,
        model=eff_model,
        catalog=catalog,
    )

def run_self_test() -> int:
    from tests.test_telemetry import run_self_test as _run_tests

    return _run_tests()


if __name__ == "__main__":
    raise SystemExit(run_self_test())
