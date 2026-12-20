#!/usr/bin/env python3
"""Telegram Bot HTTP API, HTML/Markdown formatting, chunked sends, media, and web lookup."""

from __future__ import annotations

import html
import ipaddress
import json
import mimetypes
import queue
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from tg_state import TELEGRAM_API_BASE


_FENCED_CODE_RE = re.compile(r"```([a-zA-Z0-9_+-]+)?\r?\n([\s\S]*?)```")


_INLINE_CODE_RE = re.compile(r"`([^`\r\n]+)`")


_MD_LINK_RE = re.compile(r"\[([^\]\r\n]+)\]\(([^)\s]+)\)")


_BOLD_RE = re.compile(r"\*\*([^\n*]+?)\*\*")


_ITALIC_RE = re.compile(r"(^|(?<=\s))_([^\n_]+?)_(?=$|\s|[.,!?;:])")


_STAR_ITALIC_RE = re.compile(r"(^|(?<=\s))\*([^\n*]+?)\*(?=$|\s|[.,!?;:])")


_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+)$")


_HR_RE = re.compile(r"^\s*(?:[-*_]){3,}\s*$")


_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.+)$")


_NUM_LIST_RE = re.compile(r"^(\s*)(\d+)\.\s+(.+)$")


_QUOTE_RE = re.compile(r"^\s*&gt;\s?(.*)$")


_HTML_TAG_RE = re.compile(r"<(/?)(pre|code|b|i|blockquote|a)(\s+[^>]*)?>", re.IGNORECASE)


_EXTERNAL_OPENER = urllib.request.build_opener()


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _format_md_table(table_lines: list[str]) -> list[str]:
    """Convert a Markdown pipe table into mobile-readable bullet rows for Telegram HTML."""
    rows = [_split_md_table_row(ln) for ln in table_lines]
    rows = [r for r in rows if any(c for c in r)]
    if len(rows) < 2 or not _MD_TABLE_SEP_RE.match(table_lines[1]):
        return [_format_inline_styles(ln) for ln in table_lines]
    headers = [_format_inline_styles(c) for c in rows[0]]
    body = rows[2:]
    if not body:
        return [", ".join(h for h in headers if h)]
    out: list[str] = []
    for r in body:
        padded = r + [""] * max(0, len(headers) - len(r))
        lead = _format_inline_styles(padded[0]) if padded[0] else "-"
        details = []
        for idx in range(1, min(len(headers), len(padded))):
            val = _format_inline_styles(padded[idx])
            if not val:
                continue
            hdr = headers[idx]
            details.append(f"{hdr}: {val}" if hdr else val)
        if len(headers) <= 3:
            tail = f": {' · '.join(details)}" if details else ""
            out.append(f"\u2022 <b>{lead}</b>{tail}")
        else:
            out.append(f"\u2022 <b>{lead}</b>")
            for d in details:
                out.append(f"\u2003\u21b3 {d}")
    return out


def markdown_to_telegram_html(text: str) -> str:
    """Convert Markdown (code, links, tables, headings, nested bullets, quotes, bold/italic) to Telegram HTML."""
    src = str(text or "")
    placeholders: dict[str, str] = {}

    def _stash(html_frag: str) -> str:
        tok = f"\x00TGPH{len(placeholders)}\x00"
        placeholders[tok] = html_frag
        return tok

    def _repl_fenced(m: re.Match) -> str:
        lang = (m.group(1) or "").strip()
        code = html.escape(m.group(2).rstrip("\r\n"), quote=False)
        if lang:
            return _stash(f'<pre><code class="language-{html.escape(lang, quote=True)}">{code}</code></pre>')
        return _stash(f"<pre><code>{code}</code></pre>")

    def _repl_inline(m: re.Match) -> str:
        return _stash(f"<code>{html.escape(m.group(1), quote=False)}</code>")

    def _repl_link(m: re.Match) -> str:
        label = html.escape(m.group(1).strip(), quote=False)
        target = m.group(2).strip()
        if re.match(r"^https?://", target, re.IGNORECASE):
            return _stash(f'<a href="{html.escape(target, quote=True)}">{label}</a>')
        return _stash(f"<code>{label}</code>")

    step1 = _FENCED_CODE_RE.sub(_repl_fenced, src)
    step2 = _INLINE_CODE_RE.sub(_repl_inline, step1)
    step3 = _MD_LINK_RE.sub(_repl_link, step2)
    escaped = html.escape(step3, quote=False)

    out_lines: list[str] = []
    quote_buf: list[str] = []

    def _flush_quotes() -> None:
        if quote_buf:
            out_lines.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
            quote_buf.clear()

    raw_lines = escaped.splitlines()
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        qm = _QUOTE_RE.match(line)
        if qm:
            quote_buf.append(_format_inline_styles(qm.group(1)))
            i += 1
            continue
        _flush_quotes()

        # Collapse contiguous Markdown pipe tables into mobile-safe bullets.
        if (
            "|" in line
            and i + 1 < len(raw_lines)
            and _MD_TABLE_SEP_RE.match(raw_lines[i + 1])
        ):
            tbl = [line, raw_lines[i + 1]]
            j = i + 2
            while j < len(raw_lines) and "|" in raw_lines[j] and raw_lines[j].strip():
                tbl.append(raw_lines[j])
                j += 1
            out_lines.extend(_format_md_table(tbl))
            i = j
            continue

        if _HR_RE.match(line):
            out_lines.append("────────")
            i += 1
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            out_lines.append(f"<b>{_format_inline_styles(hm.group(1))}</b>")
            i += 1
            continue
        bm = _BULLET_RE.match(line)
        if bm:
            indent = len(bm.group(1).replace("\t", "  "))
            if indent >= 4:
                out_lines.append(f"\u2003\u2003\u21b3 {_format_inline_styles(bm.group(2))}")
            elif indent >= 2:
                out_lines.append(f"\u2003\u25e6 {_format_inline_styles(bm.group(2))}")
            else:
                out_lines.append(f"\u2022 {_format_inline_styles(bm.group(2))}")
            i += 1
            continue
        nm = _NUM_LIST_RE.match(line)
        if nm:
            indent = len(nm.group(1).replace("\t", "  "))
            pad = "\u2003" * min(2, 1 if indent < 4 else indent // 2) if indent >= 2 else ""
            out_lines.append(f"{pad}{nm.group(2)}. {_format_inline_styles(nm.group(3))}")
            i += 1
            continue
        out_lines.append(_format_inline_styles(line))
        i += 1
    _flush_quotes()

    rendered = "\n".join(out_lines)
    for tok, frag in placeholders.items():
        rendered = rendered.replace(tok, frag)
    return rendered


def _format_inline_styles(line: str) -> str:
    s = _BOLD_RE.sub(r"<b>\1</b>", line)
    s = _ITALIC_RE.sub(r"\1<i>\2</i>", s)
    return _STAR_ITALIC_RE.sub(r"\1<i>\2</i>", s)


def _call_telegram_api_with_status(
    bot_token: str, method: str, payload: dict | None = None, timeout: float = 15.0
) -> tuple[dict | list | bool | None, int | None]:
    """Call Telegram Bot API without ever exposing bot_token in error logs."""
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _EXTERNAL_OPENER.open(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("ok"):
                return parsed.get("result"), 200
            return None, 200
    except urllib.error.HTTPError as err:
        return None, int(err.code)
    except Exception:
        return None, None


def _post_telegram_multipart(
    bot_token: str,
    method: str,
    fields: dict[str, str],
    file_field: str,
    filename: str,
    content_bytes: bytes,
    content_type: str = "application/octet-stream",
    timeout: float = 20.0,
) -> dict | None:
    """Send a multipart/form-data file upload to Telegram Bot API without exposing bot_token."""
    boundary = f"----AgyTgBoundary{secrets.token_hex(8)}"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
        )
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(filename or "file.txt").name)[:80] or "file.txt"
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
        + content_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/{method}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with _EXTERNAL_OPENER.open(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            return parsed.get("result") if isinstance(parsed, dict) and parsed.get("ok") else None
    except Exception:
        return None


def send_telegram_document(
    bot_token: str,
    chat_id: str | int,
    filename: str,
    content_bytes: bytes,
    caption: str = "",
    reply_to_message_id: int | None = None,
    disable_notification: bool = False,
) -> dict | None:
    fields: dict[str, str] = {
        "chat_id": str(chat_id),
        "disable_notification": "true" if disable_notification else "false",
    }
    if caption:
        fields["caption"] = str(caption)[:1000]
    if reply_to_message_id:
        fields["reply_parameters"] = json.dumps({"message_id": int(reply_to_message_id), "allow_sending_without_reply": True})
    ctype = mimetypes.guess_type(filename)[0] or "text/plain; charset=utf-8"
    return _post_telegram_multipart(bot_token, "sendDocument", fields, "document", filename, content_bytes, ctype)


def send_telegram_photo(
    bot_token: str,
    chat_id: str | int,
    filename: str,
    content_bytes: bytes,
    caption: str = "",
    reply_to_message_id: int | None = None,
    disable_notification: bool = False,
) -> dict | None:
    fields: dict[str, str] = {
        "chat_id": str(chat_id),
        "disable_notification": "true" if disable_notification else "false",
    }
    if caption:
        fields["caption"] = str(caption)[:1000]
    if reply_to_message_id:
        fields["reply_parameters"] = json.dumps({"message_id": int(reply_to_message_id), "allow_sending_without_reply": True})
    ctype = mimetypes.guess_type(filename)[0] or "image/png"
    return _post_telegram_multipart(bot_token, "sendPhoto", fields, "photo", filename, content_bytes, ctype)


def set_bot_profile_photo(
    bot_token: str,
    image_path: Path,
    timeout: float = 20.0,
) -> bool:
    """Upload a static profile picture via Telegram Bot API `setMyProfilePhoto`."""
    p = Path(image_path)
    if not p.is_file():
        return False
    content = p.read_bytes()
    ctype = mimetypes.guess_type(p.name)[0] or "image/jpeg"
    fields = {"photo": json.dumps({"type": "static", "photo": "attach://avatar"})}
    res = _post_telegram_multipart(
        bot_token,
        "setMyProfilePhoto",
        fields,
        "avatar",
        p.name,
        content,
        ctype,
        timeout=timeout,
    )
    return bool(res)


_ALLOWED_UPLOAD_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".txt", ".md", ".log", ".json", ".csv",
    ".py", ".ts", ".tsx", ".js", ".mjs", ".rs", ".go", ".diff", ".patch", ".pdf",
}


MAX_TELEGRAM_UPLOAD_BYTES = 10 * 1024 * 1024


def _download_telegram_attachment(
    bot_token: str,
    plugin_data_dir: Path,
    msg: dict,
    now_ms: int,
) -> dict | None:
    """Download an incoming Telegram photo or document safely into plugin_data_dir/tg_uploads."""
    file_id = ""
    orig_name = ""
    kind = ""
    declared_size = 0
    if isinstance(msg.get("photo"), list) and msg["photo"]:
        best = max(msg["photo"], key=lambda p: int((p or {}).get("file_size") or 0))
        file_id = str((best or {}).get("file_id") or "")
        declared_size = int((best or {}).get("file_size") or 0)
        orig_name = f"photo_{now_ms}.jpg"
        kind = "photo"
    elif isinstance(msg.get("document"), dict) and msg["document"].get("file_id"):
        doc = msg["document"]
        file_id = str(doc["file_id"])
        declared_size = int(doc.get("file_size") or 0)
        orig_name = str(doc.get("file_name") or f"doc_{now_ms}.txt")
        kind = "document"
    if not file_id or declared_size > MAX_TELEGRAM_UPLOAD_BYTES:
        return None

    f_info = call_telegram_api(bot_token, "getFile", {"file_id": file_id}, timeout=10.0)
    if not isinstance(f_info, dict) or not f_info.get("file_path"):
        return None
    rel_remote = str(f_info["file_path"]).lstrip("/")
    ext = Path(orig_name or rel_remote).suffix.lower() or Path(rel_remote).suffix.lower() or ".bin"
    if ext not in _ALLOWED_UPLOAD_EXTS:
        ext = ".txt"
    stem = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(orig_name).stem)[:40] or "upload"
    local_name = f"{now_ms}_{secrets.token_hex(3)}_{stem}{ext}"
    uploads_dir = (plugin_data_dir / "tg_uploads").resolve()
    uploads_dir.mkdir(parents=True, exist_ok=True)
    target = (uploads_dir / local_name).resolve()
    if not target.is_relative_to(uploads_dir):
        return None

    dl_url = f"{TELEGRAM_API_BASE}/file/bot{bot_token}/{urllib.parse.quote(rel_remote, safe='/')}"
    try:
        with _EXTERNAL_OPENER.open(dl_url, timeout=15.0) as resp:
            raw = resp.read(MAX_TELEGRAM_UPLOAD_BYTES + 1)
        if len(raw) > MAX_TELEGRAM_UPLOAD_BYTES:
            return None
        target.write_bytes(raw)
        return {"kind": kind, "filename": orig_name[:80], "path": str(target), "bytes": len(raw)}
    except Exception:
        return None


def _is_safe_public_url(raw_url: str) -> bool:
    """Validate URL scheme and block private/loopback/link-local hosts against SSRF."""
    try:
        parsed = urllib.parse.urlparse(str(raw_url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return False
        infos = socket.getaddrinfo(host, None)
        if not infos:
            return False
        for info in infos:
            ip_str = info[4][0].split("%", 1)[0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                return False
        return True
    except Exception:
        return False


def _strip_html_entities_and_tags(raw_html: str) -> str:
    txt = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", str(raw_html or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def perform_web_lookup(query: str, max_results: int = 3) -> list[dict]:
    """Run a sandboxed read-only DuckDuckGo HTML search and extract compact sourced snippets."""
    q = str(query or "").strip()
    if not q:
        return []
    ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(q)}"
    results: list[dict] = []
    try:
        from scrapling.fetchers import Fetcher  # type: ignore

        page = Fetcher.get(ddg_url, timeout=8)
        for item in page.css(".result")[: max_results * 2]:
            link_el = item.css("a.result__a")
            if not link_el:
                continue
            href = str(link_el[0].attrib.get("href") or "").strip()
            if "uddg=" in href:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = (qs.get("uddg") or [href])[0]
            title = str(link_el[0].text or "").strip()
            snip_els = item.css(".result__snippet")
            snip = str(snip_els[0].text or "").strip() if snip_els else ""
            if href and _is_safe_public_url(href):
                results.append({"title": title[:100], "url": href, "snippet": snip[:320]})
            if len(results) >= max_results:
                break
    except Exception:
        pass

    if not results:
        try:
            req = urllib.request.Request(ddg_url, headers={"User-Agent": "Mozilla/5.0"})
            with _EXTERNAL_OPENER.open(req, timeout=8.0) as resp:
                body = resp.read(200_000).decode("utf-8", errors="replace")
            for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', body, re.IGNORECASE | re.DOTALL):
                href = html.unescape(m.group(1))
                if "uddg=" in href:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    href = (qs.get("uddg") or [href])[0]
                title = _strip_html_entities_and_tags(m.group(2))
                if href and _is_safe_public_url(href):
                    results.append({"title": title[:100], "url": href, "snippet": ""})
                if len(results) >= max_results:
                    break
        except Exception:
            return []

    for r in results[:2]:
        if len(r.get("snippet") or "") >= 120:
            continue
        try:
            req = urllib.request.Request(r["url"], headers={"User-Agent": "Mozilla/5.0"})
            with _EXTERNAL_OPENER.open(req, timeout=5.0) as resp:
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if "html" not in ctype and "text" not in ctype:
                    continue
                raw = resp.read(120_000).decode("utf-8", errors="replace")
            clean = _strip_html_entities_and_tags(raw)
            if clean:
                r["snippet"] = (r["snippet"] + " | " + clean[:360]).strip(" |")[:420]
        except Exception:
            continue
    return results[:max_results]


def call_telegram_api(bot_token: str, method: str, payload: dict | None = None, timeout: float = 15.0) -> dict | list | bool | None:
    res, _ = _call_telegram_api_with_status(bot_token, method, payload, timeout=timeout)
    return res


def send_chat_action(bot_token: str, chat_id: str | int, action: str = "typing") -> bool:
    res, _ = _call_telegram_api_with_status(
        bot_token,
        "sendChatAction",
        {"chat_id": chat_id, "action": action},
        timeout=5.0,
    )
    return bool(res)


def send_message_draft(
    bot_token: str,
    chat_id: str | int,
    draft_id: int,
    text: str,
    is_html: bool = False,
) -> tuple[bool, int | None]:
    raw_clipped = str(text or "")[:3800]
    html_full = raw_clipped if is_html else markdown_to_telegram_html(raw_clipped)
    html_safe = _split_html_chunks(html_full, max_len=3950)[0][:4000]
    res, code = _call_telegram_api_with_status(
        bot_token,
        "sendMessageDraft",
        {
            "chat_id": chat_id,
            "draft_id": int(draft_id) or 1,
            "text": html_safe,
            "parse_mode": "HTML",
        },
        timeout=5.0,
    )
    if res is None and code == 400:
        res, code = _call_telegram_api_with_status(
            bot_token,
            "sendMessageDraft",
            {
                "chat_id": chat_id,
                "draft_id": int(draft_id) or 1,
                "text": raw_clipped,
            },
            timeout=5.0,
        )
    return bool(res), code


def _split_plain_chunks(text: str, max_len: int = 3800) -> list[str]:
    src = str(text or "")
    if len(src) <= max_len:
        return [src]
    chunks: list[str] = []
    pos = 0
    n = len(src)
    while pos < n:
        if n - pos <= max_len:
            chunks.append(src[pos:])
            break
        end = pos + max_len
        split_at = src.rfind("\n\n", pos, end)
        if split_at <= pos + max_len // 3:
            split_at = src.rfind("\n", pos, end)
        if split_at <= pos + max_len // 3:
            split_at = src.rfind(" ", pos, end)
        if split_at <= pos:
            split_at = end
        chunks.append(src[pos:split_at].rstrip())
        pos = split_at
        while pos < n and src[pos] in ("\n", " "):
            pos += 1
    return [c for c in chunks if c] or [src[:max_len]]


def _close_open_tags_for_chunk(chunk: str, open_stack: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    """Reopen tags from prior chunk, track open tags in chunk, and close any unclosed tags at end."""
    prefix = "".join(open_tag for _, open_tag in open_stack)
    stack = list(open_stack)
    for m in _HTML_TAG_RE.finditer(chunk):
        is_close = bool(m.group(1))
        name = m.group(2).lower()
        if is_close:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == name:
                    del stack[idx]
                    break
        else:
            stack.append((name, m.group(0)))
    suffix = "".join(f"</{name}>" for name, _ in reversed(stack))
    return prefix + chunk + suffix, stack


def _split_html_chunks(html_text: str, max_len: int = 3800) -> list[str]:
    src = str(html_text or "")
    if len(src) <= max_len:
        return [src]
    raw_chunks: list[str] = []
    pos = 0
    n = len(src)
    budget = max(800, max_len - 120)
    while pos < n:
        if n - pos <= budget:
            raw_chunks.append(src[pos:])
            break
        end = pos + budget
        split_at = src.rfind("\n\n", pos, end)
        if split_at <= pos + budget // 3:
            split_at = src.rfind("\n", pos, end)
        if split_at <= pos + budget // 3:
            split_at = src.rfind(" ", pos, end)
        if split_at <= pos:
            split_at = end
        # Avoid cutting inside an HTML tag (<...>) or entity (&...;).
        last_lt = src.rfind("<", pos, split_at)
        last_gt = src.rfind(">", pos, split_at)
        if last_lt > last_gt and last_lt > pos:
            split_at = last_lt
        last_amp = src.rfind("&", pos, split_at)
        last_semi = src.rfind(";", pos, split_at)
        if last_amp > last_semi and (split_at - last_amp) <= 10 and last_amp > pos:
            split_at = last_amp
        if split_at <= pos:
            split_at = end
        raw_chunks.append(src[pos:split_at].rstrip())
        pos = split_at
        while pos < n and src[pos] in ("\n", " "):
            pos += 1

    balanced: list[str] = []
    open_stack: list[tuple[str, str]] = []
    for raw in raw_chunks:
        if not raw:
            continue
        fixed, open_stack = _close_open_tags_for_chunk(raw, open_stack)
        balanced.append(fixed)
    return balanced or [src[:max_len]]


def send_telegram_message(
    bot_token: str,
    chat_id: str | int,
    text: str,
    buttons: list[list[dict]] | None = None,
    disable_notification: bool = False,
    is_html: bool = False,
    reply_to_message_id: int | None = None,
    sent_ids_out: list[int] | None = None,
) -> dict | None:
    raw_src = str(text or "")
    html_full = raw_src if is_html else markdown_to_telegram_html(raw_src)
    html_chunks = _split_html_chunks(html_full, max_len=3900)
    last_res: dict | None = None

    for idx, chunk_html in enumerate(html_chunks):
        is_first = idx == 0
        is_last = idx == len(html_chunks) - 1
        body: dict = {
            "chat_id": chat_id,
            "text": chunk_html[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": bool(disable_notification),
        }
        if is_first and reply_to_message_id:
            body["reply_parameters"] = {"message_id": int(reply_to_message_id), "allow_sending_without_reply": True}
        if is_last and buttons:
            body["reply_markup"] = {"inline_keyboard": buttons}
        res, code = _call_telegram_api_with_status(bot_token, "sendMessage", body, timeout=12.0)
        if res is None and (code is None or code in (429, 500, 502, 503, 504)):
            if code is not None:
                time.sleep(0.8)
            res, code = _call_telegram_api_with_status(bot_token, "sendMessage", body, timeout=12.0)
        if res is None and code == 400:
            print("telegram_bridge sendMessage HTTP 400 on HTML; falling back to plain text", file=sys.stderr)
            plain_txt = html.unescape(re.sub(r"<[^>]+>", "", chunk_html))[:3900]
            plain_body: dict = {
                "chat_id": chat_id,
                "text": plain_txt[:4096],
                "disable_web_page_preview": True,
                "disable_notification": bool(disable_notification),
            }
            if is_first and reply_to_message_id:
                plain_body["reply_parameters"] = {"message_id": int(reply_to_message_id), "allow_sending_without_reply": True}
            if is_last and buttons:
                plain_body["reply_markup"] = {"inline_keyboard": buttons}
            res, code = _call_telegram_api_with_status(bot_token, "sendMessage", plain_body, timeout=12.0)
            if res is None and code == 400 and "reply_parameters" in plain_body:
                plain_body.pop("reply_parameters", None)
                res, code = _call_telegram_api_with_status(bot_token, "sendMessage", plain_body, timeout=12.0)
        if res is None:
            print(f"telegram_bridge sendMessage failed (status={code}, reply_to={reply_to_message_id})", file=sys.stderr)
        if isinstance(res, dict):
            last_res = res
            if sent_ids_out is not None and res.get("message_id") is not None:
                sent_ids_out.append(int(res["message_id"]))
    return last_res


class _TypingHeartbeat:
    """Refresh Telegram's 5-second typing indicator in the background while work runs."""

    def __init__(self, action_fn, token: str, chat_id: str | int, interval_sec: float = 4.0) -> None:
        self.action_fn = action_fn
        self.token = token
        self.chat_id = chat_id
        self.interval_sec = interval_sec
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.action_fn(self.token, self.chat_id, "typing")
            except Exception:
                pass
            self._stop.wait(self.interval_sec)


def edit_telegram_message(
    bot_token: str,
    chat_id: str | int,
    message_id: int,
    text: str,
    is_html: bool = False,
    buttons: list[list[dict]] | None = None,
) -> None:
    raw_clipped = str(text or "")[:3800]
    html_text = raw_clipped if is_html else markdown_to_telegram_html(raw_clipped)
    markup = {"inline_keyboard": buttons if buttons is not None else []}
    res, code = _call_telegram_api_with_status(
        bot_token,
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": html_text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": markup,
        },
        timeout=10.0,
    )
    if res is None and code == 400:
        _call_telegram_api_with_status(
            bot_token,
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": int(message_id),
                "text": raw_clipped,
                "disable_web_page_preview": True,
                "reply_markup": markup,
            },
            timeout=10.0,
        )


def edit_telegram_reply_markup(
    bot_token: str,
    chat_id: str | int,
    message_id: int,
    buttons: list[list[dict]] | None = None,
) -> None:
    _call_telegram_api_with_status(
        bot_token,
        "editMessageReplyMarkup",
        {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "reply_markup": {"inline_keyboard": buttons if buttons is not None else []},
        },
        timeout=8.0,
    )


def _send_html(
    send_fn,
    token: str,
    chat_id: str | int,
    text_html: str,
    buttons=None,
    disable_notification: bool = False,
    reply_to_message_id: int | None = None,
    sent_ids_out: list[int] | None = None,
):
    if send_fn is send_telegram_message:
        return send_fn(
            token,
            chat_id,
            text_html,
            buttons=buttons,
            disable_notification=disable_notification,
            is_html=True,
            reply_to_message_id=reply_to_message_id,
            sent_ids_out=sent_ids_out,
        )
    res = send_fn(token, chat_id, text_html, buttons=buttons, disable_notification=disable_notification)
    if sent_ids_out is not None and isinstance(res, dict) and res.get("message_id") is not None:
        sent_ids_out.append(int(res["message_id"]))
    return res


def _send_reply(
    send_fn,
    token: str,
    chat_id: str | int,
    text: str,
    reply_to_message_id: int | None = None,
    buttons=None,
    sent_ids_out: list[int] | None = None,
):
    if send_fn is send_telegram_message:
        return send_fn(
            token,
            chat_id,
            text,
            buttons=buttons,
            reply_to_message_id=reply_to_message_id,
            sent_ids_out=sent_ids_out,
        )
    res = send_fn(token, chat_id, text, buttons=buttons) if buttons is not None else send_fn(token, chat_id, text)
    if sent_ids_out is not None and isinstance(res, dict) and res.get("message_id") is not None:
        sent_ids_out.append(int(res["message_id"]))
    return res
