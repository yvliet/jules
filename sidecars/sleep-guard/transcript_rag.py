#!/usr/bin/env python3
"""Transcript turn parsing, FTS5 BM25 RAG search, and target session resolution."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from telemetry_core import (
    _is_internal_cli_session,
    _load_db_conversation_meta,
    list_projects,
)


def _clean_transcript_user_text(content: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", content)
    cleaned = m.group(1).strip() if m else content
    cleaned = re.sub(r"\s*Sent through Jules(?:@\[[^\]]*\])?\s*$", "", cleaned).strip()
    return re.sub(r"\s+", " ", cleaned)


def _read_last_transcript_turns(app_data_dir: Path, conv_id: str, max_response_chars: int = 16000) -> tuple[str, str]:
    logs_dir = app_data_dir / "brain" / conv_id / ".system_generated" / "logs"
    target = logs_dir / "transcript_full.jsonl"
    if not target.exists():
        target = logs_dir / "transcript.jsonl"
    if not target.exists():
        return "", ""
    last_user = ""
    resp_parts: list[str] = []
    try:
        size = target.stat().st_size
        with target.open("rb") as fh:
            if size > 262144:
                fh.seek(size - 262144)
            chunk = fh.read().decode("utf-8", errors="replace")
        for raw_line in reversed(chunk.splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            t = obj.get("type")
            content = str(obj.get("content") or "").strip()
            if not content:
                continue
            if t == "PLANNER_RESPONSE":
                resp_parts.append(content)
            elif t == "USER_INPUT":
                last_user = _clean_transcript_user_text(content)[:400]
                if last_user:
                    break
    except Exception:
        pass
    if not resp_parts:
        return last_user, ""
    resp_parts.reverse()
    joined = "\n\n".join(resp_parts)
    last_resp = joined[:max_response_chars] if max_response_chars > 0 else joined
    return last_user, last_resp


_MD_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file:///[^)]+\)")


def _compact_transcript_text(text: str) -> str:
    """Shorten verbose file:/// markdown links while keeping readable labels and structure."""
    s = _MD_FILE_LINK_RE.sub(r"`\1`", str(text or ""))
    return re.sub(r"[ \t]+\n", "\n", s).strip()


def _read_recent_transcript_turns(
    app_data_dir: Path,
    conv_id: str,
    max_turns: int = 6,
    max_user_chars: int = 320,
    max_response_chars: int = 1400,
    latest_response_chars: int | None = None,
    max_total_chars: int = 5600,
    max_tail_bytes: int = 524288,
) -> list[dict]:
    """Return the latest non-empty USER_INPUT / PLANNER_RESPONSE turns in chronological order."""
    logs_dir = app_data_dir / "brain" / conv_id / ".system_generated" / "logs"
    target = logs_dir / "transcript_full.jsonl"
    if not target.exists():
        target = logs_dir / "transcript.jsonl"
    if not target.exists():
        return []
    raw_entries: list[tuple[str, int | None, str]] = []
    try:
        size = target.stat().st_size
        with target.open("rb") as fh:
            if size > max_tail_bytes:
                fh.seek(size - max_tail_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
        if size > max_tail_bytes and "\n" in chunk:
            chunk = chunk.split("\n", 1)[1]
        for raw_line in chunk.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            t = obj.get("type")
            content = str(obj.get("content") or "").strip()
            if not content:
                continue
            step = obj.get("step_index")
            if t == "USER_INPUT":
                cleaned = _clean_transcript_user_text(content)[:max_user_chars]
                if cleaned:
                    raw_entries.append(("user", step, cleaned))
            elif t == "PLANNER_RESPONSE":
                compact = _compact_transcript_text(content)
                if not compact:
                    continue
                # Collapse short intermediate status updates when consecutive assistant steps occur.
                if raw_entries and raw_entries[-1][0] == "assistant" and len(raw_entries[-1][2]) < 240:
                    raw_entries[-1] = ("assistant", step, compact)
                else:
                    raw_entries.append(("assistant", step, compact))
    except Exception:
        return []

    last_asst_idx = max((i for i, (role, _, _) in enumerate(raw_entries) if role == "assistant"), default=-1)
    entries: list[dict] = []
    for idx, (role, step, body) in enumerate(raw_entries):
        if role == "assistant":
            cap = latest_response_chars if (idx == last_asst_idx and latest_response_chars) else max_response_chars
            text = body[:cap] if cap and cap > 0 else body
        else:
            text = body
        entries.append({"role": role, "step": step, "text": text})

    recent = entries[-max_turns:] if max_turns > 0 else entries
    # Trim oldest turns if total character budget is exceeded, always keeping the newest turns.
    kept: list[dict] = []
    used = 0
    for item in reversed(recent):
        sz = len(item["text"])
        if kept and used + sz > max_total_chars:
            break
        kept.append(item)
        used += sz
    kept.reverse()
    return kept


_RAG_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "been", "but", "by", "can", "chat", "chats",
        "check", "conversation", "conversations", "could", "did", "do", "does", "done", "explain",
        "find", "for", "from", "get", "give", "had", "has", "have", "here", "hey", "how", "i",
        "in", "into", "is", "it", "its", "jules", "last", "latest", "list", "look", "me",
        "message", "messages", "my", "near", "new", "not", "now", "of", "on", "or", "our",
        "past", "please", "prev", "previous", "proj", "project", "projects", "recent", "recap",
        "reply", "right", "run", "running", "search", "see", "session", "sessions", "show",
        "status", "summarize", "summary", "tell", "that", "the", "their", "them", "then",
        "there", "these", "they", "this", "those", "to", "turn", "turns", "up", "update",
        "was", "we", "were", "what", "whats", "when", "where", "which", "who", "why", "will",
        "with", "would", "you", "your",
    }
)


def _extract_rag_keywords(query_text: str, extra_skip: set[str] | None = None) -> list[str]:
    skip = _RAG_STOPWORDS | {s.lower() for s in (extra_skip or set())}
    raw_tokens = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,40}", str(query_text or ""))
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_tokens:
        tok = raw.strip("._-").replace('"', "")
        low = tok.lower()
        if len(low) < 2 or low in skip or low in seen:
            continue
        # Ignore bare 8-char hex session IDs as topic keywords when resolving session lookups.
        if re.fullmatch(r"[0-9a-f]{7,36}", low):
            continue
        seen.add(low)
        out.append(tok)
        if len(out) >= 6:
            break
    return out


def _snippet_around_keywords(text: str, keywords: list[str], max_chars: int = 280) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean
    low = clean.lower()
    best_idx = -1
    for kw in keywords:
        idx = low.find(kw.lower())
        if idx >= 0 and (best_idx < 0 or idx < best_idx):
            best_idx = idx
    if best_idx < 0:
        return clean[:max_chars].rstrip() + "..."
    start = max(0, best_idx - max_chars // 3)
    end = min(len(clean), start + max_chars)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end].strip()}{suffix}"


def _extract_step_window_snippets(
    app_data_dir: Path,
    conv_id: str,
    keywords: list[str],
    step_start: int | None = None,
    step_end: int | None = None,
    max_snippets: int = 2,
) -> list[str]:
    logs_dir = app_data_dir / "brain" / conv_id / ".system_generated" / "logs"
    target = logs_dir / "transcript_full.jsonl"
    if not target.exists():
        target = logs_dir / "transcript.jsonl"
    if not target.exists():
        return []
    kw_low = [k.lower() for k in keywords if k]
    hits: list[tuple[int, str]] = []
    try:
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                t = obj.get("type")
                if t not in ("USER_INPUT", "PLANNER_RESPONSE"):
                    continue
                step = obj.get("step_index")
                if isinstance(step_start, int) and isinstance(step_end, int) and isinstance(step, int):
                    if step < step_start - 2 or step > step_end + 2:
                        continue
                content = str(obj.get("content") or "").strip()
                if not content:
                    continue
                text = _clean_transcript_user_text(content) if t == "USER_INPUT" else content
                low = text.lower()
                score = sum(1 for k in kw_low if k in low)
                if score > 0:
                    role = "user" if t == "USER_INPUT" else "assistant"
                    hits.append((score, f"[{role}] {_snippet_around_keywords(text, keywords, max_chars=260)}"))
    except Exception:
        return []
    hits.sort(key=lambda item: item[0], reverse=True)
    return [txt for _, txt in hits[:max_snippets]]


def search_transcripts_rag(
    app_data_dir: Path,
    query_text: str,
    project_filter: str = "",
    config_dir: Path | None = None,
    limit: int = 3,
    exclude_conv_ids: set[str] | None = None,
) -> list[dict]:
    """Search past conversation transcripts via Antigravity's SQLite FTS5 index + transcript excerpts."""
    db_path = app_data_dir / "conversation_summaries.db"
    if not db_path.exists():
        return []
    extra_skip = set(re.findall(r"[a-zA-Z0-9_-]{2,}", project_filter.lower())) if project_filter else set()
    keywords = _extract_rag_keywords(query_text, extra_skip=extra_skip)
    if not keywords:
        return []

    fts_expr = " OR ".join(f'"{tok}"' for tok in keywords)
    proj_names = {p["id"]: p["name"] for p in list_projects(config_dir=config_dir)}
    excluded = {c.lower() for c in (exclude_conv_ids or set()) if c}
    proj_q = str(project_filter or "").strip().lower()

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
    except Exception:
        return []
    try:
        has_fts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations_fts'"
        ).fetchone()
        if not has_fts:
            return []
        rows = conn.execute(
            """
            SELECT f.conversation_id,
                   COALESCE(NULLIF(cs.title, ''), f.title, ''),
                   COALESCE(NULLIF(cs.project_id, ''), f.project, ''),
                   COALESCE(cs.workspace_uris, ''),
                   f.chunk_first_step,
                   f.chunk_last_step,
                   bm25(conversations_fts) AS rank_score,
                   f.user_body,
                   f.agent_body
            FROM conversations_fts f
            LEFT JOIN conversation_summaries cs ON cs.conversation_id = f.conversation_id
            WHERE conversations_fts MATCH ?
            ORDER BY rank_score ASC, cs.last_modified_time DESC
            LIMIT 24
            """,
            (fts_expr,),
        ).fetchall()
    except Exception:
        return []
    finally:
        conn.close()

    results: list[dict] = []
    seen_cids: set[str] = set()
    for cid, title, pid, ws_uris, s_first, s_last, _score, u_body, a_body in rows:
        cid_str = str(cid or "").strip()
        cid_low = cid_str.lower()
        if not cid_str or cid_low in seen_cids or cid_low in excluded:
            continue
        if _is_internal_cli_session(str(pid or ""), str(title or ""), str(ws_uris or "")):
            continue
        p_label = proj_names.get(str(pid or ""), "") or (
            "general" if str(pid or "") in ("", "outside-of-project", "default-cli-project") else str(pid)
        )
        if proj_q and proj_q not in p_label.lower() and proj_q not in str(pid or "").lower():
            continue
        seen_cids.add(cid_low)
        snippets = _extract_step_window_snippets(
            app_data_dir,
            cid_str,
            keywords,
            step_start=int(s_first) if isinstance(s_first, int) else None,
            step_end=int(s_last) if isinstance(s_last, int) else None,
            max_snippets=2,
        )
        if not snippets:
            for label, body in (("user", u_body), ("assistant", a_body)):
                if body and any(k.lower() in str(body).lower() for k in keywords):
                    snippets.append(f"[{label}] {_snippet_around_keywords(str(body), keywords, max_chars=260)}")
        results.append(
            {
                "id": cid_str[:8],
                "convId": cid_str,
                "title": str(title or cid_str[:8])[:70],
                "project": p_label,
                "steps": f"{s_first}..{s_last}" if isinstance(s_first, int) and isinstance(s_last, int) else "",
                "snippets": snippets[:2],
            }
        )
        if len(results) >= limit:
            break
    return results


def format_search_html(
    app_data_dir: Path,
    query_text: str,
    config_dir: Path | None = None,
    limit: int = 5,
) -> str:
    import html as _html

    q = str(query_text or "").strip()
    if not q:
        return "Usage: <code>/search &lt;keywords&gt;</code>"
    hits = search_transcripts_rag(app_data_dir, q, config_dir=config_dir, limit=limit)
    if not hits:
        return f"No transcript matches found for <code>{_html.escape(q[:80])}</code>."
    lines = [f"Transcript matches for <code>{_html.escape(q[:80])}</code>:"]
    for h in hits:
        head = f"• <b>{_html.escape(h['title'][:55])}</b> ({_html.escape(h['project'])}, <code>{_html.escape(h['id'])}</code>)"
        lines.append(head)
        for snip in h.get("snippets") or []:
            lines.append(f"\u2003\u21b3 {_html.escape(snip[:220])}")
    lines.append("\nInspect a chat with <code>/inspect &lt;id&gt;</code> or follow up with <code>/send &lt;id&gt; &lt;msg&gt;</code>.")
    return "\n".join(lines)


def _resolve_query_target_sessions(
    app_data_dir: Path,
    query_text: str,
    reply_to_meta: dict | None,
    all_convs: list[dict],
    projects: list[dict],
) -> tuple[dict | None, str]:
    """Identify the primary conversation and optional project filter referenced by a user query."""
    q = str(query_text or "").strip()
    q_low = q.lower()
    proj_filter = ""

    if isinstance(reply_to_meta, dict):
        rcid = str(reply_to_meta.get("convId") or "").strip().lower()
        if rcid:
            match = next((c for c in all_convs if c["id"].lower() == rcid or c["id"].lower().startswith(rcid)), None)
            if not match:
                match = {
                    "id": str(reply_to_meta["convId"]),
                    "shortId": str(reply_to_meta.get("shortId") or rcid[:8]),
                    "title": str(reply_to_meta.get("title") or rcid[:8]),
                    "project": str(reply_to_meta.get("project") or "general"),
                    "projectId": str(reply_to_meta.get("projectId") or ""),
                }
            return match, str(match.get("project") or "")
        if reply_to_meta.get("project"):
            proj_filter = str(reply_to_meta["project"])

    db_meta: dict[str, dict] | None = None
    for tok in re.findall(r"\b([0-9a-f]{6,36})\b", q_low):
        m = next((c for c in all_convs if c["id"].lower() == tok or c["id"].lower().startswith(tok)), None)
        if m:
            return m, str(m.get("project") or "")
        if db_meta is None:
            db_meta = _load_db_conversation_meta(app_data_dir, limit=120)
        for cid_low, row in db_meta.items():
            if cid_low == tok or cid_low.startswith(tok):
                return (
                    {
                        "id": row["id"],
                        "shortId": row["id"][:8],
                        "title": row["title"] or row["id"][:8],
                        "project": row["projectId"] or "general",
                        "projectId": row["projectId"] or "",
                    },
                    "",
                )

    for p in projects:
        names = [p["name"].lower()]
        if p.get("folderPath"):
            names.append(Path(p["folderPath"]).name.lower())
        if any(nm and len(nm) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(nm)}(?![a-z0-9])", q_low) for nm in names):
            proj_filter = p["name"]
            m = next((c for c in all_convs if c.get("projectId") == p["id"] or c.get("project", "").lower() == p["name"].lower()), None)
            if m:
                return m, proj_filter
            if db_meta is None:
                db_meta = _load_db_conversation_meta(app_data_dir, limit=120)
            folder_uri_hint = str(Path(p["folderPath"]).name).lower() if p.get("folderPath") else ""
            for row in db_meta.values():
                ws = str(row.get("workspaceUris") or "").lower()
                if row.get("projectId") == p["id"] or (folder_uri_hint and folder_uri_hint in ws):
                    return (
                        {
                            "id": row["id"],
                            "shortId": row["id"][:8],
                            "title": row["title"] or row["id"][:8],
                            "project": p["name"],
                            "projectId": p["id"],
                        },
                        proj_filter,
                    )
            break

    q_words = [w for w in re.findall(r"[a-z0-9]{3,}", q_low) if w not in _RAG_STOPWORDS]
    if q_words:
        best_c = None
        best_hits = 0
        for c in all_convs:
            hay = f"{c.get('title', '')} {c.get('project', '')} {c.get('summary', '')}".lower()
            hits = sum(1 for w in q_words if w in hay)
            if hits > best_hits:
                best_hits = hits
                best_c = c
        if best_c and best_hits >= min(2, len(q_words)):
            return best_c, str(best_c.get("project") or proj_filter)
        if db_meta is None:
            db_meta = _load_db_conversation_meta(app_data_dir, limit=120)
        best_row = None
        best_db_hits = 0
        for row in db_meta.values():
            hay = f"{row.get('title', '')} {row.get('workspaceUris', '')}".lower()
            hits = sum(1 for w in q_words if w in hay)
            if hits > best_db_hits:
                best_db_hits = hits
                best_row = row
        if best_row and best_db_hits >= min(2, len(q_words)):
            return (
                {
                    "id": best_row["id"],
                    "shortId": best_row["id"][:8],
                    "title": best_row["title"] or best_row["id"][:8],
                    "project": best_row.get("projectId") or "general",
                    "projectId": best_row.get("projectId") or "",
                },
                proj_filter,
            )

    if re.search(r"\b(?:last|latest|recent|previous|that)\s+(?:chat|session|conversation|thread|run|messages?|turns?)\b|\b(?:latest|recent|last)\s+messages?\b", q_low):
        if all_convs:
            return all_convs[0], proj_filter

    return None, proj_filter
