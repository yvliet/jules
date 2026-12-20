#!/usr/bin/env python3
"""Antigravity Connect-RPC client, /skill chips, inline media uploads, and intent routing."""

from __future__ import annotations

import base64
import glob
import html
import json
import mimetypes
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import telemetry_reader
from tg_state import (
    _SLASH_CACHE_LOCK,
    _set_last_active_session,
    _set_session_model_override,
)
from tg_transport import _NO_PROXY_OPENER
from voice_variants import (
    _V_ACTION_ANNOTATE,
    _V_ACTION_CANCEL,
    _V_ACTION_NEW,
    _V_ACTION_RENAME,
    _V_ACTION_SEND,
    _pick_variant,
)


_ACTION_TAG_RE = re.compile(r"\[\[ACTION:(\{[\s\S]*?\})\]\]\s*$")


_ACTIONS_BATCH_RE = re.compile(r"\[\[ACTIONS:(\[[\s\S]*?\])\]\]\s*$")


_LOOKUP_TAG_RE = re.compile(r"\[\[LOOKUP:(\{[\s\S]*?\})\]\]\s*$")


_VALID_ACTION_TYPES = (
    "new", "send", "cancel", "archive", "unarchive", "pin", "unpin", "rename",
    "sleep_guard", "mute", "unmute", "bedtime", "set_pref", "apply_preset",
    "focus", "remind", "remember", "forget", "reset_prefs",
)


_INQUIRY_RE = re.compile(
    r"^(?:what(?:'s|s|\s+is|\s+are|\s+did|\s+stopped)?|why|how|which|who|when|where|status|check|show|list|explain|summarize|recap|tell|search|find)\b",
    re.IGNORECASE,
)


_ACTION_VERB_PATTERN = (
    r"(?:send|tell|ask|reply|respond|forward|pass(?:\s+along)?|message|msg|nudge|ping|"
    r"start|run|launch|continue|resume|make|create|open|fork|pin|unpin|rename|"
    r"keep|stay|let|allow|hold|mute|unmute|pause|silence|focus|unfocus|remember|forget|remind|set|change|lower|raise|switch|apply)"
)


_EXPLICIT_ACTION_RE = re.compile(
    rf"^(?:yes|yep|yeah|ok|okay|sure|do\s+it|go\s+ahead|{_ACTION_VERB_PATTERN})\b"
    rf"|^(?:can|could|would|will)\s+you\s+(?:please\s+|just\s+)?{_ACTION_VERB_PATTERN}\b"
    rf"|^(?:please|pls|just|actually|now|go(?:\s+ahead)?(?:\s+and)?)\s+{_ACTION_VERB_PATTERN}\b",
    re.IGNORECASE,
)


_ACTION_PREFIX_STRIP_RE = re.compile(
    r"^(?:(?:yo+|hey+|hi+|hello+|sup)[,\s]+(?:@?jules\b[,\s:]*)?"
    r"|@?jules\b[,\s:]+"
    r"|(?:ok|okay|alright|so|actually|now|just|please|pls|go\s+ahead(?:\s+and)?)[,\s]+)",
    re.IGNORECASE,
)


_INLINE_DIRECTIVE_RE = re.compile(
    rf"(?:^|[.!?\n,]\s*)(?:just|please|pls|go\s+ahead(?:\s+and)?)\s+{_ACTION_VERB_PATTERN}\b",
    re.IGNORECASE,
)


_JULES_ADDRESS_RE = re.compile(
    r"^(?:(?:yo+|hey+|hi+|hello+|sup|ok|okay|alright|btw|so|wait|uh|um)[,\s]+)*@?jules\b"
    r"|(?:^|\s)(?:yo+|hey+|hi+|hello+)\s+jules\b"
    r"|(?:,\s*|\s+)@?jules\s*[!.?~]*$",
    re.IGNORECASE,
)


_META_OPS_OR_SESSION_CMD_RE = re.compile(
    r"\b(?:quota|pool|accounts?|headroom|(?:swap|switch)\s+account|sleep\s*guard|battery|reminders?|memory|remember|forget)\b"
    r"|\b(?:what(?:'s|s|\s+is|\s+are)\s+(?:running|active|waiting|queued|pending)|running\s+(?:sessions?|tasks?|chats?|agents?|subagents?)|active\s+(?:sessions?|tasks?|chats?|subagents?))\b"
    r"|\b(?:list|show|check)\s+(?:all\s+)?(?:sessions?|tasks?|projects?|chats?|subagents?|quota|pool|status|brief|runs|memory|reminders)\b"
    r"|\b(?:tell|show|give|read|get|fetch|summarize|recap|explain)\s+(?:me\s+)?(?:about\s+|on\s+)?(?:[^\n.?!]{0,45}\s+)?(?:last|latest|recent|previous|newest|full)?\s*(?:message|messages|reply|replies|response|responses|transcript|summary|update)\b"
    r"|(?:'s|s')\s+(?:last|latest|recent|newest)\s+(?:message|messages|reply|replies|response|responses|output|transcript|update|status)\b"
    r"|\b(?:last|latest|recent|newest)\s+(?:message|messages|reply|replies|response|responses|output|turn)\s+(?:from|in|of|for)\b"
    r"|\bwhat(?:'s|s|\s+is|\s+was)?\s+(?:the\s+)?(?:last|latest|recent|newest)\s+(?:message|reply|response|update)\b"
    r"|\bwhat\s+(?:did|has)\s+.+?\s+(?:say|said|reply|replied|respond|responded|output|write|wrote|message|finish)\b"
    r"|\b(?:new\s+(?:chat|session|task)|(?:make|create|start|open|fork)\s+(?:a\s+)?new\s+(?:chat|session|task)|(?:pin|unpin|archive|unarchive|rename|cancel)\s+(?:it|this|that|[0-9a-f]{6,8}))\b"
    r"|^(?:yes|yep|yeah|sure|do\s+it|go\s+ahead)[,\s]+(?:send|tell|ask|start|run|make|create|open|fork|pin|unpin|rename|archive|cancel)\b"
    r"|^(?:send|tell|ask)\s+(?:[0-9a-f]{6,8}|it|this|that)\b",
    re.IGNORECASE,
)


_SESSION_CARD_TYPES = frozenset(
    {"done", "waiting", "error", "inspect", "forwarded", "compacted", "high_context", "native_wait", "long_run", "stalled", "nudge"}
)


def _looks_like_inquiry(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if s.endswith("?"):
        return True
    return bool(_INQUIRY_RE.match(s))


_GREETING_RE = re.compile(
    r"^(?:(?:yo+|hey+|hi+|hello+|sup|gm|gn|morning|evening|afternoon)(?:[\s,]+@?jules)?|@?jules)[!.?~]*$",
    re.IGNORECASE,
)


_ACK_RE = re.compile(
    r"^(?:thanks?|thank\s+you|thx|ty|ok|okay|k|cool|nice|got\s+it|alright|sounds\s+good)(?:[\s,]+@?jules)?[!.?~]*$",
    re.IGNORECASE,
)


_OPS_CHAT_RE = re.compile(
    r"(?:\?|status|session|task|run|running|wait|waiting|script|timer|cron|quota|pool|account|ctx|context|"
    r"battery|sleep|guard|compac|error|fail|stop|finish|done|wrap|checkpoint|send|new|pin|unpin|cancel|"
    r"archive|rename|merge|check|list|show|report|brief|inspect|project|diff|git|branch|files|web|deep|"
    r"subagent|remind|memory|remember|forget|what|why|how|which|who|when|where|progress|update|limit|headroom|swap|switch)",
    re.IGNORECASE,
)


_DEEP_ESCALATE_RE = re.compile(
    r"\b(?:traceback|stack\s*trace|root\s*cause|architect|design\s*tradeoff|deadlock|race\s*condition|diagnose|deep\s*dive)\b",
    re.IGNORECASE,
)


_FOLLOWUP_REF_RE = re.compile(r"\b(?:it|that|this|those|them|again|more|details?|option)\b", re.IGNORECASE)


def _is_addressing_jules(text: str) -> bool:
    s = str(text or "").strip()
    return bool(s and _JULES_ADDRESS_RE.search(s))


def _is_meta_ops_or_session_cmd(text: str) -> bool:
    s = str(text or "").strip()
    return bool(s and _META_OPS_OR_SESSION_CMD_RE.search(s))


def _mentions_foreign_project_query(text: str, fwd_project: str, config_dir: Path | None = None) -> bool:
    """Return True when an unaddressed inquiry names a different Antigravity project than the active forward target."""
    s = str(text or "").strip()
    if not s:
        return False
    s_lead = re.sub(r"^(?:please|pls|kindly|can\s+you|could\s+you|would\s+you|hey|yo)[,\s]+", "", s, flags=re.IGNORECASE).strip()
    is_query = _looks_like_inquiry(s_lead) or bool(
        re.match(r"^(?:tell\s+me|give\s+me|show\s+me|summarize|recap|check\s+on|status\s+of|about)\b", s_lead, re.IGNORECASE)
    )
    if not is_query:
        return False
    low = s.lower()
    cur_proj = str(fwd_project or "").strip().lower()
    for p in telemetry_reader.list_projects(config_dir=config_dir):
        p_name = str(p.get("name") or "").strip().lower()
        if not p_name or p_name == cur_proj:
            continue
        names = [p_name]
        if p.get("folderPath"):
            names.append(Path(p["folderPath"]).name.lower())
        if any(nm and len(nm) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(nm)}(?![a-z0-9])", low) for nm in names):
            return True
    return False


def _classify_jules_message(
    text: str,
    reply_to_text: str = "",
    last_ops_at_ms: int = 0,
    now_ms: int = 0,
) -> str:
    """Classify Telegram chat input into greeting | ack | casual | ops."""
    s = str(text or "").strip()
    if reply_to_text:
        return "ops"
    if _GREETING_RE.match(s):
        return "greeting"
    if _ACK_RE.match(s):
        return "ack"
    if _OPS_CHAT_RE.search(s) or len(s.split()) > 8:
        return "ops"
    # Keep short inquiry/imperative/anaphoric follow-ups grounded for 5 minutes after an ops turn.
    if last_ops_at_ms > 0 and now_ms > 0 and (now_ms - last_ops_at_ms) <= 300_000:
        if _looks_like_inquiry(s) or _is_explicit_action_instruction(s) or _FOLLOWUP_REF_RE.search(s):
            return "ops"
    return "casual"


def _is_explicit_action_instruction(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    cur = s
    for _ in range(4):
        nxt = _ACTION_PREFIX_STRIP_RE.sub("", cur, count=1).strip()
        if nxt == cur:
            break
        cur = nxt
    if _EXPLICIT_ACTION_RE.search(cur):
        return True
    if not re.match(r"^(?:should|would|could)\s+i\b|^(?:what|why|how|which|who|when|where)\b", cur, re.IGNORECASE):
        if _INLINE_DIRECTIVE_RE.search(s):
            return True
    return False


def _strip_action_tail(text: str) -> str:
    cuts = [idx for tok in ("[[ACTION:", "[[ACTIONS:", "[[LOOKUP:") if (idx := text.find(tok)) >= 0]
    return text[: min(cuts)].rstrip() if cuts else text


def _normalize_action_item(parsed: dict) -> dict | None:
    if not isinstance(parsed, dict) or parsed.get("type") not in _VALID_ACTION_TYPES:
        return None
    item = {
        "type": str(parsed["type"]),
        "target": str(parsed.get("target") or "").strip(),
        "text": str(parsed.get("text") or "").strip(),
    }
    if parsed.get("model"):
        item["model"] = str(parsed["model"]).strip().lower()
    return item


def _extract_jules_action(reply: str) -> tuple[str, dict | None]:
    raw = str(reply or "").strip()
    m_batch = _ACTIONS_BATCH_RE.search(raw)
    if m_batch:
        clean_text = raw[: m_batch.start()].rstrip()
        try:
            arr = json.loads(m_batch.group(1))
            if isinstance(arr, list):
                acts = [a for x in arr[:5] if (a := _normalize_action_item(x))]
                if acts:
                    return clean_text, {"type": "batch", "actions": acts}
        except Exception:
            pass
        return clean_text, None
    m = _ACTION_TAG_RE.search(raw)
    if not m:
        return _strip_action_tail(raw), None
    clean_text = raw[:m.start()].rstrip()
    try:
        parsed = json.loads(m.group(1))
        norm = _normalize_action_item(parsed)
        if norm:
            return clean_text, norm
    except Exception:
        pass
    return clean_text, None


def _extract_jules_lookup(reply: str) -> tuple[str, str | None]:
    raw = str(reply or "").strip()
    m = _LOOKUP_TAG_RE.search(raw)
    if not m:
        return raw, None
    clean_text = raw[: m.start()].rstrip()
    try:
        parsed = json.loads(m.group(1))
        q = str((parsed or {}).get("web") or "").strip()
        if q:
            return clean_text, q[:200]
    except Exception:
        pass
    return clean_text, None


_MODEL_ALIASES = {
    "flash": "flash",
    "low": "gemini-4-hydrogen-low",
    "medium": "gemini-4-hydrogen-medium",
    "med": "gemini-4-hydrogen-medium",
    "high": "gemini-4-hydrogen-high",
    "pro": "gemini-4-hydrogen-high",
    "xhigh": "gemini-4-hydrogen-xhigh",
    "neon": "gemini-4-neon-high",
    "hydrogen": "gemini-4-hydrogen-high",
    "hydro": "gemini-4-hydrogen-high",
    "carbon": "gemini-4-carbon-medium",
    "opus": "claude-opus-5-5-high",
    "sonnet": "claude-sonnet-5-5-high",
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orch": "gemini-pro-orchestrator-neon",
    "orch-neon": "gemini-pro-orchestrator-neon",
    "orch-carbon": "gemini-pro-orchestrator",
}


def _resolve_model_arg(raw_model: str | None, raw_effort: str | None = None, catalog: dict | None = None) -> str:
    m = str(raw_model or "").strip().lower()
    if not m and not raw_effort:
        return "flash"
    if m in _MODEL_ALIASES and not raw_effort:
        return _MODEL_ALIASES[m]
    sel, _ = telemetry_reader.resolve_model_selection(raw_model or "hydrogen", raw_effort=raw_effort, catalog=catalog)
    if sel and sel.get("modelId"):
        return str(sel["modelId"])
    if m.startswith(("gemini-", "claude-")):
        return m
    return "flash"


def _call_hub_rpc(
    app_data_dir: Path,
    service: str,
    method: str,
    body: dict,
    live_hubs_fn=None,
    timeout: float = 5.0,
) -> tuple[dict | None, str | None]:
    hubs = telemetry_reader.resolve_hubs(app_data_dir, live_hubs_fn=live_hubs_fn)
    if not hubs:
        return None, "No live Antigravity hub found."
    last_err = "Hub RPC failed."
    for hub in hubs:
        url = f"http://127.0.0.1:{hub['port']}/{service}/{method}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": str(hub["csrf"]),
            },
            method="POST",
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return (json.loads(raw) if raw.strip() else {}), None
        except urllib.error.HTTPError as err:
            try:
                last_err = f"HTTP {err.code}: {err.read().decode('utf-8', errors='replace')[:160]}"
            except Exception:
                last_err = f"HTTP {err.code}"
        except Exception as exc:
            last_err = type(exc).__name__
    return None, last_err


_SKILL_TOKEN_RE = re.compile(r'''(?<![^\s(\["'])/([a-zA-Z][a-zA-Z0-9_-]*)(?=$|[\s.,!?:;)\]"'])''')


_THIS_CHAT_RE = re.compile(r"\bthis\s+(?:chat|session|conversation|thread)\b", re.IGNORECASE)


_SLASH_CACHE: dict[str, tuple[float, dict[str, dict]]] = {}


def _discover_local_slash_commands() -> dict[str, dict]:
    """Build local slash-command & SKILL.md index mirroring Antigravity GetSlashCommands."""
    cmds: dict[str, dict] = {
        "compact": {"name": "compact", "type": "SLASH_COMMAND_TYPE_SYSTEM", "icon": "collapse_all"},
        "goal": {"name": "goal", "type": "SLASH_COMMAND_TYPE_SYSTEM", "icon": "timer"},
        "plan": {"name": "plan", "type": "SLASH_COMMAND_TYPE_SYSTEM", "icon": "ballot"},
    }
    home = Path.home()
    roots = [
        home / ".gemini" / "config" / "skills",
        home / ".gemini" / "antigravity" / "builtin" / "skills",
    ]
    plugins_dir = home / ".gemini" / "config" / "plugins"
    if plugins_dir.exists():
        for p in plugins_dir.glob("*/skills"):
            if p.is_dir():
                roots.append(p)
    for root in roots:
        if not root.exists():
            continue
        for md in root.glob("*/SKILL.md"):
            name = md.parent.name.strip()
            if not name or name.lower() in cmds:
                continue
            path_s = str(md)
            cmds[name.lower()] = {
                "name": name,
                "type": "SLASH_COMMAND_TYPE_SKILL",
                "definitionPath": path_s,
                "modelFacingText": (
                    f'<SKILL>The user requested you read and use the "{name}" skill. '
                    f"The path to the skill file is:\n{path_s}</SKILL>"
                ),
            }
    return cmds


def _resolve_slash_commands(
    app_data_dir: Path | None,
    rpc_fn=None,
    sample_cid: str = "",
) -> dict[str, dict]:
    now_m = time.monotonic()
    with _SLASH_CACHE_LOCK:
        cached = _SLASH_CACHE.get("default")
        if cached and (now_m - cached[0]) < 60.0:
            return dict(cached[1])
    cmds = _discover_local_slash_commands()
    if callable(rpc_fn) and sample_cid:
        try:
            res, _ = rpc_fn(
                "exa.language_server_pb.LanguageServerService",
                "GetSlashCommands",
                {"cascadeId": sample_cid},
            )
            if isinstance(res, dict):
                for entry in res.get("commands") or []:
                    info = (entry or {}).get("info") or {}
                    nm = str(info.get("name") or "").strip().lower()
                    if nm:
                        cmds[nm] = info
        except Exception:
            pass
    with _SLASH_CACHE_LOCK:
        _SLASH_CACHE["default"] = (now_m, cmds)
    return cmds


def _substitute_this_chat(text: str, ref_ctx: dict | None) -> tuple[str, bool]:
    s = str(text or "")
    if not ref_ctx or not _THIS_CHAT_RE.search(s):
        return s, False
    ref_token = str(ref_ctx.get("shortId") or str(ref_ctx.get("convId") or "")[:8]).strip()
    if not ref_token:
        return s, False
    return _THIS_CHAT_RE.sub(ref_token, s), True


def _build_cascade_items(
    prompt_text: str,
    suffix: str = "\n\nSent through Jules",
    app_data_dir: Path | None = None,
    rpc_fn=None,
    sample_cid: str = "",
    ref_ctx: dict | None = None,
    slash_cmds: dict[str, dict] | None = None,
) -> list[dict]:
    """Split `/skill` tokens cleanly into TextOrScopeItem chips while ignoring `/ skill` (space after slash)."""
    expanded, used_ref = _substitute_this_chat(prompt_text, ref_ctx)
    cmd_map = slash_cmds if slash_cmds is not None else _resolve_slash_commands(app_data_dir, rpc_fn=rpc_fn, sample_cid=sample_cid)
    items: list[dict] = []
    pos = 0
    has_skill = False
    for m in _SKILL_TOKEN_RE.finditer(expanded):
        name_low = m.group(1).lower()
        info = cmd_map.get(name_low)
        if not info:
            continue
        has_skill = True
        if m.start() > pos:
            items.append({"text": expanded[pos : m.start()]})
        items.append({"item": {"slashCommand": {"info": info}}})
        pos = m.end()

    tail = expanded[pos:] + suffix
    if tail:
        items.append({"text": tail})
    elif not items:
        items.append({"text": suffix})

    if used_ref and ref_ctx and len(str(ref_ctx.get("convId") or "")) >= 32:
        conv_item: dict = {"id": str(ref_ctx["convId"])}
        if ref_ctx.get("title"):
            conv_item["title"] = str(ref_ctx["title"])[:80]
        items.append({"item": {"conversation": conv_item}})
    if not has_skill and not used_ref:
        return [{"text": f"{expanded}{suffix}"}]
    return items


def _smart_prose_excerpt(raw_output: str, max_chars: int = 750) -> str:
    """Clip raw Markdown cleanly on a paragraph/sentence boundary with balanced code formatting."""
    text = str(raw_output or "").strip()
    if not text:
        return ""
    lines = text.splitlines()
    cleaned: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not cleaned and re.match(r"^(?:#{1,4}\s*)?(?:what changed|summary|overview|what's up)\s*:?\s*$", s, re.IGNORECASE):
            continue
        cleaned.append(ln)
    body = "\n".join(cleaned).strip() or text
    body = re.sub(r"\[([^\]\r\n]+)\]\(file:///[^)]+\)", r"`\1`", body)
    if len(body) <= max_chars:
        return body

    window = body[:max_chars]
    # Prefer cutting at paragraph break or sentence boundary after >=40% of budget.
    cut = -1
    min_ok = max(80, int(max_chars * 0.4))
    p_idx = window.rfind("\n\n")
    if p_idx >= min_ok:
        cut = p_idx
    else:
        for pat in (". ", "! ", "? ", ".\n", "\n"):
            idx = window.rfind(pat)
            if idx >= min_ok:
                cut = idx + (1 if pat.startswith((".", "!", "?")) else 0)
                break
    if cut < min_ok:
        ws = window.rfind(" ")
        cut = ws if ws >= min_ok else max_chars
    clipped = body[:cut].rstrip()
    if clipped.count("```") % 2 == 1:
        clipped += "\n```"
    elif clipped.count("`") % 2 == 1:
        # Remove partial trailing inline code token instead of leaving a broken backtick.
        last_bt = clipped.rfind("`")
        if last_bt > len(clipped) - 40:
            clipped = clipped[:last_bt].rstrip(" ,;:-")
        else:
            clipped += "`"
    return clipped.rstrip() + " ..."


def _extract_reply_context(
    reply_to_meta: dict | None,
    reply_to_text: str,
    app_data_dir: Path | None,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
) -> dict | None:
    if isinstance(reply_to_meta, dict) and (reply_to_meta.get("convId") or reply_to_meta.get("project")):
        out = dict(reply_to_meta)
        if not out.get("shortId") and out.get("convId"):
            out["shortId"] = str(out["convId"])[:8]
        return out
    txt = str(reply_to_text or "").strip()
    if not txt or not app_data_dir:
        return None
    m_id = re.search(r"\b([0-9a-f]{8})(?:-[0-9a-f-]{27})?\b", txt, re.IGNORECASE)
    if m_id:
        detail = telemetry_reader.get_conversation_detail(
            app_data_dir,
            m_id.group(1),
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
        )
        if detail:
            out = {
                "convId": detail["id"],
                "shortId": detail["shortId"],
                "title": detail.get("title") or detail["shortId"],
                "project": detail.get("project") or "general",
                "runState": detail.get("runState"),
            }
            if detail.get("lastUserInput"):
                out["lastUserInput"] = detail["lastUserInput"][:240]
            if detail.get("lastResponse"):
                out["lastResponse"] = detail["lastResponse"][:1200]
            return out
    return None


def _matches_project_token(
    token: str,
    config_dir: Path | None = None,
    projects: list[dict] | None = None,
) -> bool:
    q = str(token or "").strip().lower()
    if not q or q.startswith("/"):
        return False
    if q in ("general", "outside", "none"):
        return True
    projs = projects if projects is not None else telemetry_reader.list_projects(config_dir=config_dir)
    return any(
        p["name"].lower() == q
        or Path(p.get("folderPath") or "").name.lower() == q
        or p["id"].lower().startswith(q)
        or (len(q) >= 3 and q in p["name"].lower())
        for p in projs
    )


_IMAGE_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


_MAX_INLINE_MEDIA_BYTES = 10 * 1024 * 1024


def _build_cascade_media(attached_media: dict | None) -> tuple[list[dict], str]:
    """Build native ConnectRPC Media payload for uploaded images plus a text fallback note."""
    if not isinstance(attached_media, dict):
        return [], ""
    raw_path = str(attached_media.get("path") or "").strip()
    if not raw_path:
        return [], ""
    kind = str(attached_media.get("kind") or "file").strip()
    p = Path(raw_path)
    fallback_note = f"[Attached {kind}: {p}]"
    if not p.is_file():
        return [], fallback_note
    mime = _IMAGE_MIME_BY_EXT.get(p.suffix.lower()) or (mimetypes.guess_type(p.name)[0] or "")
    if mime.startswith("image/"):
        try:
            raw_bytes = p.read_bytes()
            if 0 < len(raw_bytes) <= _MAX_INLINE_MEDIA_BYTES:
                fname = str(attached_media.get("filename") or p.name)[:80]
                return [
                    {
                        "mimeType": mime,
                        "description": fname,
                        "inlineData": base64.b64encode(raw_bytes).decode("ascii"),
                        "uri": p.as_posix(),
                    }
                ], fallback_note
        except OSError:
            pass
    return [], fallback_note


def _send_cascade_with_media(
    rpc,
    cid: str,
    body_text: str,
    app_data_dir: Path,
    slash_cmds: dict[str, dict] | None,
    sample_cid: str,
    ref_ctx: dict | None,
    attached_media: dict | None = None,
    cascade_config: dict | None = None,
) -> tuple[dict | None, str | None, bool]:
    media_list, fallback_note = _build_cascade_media(attached_media)
    eff_text = body_text
    if not media_list and fallback_note and fallback_note not in eff_text:
        eff_text = f"{eff_text}\n{fallback_note}".strip()
    items = _build_cascade_items(
        eff_text,
        app_data_dir=app_data_dir,
        rpc_fn=rpc if slash_cmds is None else None,
        sample_cid=sample_cid,
        ref_ctx=ref_ctx,
        slash_cmds=slash_cmds,
    )
    payload: dict = {"cascadeId": cid, "items": items}
    if media_list:
        payload["media"] = media_list
    if cascade_config:
        payload["cascadeConfig"] = cascade_config
    res, err = rpc("exa.language_server_pb.LanguageServerService", "SendUserCascadeMessage", payload)
    if res is not None:
        return res, err, bool(media_list)
    if media_list and fallback_note:
        fb_text = f"{body_text}\n{fallback_note}".strip() if fallback_note not in body_text else body_text
        fb_items = _build_cascade_items(
            fb_text,
            app_data_dir=app_data_dir,
            rpc_fn=rpc if slash_cmds is None else None,
            sample_cid=sample_cid,
            ref_ctx=ref_ctx,
            slash_cmds=slash_cmds,
        )
        fb_payload: dict = {"cascadeId": cid, "items": fb_items}
        if cascade_config:
            fb_payload["cascadeConfig"] = cascade_config
        res2, err2 = rpc(
            "exa.language_server_pb.LanguageServerService",
            "SendUserCascadeMessage",
            fb_payload,
        )
        return res2, err2, False
    return res, err, False


def execute_project_action(
    app_data_dir: Path,
    action_type: str,
    target: str,
    text: str = "",
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
    hub_rpc_fn=None,
    ref_ctx: dict | None = None,
    slash_cmds: dict[str, dict] | None = None,
    state: dict | None = None,
    now_ms: int | None = None,
    model: str | None = None,
    effort: str | None = None,
    actions_batch: list[dict] | None = None,
    attached_media: dict | None = None,
) -> tuple[bool, str]:
    """Execute project/conversation management operations on the live Antigravity hub."""
    rpc = hub_rpc_fn or (lambda svc, m, b: _call_hub_rpc(app_data_dir, svc, m, b, live_hubs_fn=live_hubs_fn))
    act = str(action_type or "").strip().lower()
    tgt = str(target or "").strip()
    body_text = str(text or "").strip()
    resolved_variant: dict | None = None
    if model or effort:
        cat = telemetry_reader.fetch_live_model_catalog(
            app_data_dir, live_hubs_fn=live_hubs_fn, hub_rpc_fn=hub_rpc_fn
        )
        sel, sel_err = telemetry_reader.resolve_model_selection(
            model or "hydrogen", raw_effort=effort, catalog=cat
        )
        if sel_err:
            return False, html.escape(sel_err)
        resolved_variant = sel
        resolved_model = str((sel or {}).get("modelId") or _resolve_model_arg(model, effort, catalog=cat))
    else:
        resolved_model = _resolve_model_arg(model)

    if act == "batch":
        items_b = actions_batch if isinstance(actions_batch, list) else []
        if not items_b:
            return False, "No actions in batch."
        logs: list[str] = []
        any_ok = False
        for item in items_b[:5]:
            ok_i, msg_i = execute_project_action(
                app_data_dir,
                str(item.get("type") or ""),
                str(item.get("target") or ""),
                text=str(item.get("text") or ""),
                telemetry_dir=telemetry_dir,
                live_hubs_fn=live_hubs_fn,
                config_dir=config_dir,
                hub_rpc_fn=hub_rpc_fn,
                ref_ctx=ref_ctx,
                slash_cmds=slash_cmds,
                state=state,
                now_ms=now_ms,
                model=item.get("model"),
            )
            any_ok = any_ok or ok_i
            logs.append(f"• {msg_i}")
        return any_ok, "\n".join(logs)

    if act == "new":
        if tgt.lower() in ("this", "this chat", "this project", "workspace") and ref_ctx and ref_ctx.get("project"):
            tgt = str(ref_ctx["project"])
        if not body_text and isinstance(attached_media, dict):
            body_text = f"See attached {attached_media.get('kind') or 'file'}: {attached_media.get('filename') or 'upload'}."
        if not body_text:
            return False, "Usage: <code>/new &lt;project&gt; &lt;prompt&gt;</code>"
        if not tgt:
            tgt = "none"
        projects = telemetry_reader.list_projects(config_dir=config_dir)
        q_low = tgt.lower()
        proj = next(
            (
                p
                for p in projects
                if p["name"].lower() == q_low
                or Path(p.get("folderPath") or "").name.lower() == q_low
                or p["id"].lower().startswith(q_low)
            ),
            None,
        )
        if not proj:
            proj = next((p for p in projects if q_low in p["name"].lower()), None)
        if not proj and q_low not in ("general", "outside", "none"):
            avail = ", ".join(html.escape(p["name"]) for p in projects[:8]) or "none"
            return False, f"Project <code>{html.escape(tgt)}</code> not found. Saved: {avail}"

        sample_cid = str((ref_ctx or {}).get("convId") or "")
        items = _build_cascade_items(
            body_text,
            app_data_dir=app_data_dir,
            rpc_fn=rpc if slash_cmds is None else None,
            sample_cid=sample_cid,
            ref_ctx=ref_ctx,
            slash_cmds=slash_cmds,
        )
        has_chips = any("item" in it for it in items)
        display_body, _ = _substitute_this_chat(body_text, ref_ctx)
        p_label = proj["name"] if proj else "general"
        if has_chips or attached_media:
            create_body: dict = {"title": display_body[:64], "model": resolved_model}
            if proj:
                create_body["projectId"] = proj["id"]
            res, err = rpc("product.v1.ConversationService", "CreateConversation", create_body)
            if res is None:
                return False, f"Failed to start task ({html.escape(str(err))})."
            new_cid = str(((res.get("conversation") or {}).get("id")) or "")
            if not new_cid:
                return False, "Failed to read created conversation id."
            s_res, s_err, sent_media = _send_cascade_with_media(
                rpc,
                new_cid,
                body_text,
                app_data_dir=app_data_dir,
                slash_cmds=slash_cmds,
                sample_cid=sample_cid,
                ref_ctx=ref_ctx,
                attached_media=attached_media,
            )
            if s_res is None:
                return False, f"Started <code>{html.escape(new_cid[:8])}</code> but prompt send failed ({html.escape(str(s_err))})."
            if state is not None:
                now_v = int(now_ms if now_ms is not None else time.time() * 1000)
                state.setdefault("telegramTriggered", {})[new_cid.lower()] = now_v
                _set_last_active_session(state, new_cid, new_cid[:8], display_body, p_label, now_v)
                if resolved_variant and resolved_variant.get("placeholder"):
                    _set_session_model_override(state, new_cid, resolved_variant, now_ms=now_v)
            media_tag = f" (+ {html.escape(str(attached_media.get('kind') or 'media'))})" if sent_media and isinstance(attached_media, dict) else ""
            return True, _pick_variant(
                "action_new",
                _V_ACTION_NEW,
                sid=html.escape(new_cid[:8]),
                media=media_tag,
                proj=html.escape(p_label),
                body=html.escape(display_body[:120]),
            )

        req_body: dict = {
            "title": display_body[:64],
            "model": resolved_model,
            "prompt": [{"text": items[0]["text"]}],
        }
        if proj:
            req_body["projectId"] = proj["id"]
        res, err = rpc("product.v1.ConversationService", "CreateConversation", req_body)
        if res is None:
            return False, f"Failed to start task ({html.escape(str(err))})."
        full_cid = str(((res.get("conversation") or {}).get("id")) or "")
        if state is not None and full_cid:
            now_v = int(now_ms if now_ms is not None else time.time() * 1000)
            state.setdefault("telegramTriggered", {})[full_cid.lower()] = now_v
            _set_last_active_session(state, full_cid, full_cid[:8], display_body, p_label, now_v)
            if resolved_variant and resolved_variant.get("placeholder"):
                _set_session_model_override(state, full_cid, resolved_variant, now_ms=now_v)
        cid = full_cid[:8]
        return True, _pick_variant(
            "action_new",
            _V_ACTION_NEW,
            sid=html.escape(cid),
            media="",
            proj=html.escape(p_label),
            body=html.escape(display_body[:120]),
        )

    if (not tgt or tgt.lower() in ("this", "this chat", "this session", "current", "it")) and ref_ctx and ref_ctx.get("convId"):
        tgt = str(ref_ctx["convId"])
    detail = telemetry_reader.get_conversation_detail(
        app_data_dir,
        tgt,
        telemetry_dir=telemetry_dir,
        live_hubs_fn=live_hubs_fn,
        config_dir=config_dir,
    )
    if not detail:
        return False, f"No session found matching <code>{html.escape(tgt)}</code>. Check <code>/tasks</code>."

    cid = detail["id"]
    short_id = detail["shortId"]
    title_h = html.escape(detail["title"][:60])

    if act == "send":
        if not body_text and isinstance(attached_media, dict):
            body_text = f"See attached {attached_media.get('kind') or 'file'}: {attached_media.get('filename') or 'upload'}."
        if not body_text:
            return False, "Message text is required."
        eff_ref = ref_ctx or {"convId": cid, "shortId": short_id, "title": detail.get("title")}
        ov_entry = (state.get("sessionModelOverrides") or {}).get(cid.lower()) if isinstance(state, dict) else None
        active_ph = ""
        if resolved_variant and resolved_variant.get("placeholder"):
            active_ph = str(resolved_variant["placeholder"])
            if state is not None:
                _set_session_model_override(state, cid, resolved_variant, now_ms=now_ms)
        elif isinstance(ov_entry, dict) and ov_entry.get("placeholder"):
            active_ph = str(ov_entry["placeholder"])
        cascade_cfg = (
            {"plannerConfig": {"requestedModel": {"model": active_ph}}}
            if active_ph
            else None
        )
        res, err, sent_media = _send_cascade_with_media(
            rpc,
            cid,
            body_text,
            app_data_dir=app_data_dir,
            slash_cmds=slash_cmds,
            sample_cid=cid,
            ref_ctx=eff_ref,
            attached_media=attached_media,
            cascade_config=cascade_cfg,
        )
        if res is None:
            return False, f"Failed to send message ({html.escape(str(err))})."
        if state is not None:
            now_v = int(now_ms if now_ms is not None else time.time() * 1000)
            state.setdefault("telegramTriggered", {})[cid.lower()] = now_v
            _set_last_active_session(state, cid, short_id, detail.get("title") or short_id, detail.get("project") or "general", now_v)
        media_tag = f" + {html.escape(str(attached_media.get('kind') or 'media'))}" if sent_media and isinstance(attached_media, dict) else ""
        return True, _pick_variant(
            "action_send",
            _V_ACTION_SEND,
            media=media_tag,
            sid=html.escape(short_id),
            title=title_h,
        )

    if act == "cancel":
        res, err = rpc(
            "exa.language_server_pb.LanguageServerService",
            "CancelCascadeInvocation",
            {"cascadeId": cid},
        )
        if res is None:
            return False, f"Failed to cancel ({html.escape(str(err))})."
        return True, _pick_variant("action_cancel", _V_ACTION_CANCEL, sid=html.escape(short_id), title=title_h)

    ann_map = {
        "archive": {"archived": True},
        "unarchive": {"archived": False},
        "pin": {"pinned": True},
        "unpin": {"pinned": False},
    }
    if act in ann_map:
        res, err = rpc(
            "product.v1.ConversationService",
            "UpdateConversation",
            {"conversationId": cid, "annotations": ann_map[act]},
        )
        if res is None:
            return False, f"Update failed ({html.escape(str(err))})."
        return True, _pick_variant(
            "action_annotate",
            _V_ACTION_ANNOTATE,
            verb=act.capitalize() + "d" if act.endswith("e") else ("Pinned" if act == "pin" else "Unpinned"),
            verb_low=act + "d" if act.endswith("e") else ("pinned" if act == "pin" else "unpinned"),
            state_adj=act + "d" if act.endswith("e") else ("pinned" if act == "pin" else "unpinned"),
            sid=html.escape(short_id),
            title=title_h,
        )

    if act == "rename":
        if not body_text:
            return False, "New title is required."
        res, err = rpc(
            "product.v1.ConversationService",
            "UpdateConversation",
            {"conversationId": cid, "annotations": {"title": body_text[:100]}},
        )
        if res is None:
            return False, f"Rename failed ({html.escape(str(err))})."
        return True, _pick_variant("action_rename", _V_ACTION_RENAME, sid=html.escape(short_id), new_title=html.escape(body_text[:80]))

    return False, f"Unsupported action: <code>{html.escape(act)}</code>"


def _build_reply_to_meta(
    reply_to_id: str,
    state: dict,
    app_data_dir: Path,
    telemetry_dir: Path | None = None,
    live_hubs_fn=None,
    config_dir: Path | None = None,
) -> dict | None:
    if not reply_to_id:
        return None
    meta = (state.get("messageToMeta") or {}).get(reply_to_id)
    if not isinstance(meta, dict):
        return None
    out = {k: v for k, v in meta.items() if k != "ts"}
    out_key = str(meta.get("fullOutKey") or "").strip()
    snap = (state.get("completionOutputs") or {}).get(out_key) if out_key else None
    if isinstance(snap, dict):
        if snap.get("prompt"):
            out["lastUserInput"] = str(snap["prompt"])[:240]
        if snap.get("fullOutput"):
            out["lastResponse"] = str(snap["fullOutput"])[:1800]
    cid = str(meta.get("convId") or "")
    if cid:
        detail = telemetry_reader.get_conversation_detail(
            app_data_dir,
            cid,
            telemetry_dir=telemetry_dir,
            live_hubs_fn=live_hubs_fn,
            config_dir=config_dir,
        )
        if detail:
            out["runState"] = detail.get("runState")
            if not out.get("lastUserInput") and detail.get("lastUserInput"):
                out["lastUserInput"] = detail["lastUserInput"][:240]
            if not out.get("lastResponse") and detail.get("lastResponse"):
                out["lastResponse"] = detail["lastResponse"][:1200]
    return out


class _DraftStreamer:
    """Coalesce streaming text_delta updates on a background thread so sendMessageDraft never blocks stdout."""

    def __init__(self, draft_fn, token: str, chat_id: str | int, draft_id: int, min_interval_sec: float = 0.85) -> None:
        self.draft_fn = draft_fn
        self.token = token
        self.chat_id = chat_id
        self.draft_id = draft_id
        self.min_interval_sec = min_interval_sec
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop_evt = threading.Event()
        self._done = threading.Event()
        self._disabled = False
        self._error_streak = 0
        self._pending: str | None = None
        self._last_len = 0
        self._last_sent = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def push(self, partial: str) -> None:
        if self._disabled or self._stop_evt.is_set():
            return
        clean_partial = _strip_action_tail(partial)
        if len(clean_partial) < 12:
            return
        with self._lock:
            if self._disabled or self._stop_evt.is_set() or len(clean_partial) <= self._last_len:
                return
            self._pending = clean_partial
            self._last_len = len(clean_partial)
            self._wake.set()

    def stop(self, wait_sec: float = 2.0) -> None:
        self._stop_evt.set()
        with self._lock:
            self._pending = None
            self._wake.set()
        self._done.wait(timeout=wait_sec)

    def _run(self) -> None:
        try:
            while not self._stop_evt.is_set() and not self._disabled:
                self._wake.wait(timeout=1.0)
                with self._lock:
                    if self._stop_evt.is_set() or self._disabled:
                        break
                    text = self._pending
                    self._pending = None
                    self._wake.clear()
                if not text:
                    continue
                wait = self.min_interval_sec - (time.monotonic() - self._last_sent)
                if wait > 0 and self._stop_evt.wait(timeout=wait):
                    break
                if self._stop_evt.is_set() or self._disabled:
                    break
                self._last_sent = time.monotonic()
                try:
                    ok, code = self.draft_fn(self.token, self.chat_id, self.draft_id, text)
                    if ok:
                        self._error_streak = 0
                    elif code in (401, 403, 404):
                        self._disabled = True
                        break
                    elif code is not None and code != 429:
                        self._error_streak += 1
                        if self._error_streak >= 3:
                            self._disabled = True
                            break
                except Exception:
                    pass
        finally:
            self._done.set()
