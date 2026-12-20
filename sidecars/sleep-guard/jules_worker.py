#!/usr/bin/env python3
"""Warm local Antigravity CLI persona worker (`gemini-4-hydrogen-low`) for Telegram.

Uses the user's authenticated `agy` CLI over `--input-format stream-json`
(zero external API keys), preserves prompt-cache across turns, auto-rotates at
48k input tokens, unloads cleanly after idle, and auto-brakes below 10% quota.
"""

from __future__ import annotations

from collections import deque
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

DEFAULT_MODEL = "gemini-4-hydrogen-low"
ESCALATED_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_EFFORT = "low"
ESCALATED_EFFORT = "medium"
DEFAULT_AGENT = "jules-ops"
MAX_CONTEXT_TOKENS = 48_000
MAX_TURNS = 16
IDLE_UNLOAD_SEC = 2700.0
TURN_TIMEOUT_SEC = 45.0
MIN_QUOTA_PCT_FOR_LLM = 10

JULES_SYSTEM_PREAMBLE = (
    "You are Jules, a sharp Antigravity peer on Telegram (see jules-ops profile). "
    "Talk like a real human teammate using contractions, Oxford commas on 3+ lists, and varied phrasing without emojis, corporate filler, or em dashes. "
    "Answer in 1-4 crisp sentences from [STATE] only and admit gaps plainly. "
    "For requested or suggested actions, append one trailing tag: "
    '[[ACTION:{"type":"new|send|cancel|archive|unarchive|pin|unpin|rename|sleep_guard|mute|unmute|bedtime|set_pref|apply_preset|focus|remind|remember|forget|reset_prefs","target":"<project, none, 8-char id, pref key, hold|hold_nodisplay|allow|auto, or duration>","text":"<prompt, value, duration, or note>","model":"<optional flash|medium|pro|xhigh>"}]] '
    '(emit NO tag on hypotheticals, questions, negations, or jokes; for "tell <id> im going to bed", emit `send`, NOT `bedtime`; '
    'use "none" for a new chat with no project; "this project" for the current one; '
    "or [[ACTIONS:[...]]] for batches; keep raw `/skill` tokens intact inside [[ACTION:...]] and backticked in prose). "
    'For live external facts outside [STATE], emit only [[LOOKUP:{"web":"<search query>"}]].'
)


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


def extract_json_object(text: str) -> dict | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


class JulesWorker:
    """Manages a single warm `agy --input-format stream-json` process."""

    def __init__(
        self,
        plugin_data_dir: Path,
        quota_floor_fn=None,
        agy_bin: str | None = None,
        agent_name: str | None = DEFAULT_AGENT,
        idle_unload_sec: float = IDLE_UNLOAD_SEC,
        turn_timeout_sec: float = TURN_TIMEOUT_SEC,
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
        active_account_fn=None,
        min_quota_pct: int = MIN_QUOTA_PCT_FOR_LLM,
        max_turns: int = MAX_TURNS,
    ) -> None:
        self.plugin_data_dir = plugin_data_dir
        self.quota_floor_fn = quota_floor_fn
        self.active_account_fn = active_account_fn
        self.agy_bin = agy_bin or shutil.which("agy") or "agy"
        self.agent_name = agent_name
        self.idle_unload_sec = idle_unload_sec
        self.turn_timeout_sec = turn_timeout_sec
        self.model = model
        self.effort = effort
        self.min_quota_pct = max(0, min(50, int(min_quota_pct)))
        self.max_turns = max(4, min(64, int(max_turns)))

        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stdout_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=12)
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._initialized_persona = False
        self._turns = 0
        self._last_input_tokens = 0
        self._last_used_at = 0.0
        self._spawned_account: str | None = None
        self.last_skip_reason: str | None = None
        self.last_error: str | None = None

    def _spawn(self, use_agent: bool = True) -> bool:
        cwd = self.plugin_data_dir / "jules_cwd"
        cwd.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "DEVSTD_JULES_WORKER": "1"}
        cmd = [
            self.agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--disable-slash-commands",
            "--sandbox",
        ]
        if use_agent and self.agent_name:
            cmd.extend(["--agent", self.agent_name])
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(cwd),
                env=env,
                **_win_subprocess_kwargs(),
            )
        except Exception as exc:
            self.last_error = f"spawn_failed:{type(exc).__name__}"
            return False

        self._proc = proc
        self._stdout_q = queue.Queue()
        self._stderr_tail.clear()
        self._initialized_persona = False
        self._turns = 0
        self._last_input_tokens = 0
        self._spawned_account = self._current_active_account()

        def _pump() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    self._stdout_q.put(line)
            except Exception:
                pass
            finally:
                self._stdout_q.put(None)

        def _pump_err() -> None:
            try:
                if proc.stderr is not None:
                    for line in proc.stderr:
                        s = line.strip()
                        if s:
                            self._stderr_tail.append(s[:240])
            except Exception:
                pass

        self._reader_thread = threading.Thread(target=_pump, daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=_pump_err, daemon=True)
        self._stderr_thread.start()
        return True

    def _current_active_account(self) -> str | None:
        if callable(self.active_account_fn):
            try:
                acc = self.active_account_fn()
                return str(acc).strip() if acc else None
            except Exception:
                return None
        return None

    def _close_if_account_changed(self) -> None:
        if self._proc is None:
            return
        cur = self._current_active_account()
        if cur and self._spawned_account and cur != self._spawned_account:
            print(
                f"jules_worker resetting warm session for account switch ({self._spawned_account} -> {cur})",
                file=sys.stderr,
            )
            self.close()

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized_persona = False
        self._turns = 0
        self._last_input_tokens = 0
        self._spawned_account = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def reap_if_idle(self, now_monotonic: float | None = None) -> bool:
        now = now_monotonic if now_monotonic is not None else time.monotonic()
        with self._lock:
            if self._proc is not None and self._last_used_at > 0 and (now - self._last_used_at) > self.idle_unload_sec:
                self.close()
                return True
        return False

    def _can_use_llm(self) -> bool:
        if callable(self.quota_floor_fn):
            try:
                floor = self.quota_floor_fn()
                if isinstance(floor, (int, float)) and floor <= self.min_quota_pct:
                    self.last_skip_reason = f"quota_low:{int(floor)}%"
                    return False
            except Exception:
                pass
        self.last_skip_reason = None
        return True

    def prewarm(self) -> bool:
        """Spawn the warm `agy` process in advance (0 tokens spent) so first user turn skips 4-5s boot."""
        if not self._can_use_llm():
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self._close_if_account_changed()
            if self._proc is not None and self._proc.poll() is None:
                return True
            ok = self._spawn(use_agent=True)
            if ok:
                self._last_used_at = time.monotonic()
            return ok
        finally:
            self._lock.release()

    def ask(
        self,
        prompt_text: str,
        timeout: float | None = None,
        on_delta=None,
        lock_timeout: float | None = None,
        memory_text: str = "",
    ) -> str | None:
        if not self._can_use_llm():
            return None

        wait_sec = float(timeout if timeout is not None else self.turn_timeout_sec)
        acquired = self._lock.acquire(timeout=lock_timeout) if lock_timeout is not None else self._lock.acquire()
        if not acquired:
            self.last_skip_reason = "worker_busy"
            return None
        try:
            return self._ask_locked(prompt_text, wait_sec, on_delta=on_delta, memory_text=memory_text)
        finally:
            self._lock.release()

    def _ask_locked(self, prompt_text: str, wait_sec: float, on_delta=None, memory_text: str = "") -> str | None:
        """Send one turn to the warm subprocess, retrying once on a cold EOF crash."""
        for attempt in range(2):
            res, can_retry = self._ask_once(prompt_text, wait_sec, on_delta=on_delta, memory_text=memory_text)
            if res is not None or not can_retry or attempt > 0:
                return res
        return None

    def _ask_once(self, prompt_text: str, wait_sec: float, on_delta=None, memory_text: str = "") -> tuple[str | None, bool]:
        self.last_skip_reason = None
        self._close_if_account_changed()
        if (
            self._proc is not None
            and (
                self._proc.poll() is not None
                or self._turns >= MAX_TURNS
                or self._last_input_tokens >= MAX_CONTEXT_TOKENS
            )
        ):
            self.close()

        if self._proc is None:
            if not self._spawn(use_agent=True):
                return None, False

        if self._initialized_persona:
            full_prompt = prompt_text
        else:
            mem_block = f"\n\n[PERSISTENT MEMORY]\n{memory_text.strip()}\n[/PERSISTENT MEMORY]" if memory_text.strip() else ""
            full_prompt = f"{JULES_SYSTEM_PREAMBLE}{mem_block}\n\n{prompt_text}"
        payload = json.dumps({"event": "user", "message": {"content": full_prompt}}, ensure_ascii=False)
        try:
            assert self._proc is not None and self._proc.stdin is not None
            self._proc.stdin.write(payload + "\n")
            self._proc.stdin.flush()
        except Exception as exc:
            self.last_error = f"stdin_write:{type(exc).__name__}"
            self.close()
            return None, True

        acc_chunks: list[str] = []
        stream_done = False

        def _recovered_text() -> str | None:
            joined = "".join(acc_chunks).strip()
            if joined and (stream_done or len(joined) >= 24):
                return joined
            return None

        deadline = time.monotonic() + wait_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                rec = _recovered_text()
                if rec:
                    self.last_error = None
                    self._last_used_at = time.monotonic()
                    self.close()
                    return rec, False
                self.last_error = f"timeout:{int(wait_sec)}s"
                print(f"jules_worker timeout after {int(wait_sec)}s", file=sys.stderr)
                self.close()
                return None, False
            try:
                raw_line = self._stdout_q.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                if self._proc is None or self._proc.poll() is not None:
                    rec = _recovered_text()
                    if rec:
                        self.last_error = None
                        self._last_used_at = time.monotonic()
                        self.close()
                        return rec, False
                    self._record_proc_exit_error()
                    self.close()
                    return None, True
                continue

            if raw_line is None:
                rec = _recovered_text()
                if rec:
                    self.last_error = None
                    self._last_used_at = time.monotonic()
                    self.close()
                    return rec, False
                self._record_proc_exit_error()
                self.close()
                return None, True

            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue

            ev_name = ev.get("event")
            if ev_name == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "agent_response":
                    if su.get("state") == "DONE":
                        stream_done = True
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        acc_chunks.append(delta)
                        if callable(on_delta):
                            try:
                                on_delta("".join(acc_chunks))
                            except Exception:
                                pass
                continue

            if ev_name == "result":
                res = ev.get("result") or {}
                status = str(res.get("status") or "")
                usage = res.get("usage") or {}
                if isinstance(usage.get("input_tokens"), (int, float)):
                    self._last_input_tokens = int(usage["input_tokens"])
                self._turns += 1
                self._initialized_persona = True
                self._last_used_at = time.monotonic()
                if status != "SUCCESS":
                    rec = _recovered_text()
                    if rec:
                        self.last_error = None
                        return rec, False
                    self.last_error = f"status:{status or 'unknown'}"
                    print(f"jules_worker result non-success: {status}", file=sys.stderr)
                    self.close()
                    return None, False
                self.last_error = None
                text = str(res.get("response") or "").strip()
                return (text or _recovered_text()), False

    def _record_proc_exit_error(self) -> None:
        rc = self._proc.poll() if self._proc is not None else None
        tail = " | ".join(list(self._stderr_tail)[-3:])
        self.last_error = f"exit:{rc}" + (f" ({tail})" if tail else "")
        print(f"jules_worker process ended: {self.last_error}", file=sys.stderr)

    def chat(
        self,
        user_message: str,
        state_ctx: dict | None = None,
        on_delta=None,
        reply_to_text: str = "",
        reply_to_meta: dict | None = None,
        memory_text: str = "",
    ) -> str | None:
        if not state_ctx and not reply_to_text and not reply_to_meta:
            prompt = (
                f"Message: {user_message[:800]}\n"
                "Reply naturally and concisely in plain English without dumping session or system telemetry unless asked."
            )
            return self.ask(prompt, on_delta=on_delta, memory_text=memory_text)
        ctx_payload = dict(state_ctx or {})
        if reply_to_text:
            ctx_payload["replyToText"] = str(reply_to_text)[:1500]
        if isinstance(reply_to_meta, dict) and reply_to_meta:
            ctx_payload["replyToSession"] = reply_to_meta
        prompt = (
            f"[STATE]\n{json.dumps(ctx_payload, ensure_ascii=False)}\n[/STATE]\n\n"
            f"Message: {user_message[:800]}\n"
            "Answer directly from [STATE] in 1-4 crisp sentences without unnecessary reasoning."
        )
        return self.ask(prompt, on_delta=on_delta, memory_text=memory_text)

    def summarize_completion_report(self, raw_output: str, meta: dict | None = None) -> str | None:
        """Rewrite a desktop agent report into a warm, human Telegram peer update."""
        info = meta or {}
        header_ctx = json.dumps(
            {
                "title": str(info.get("title") or "")[:80],
                "project": str(info.get("project") or "general"),
                "stateTag": str(info.get("stateTag") or "done"),
                "activeWait": str(info.get("activeWait") or "")[:120],
            },
            ensure_ascii=False,
        )
        prompt = (
            "Rewrite the desktop agent output below into a casual, crisp Telegram update, like a sharp teammate giving a real status handoff in chat.\n"
            f"Context: {header_ctx}\n\n"
            "Rules:\n"
            "- Write 1-3 natural short paragraphs using contractions, Oxford commas on 3+ lists, and plain phrasing (use 2-4 `- ` bullets only when distinct findings/options actually need a list). No boilerplate headings like 'What Changed', 'Summary', or 'What's up:'.\n"
            "- Lead with outcomes, verification counts, real metrics, blockers, and the next decision or question.\n"
            "- Keep internal symbol names and long paths out of prose unless a failure hinges on one.\n"
            "- Plain Markdown only (**bold**, inline `code` sparingly for commands/numbers), zero emojis, and strictly zero em dashes.\n\n"
            f"Raw output:\n{str(raw_output or '')[:7000]}"
        )
        return self.ask(prompt, timeout=25.0, lock_timeout=1.5)

    def narrate_completion(self, comp_info: dict, state_ctx: dict) -> str | None:
        prompt = (
            f"[STATE]\n{json.dumps(state_ctx, ensure_ascii=False)}\n[/STATE]\n\n"
            f"A desktop session just wrapped a turn while the user's away:\n"
            f"Details: {json.dumps(comp_info, ensure_ascii=False)}\n"
            "Write a casual 1-2 sentence peer note naming the `title`, `id`, and `project`, "
            "plus what it finished (`responsePreview` or `prompt`), whether it passed or errored (never raw NO_TOOL_CALL), and any speed/ctx metric. Use Oxford commas and zero em dashes."
        )
        return self.ask(prompt, timeout=12.0, lock_timeout=1.0)

    def narrate_clarification(
        self,
        project: str,
        question_summary: str,
        options: list[str],
        title: str = "",
        subagent_label: str = "",
        kind: str = "question",
        questions: list[dict] | None = None,
    ) -> str | None:
        sess = f" ({title[:50]})" if title else ""
        who = f"{subagent_label} on `{project}`" if subagent_label else f"`{project}`"
        if kind == "permission":
            prompt = (
                f"{who}{sess} hit a permission prompt while the user's away:\n"
                f"{question_summary[:600]}\n"
                "Ask in 1-2 natural teammate sentences whether to allow once or block it, naming the exact command or file."
            )
            return self.ask(prompt, timeout=12.0, lock_timeout=0.5)
        if questions:
            q_lines = []
            for qi, q in enumerate(questions[:8]):
                qt = str(q.get("question") or "").strip()
                if qt:
                    q_lines.append(f"Q{qi + 1}: {qt[:120]}")
            q_preview = "\n".join(q_lines)[:800] or question_summary[:500]
            prompt = (
                f"{who}{sess} paused on {len(questions)} decision(s):\n"
                f"{q_preview}\n"
                "Write ONLY one natural, casual 1-sentence intro saying it's waiting for their call (the numbered choices appear right below, so don't repeat them). Zero em dashes."
            )
            return self.ask(prompt, timeout=12.0, lock_timeout=0.5)
        opts_txt = "; ".join(f"{i + 1}) {o[:60]}" for i, o in enumerate(options[:5])) if options else "free-text reply"
        prompt = (
            f"{who}{sess} paused waiting on a choice:\n"
            f"Question: {question_summary[:600]}\n"
            f"Options: {opts_txt}\n"
            "Summarize what decision is needed in 1-2 relaxed, direct sentences without adding unstated options or em dashes."
        )
        return self.ask(prompt, timeout=12.0, lock_timeout=0.5)

    def interpret_reply(
        self,
        question_summary: str,
        options: list[str],
        user_reply: str,
        questions: list[dict] | None = None,
    ) -> tuple[str, str] | None:
        """Convert user reply into (reply_to_user, crisp_decision_for_agent)."""
        if questions:
            q_blocks = []
            for qi, q in enumerate(questions[:8]):
                qt = str(q.get("question") or "").strip()
                opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
                opt_str = "; ".join(f"{oi + 1}) {o[:90]}" for oi, o in enumerate(opts[:8])) if opts else "free text"
                q_blocks.append(f"Q{qi + 1}: {qt[:180]}\n  Options: {opt_str}")
            context_block = "\n".join(q_blocks)[:2400]
        else:
            opts_txt = "; ".join(f"{i + 1}) {o[:80]}" for i, o in enumerate(options[:6])) if options else "no fixed options"
            context_block = f"Question: {question_summary[:600]}\nOptions: {opts_txt}"
        prompt = (
            f"{context_block}\n"
            f"User reply: {user_reply[:600]}\n\n"
            "Map the user's reply to each question cleanly (using exact option text when chosen, or their custom instruction).\n"
            "Return ONLY valid JSON:\n"
            '{"reply_to_user": "one short, varied, casual confirmation sentence (use Oxford comma on 3+ picks, never use em dashes)", '
            '"decision_summary": "unambiguous per-question instruction for the coding agent"}'
        )
        out = self.ask(prompt, timeout=12.0)
        parsed = extract_json_object(out or "")
        if not parsed:
            return None
        reply_user = str(parsed.get("reply_to_user") or "").strip()
        decision = str(parsed.get("decision_summary") or "").strip()
        if not decision:
            return None
        return reply_user or f"Got it, passing along: {decision[:100]}", decision


def run_self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        p_dir = Path(tmp)
        # 1. Quota brake blocks LLM call when active account floor <= 10%.
        low_worker = JulesWorker(p_dir, quota_floor_fn=lambda: 8)
        assert low_worker.ask("hello") is None
        assert low_worker.last_skip_reason == "quota_low:8%"

        # 2. Fake stream-json subprocess tests multi-turn state, caching turn tracking, and JSON parsing.
        script = p_dir / "fake_agy.py"
        script.write_text(
            "import json, sys\n"
            "print(json.dumps({'event':'init','init':{}}), flush=True)\n"
            "turns = 0\n"
            "for line in sys.stdin:\n"
            "  ev = json.loads(line)\n"
            "  turns += 1\n"
            "  txt = ev['message']['content']\n"
            "  resp = json.dumps({'reply_to_user':'cool, merging now','decision_summary':'Option 1: Merge branch'}) if 'decision_summary' in txt else f'yo all good (turn {turns})'\n"
            "  if 'decision_summary' not in txt:\n"
            "    print(json.dumps({'event':'step_update','step_update':{'step_type':'agent_response','state':'ACTIVE','text_delta':'yo '}}), flush=True)\n"
            "    print(json.dumps({'event':'step_update','step_update':{'step_type':'agent_response','state':'DONE','text_delta':f'all good (turn {turns})'}}), flush=True)\n"
            "  print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':resp,'usage':{'input_tokens':19000 + turns*500,'cache_read_tokens':18000}}}), flush=True)\n",
            encoding="utf-8",
        )
        worker = JulesWorker(p_dir, quota_floor_fn=lambda: 75, agy_bin=sys.executable)
        # Override _spawn to execute fake stream-json script directly without calling real agy.
        def _fake_spawn(use_agent: bool = True) -> bool:
            proc = subprocess.Popen(
                [sys.executable, str(script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
            worker._proc = proc
            worker._stdout_q = queue.Queue()
            worker._initialized_persona = False
            worker._turns = 0
            worker._last_input_tokens = 0

            def _pump() -> None:
                assert proc.stdout is not None
                for l in proc.stdout:
                    worker._stdout_q.put(l)
                worker._stdout_q.put(None)

            worker._reader_thread = threading.Thread(target=_pump, daemon=True)
            worker._reader_thread.start()
            return True

        worker._spawn = _fake_spawn  # type: ignore[method-assign]
        try:
            deltas: list[str] = []
            r1 = worker.chat("yo what is running", {"activeAccount": "crift", "running": []}, on_delta=deltas.append)
            assert r1 == "yo all good (turn 1)"
            assert deltas == ["yo ", "yo all good (turn 1)"]
            assert worker._initialized_persona is True and worker._turns == 1

            r2 = worker.narrate_completion({"project": "demo"}, {"activeAccount": "crift"})
            assert r2 == "yo all good (turn 2)"

            parsed = worker.interpret_reply("Merge?", ["Merge", "Keep"], "yeah merge it")
            assert parsed == ("cool, merging now", "Option 1: Merge branch")

            # Stream recovery returns streamed chunks even if final result text is empty.
            rep = worker.summarize_completion_report("Long table output " + ("x" * 100), {"title": "Demo", "project": "p1"})
            assert rep == "yo all good (turn 4)"

            # Non-blocking lock_timeout skips fast when worker is busy.
            worker._lock.acquire()
            try:
                assert worker.narrate_clarification("demo", "Proceed?", ["Yes"], title="Task A") is None
                assert worker.last_skip_reason == "worker_busy"
            finally:
                worker._lock.release()

            # Simulate stream followed by premature EOF without result event -> recovers streamed text cleanly.
            eof_script = p_dir / "eof_agy.py"
            eof_script.write_text(
                "import json, sys\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'event':'step_update','step_update':{'step_type':'agent_response','state':'ACTIVE','text_delta':'Streamed partial answer '}}), flush=True)\n"
                "print(json.dumps({'event':'step_update','step_update':{'step_type':'agent_response','state':'DONE','text_delta':'ready for delivery.'}}), flush=True)\n",
                encoding="utf-8",
            )
            worker.close()
            def _eof_spawn(use_agent: bool = True) -> bool:
                proc = subprocess.Popen(
                    [sys.executable, str(eof_script)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                )
                worker._proc = proc
                worker._stdout_q = queue.Queue()
                worker._initialized_persona = False
                worker._turns = 0
                worker._last_input_tokens = 0
                def _pump() -> None:
                    assert proc.stdout is not None
                    for l in proc.stdout:
                        worker._stdout_q.put(l)
                    worker._stdout_q.put(None)
                worker._reader_thread = threading.Thread(target=_pump, daemon=True)
                worker._reader_thread.start()
                return True
            worker._spawn = _eof_spawn  # type: ignore[method-assign]
            assert worker.prewarm() is True
            recovered = worker.ask("recover test", memory_text="- Prefer concise pytest checks")
            assert recovered == "Streamed partial answer ready for delivery."

            # Cold EOF crash before chunks triggers one automatic subprocess retry and succeeds.
            retry_calls = {"n": 0}
            flaky_script = p_dir / "flaky_agy.py"
            flaky_script.write_text(
                "import json, sys\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'recovered after retry','usage':{'input_tokens':1200}}}), flush=True)\n",
                encoding="utf-8",
            )
            dead_script = p_dir / "dead_agy.py"
            dead_script.write_text("import sys; sys.exit(1)\n", encoding="utf-8")

            def _retry_spawn(use_agent: bool = True) -> bool:
                retry_calls["n"] += 1
                target_py = dead_script if retry_calls["n"] == 1 else flaky_script
                proc = subprocess.Popen(
                    [sys.executable, str(target_py)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                )
                worker._proc = proc
                worker._stdout_q = queue.Queue()
                worker._initialized_persona = False
                worker._turns = 0
                worker._last_input_tokens = 0
                def _pump() -> None:
                    assert proc.stdout is not None
                    for l in proc.stdout:
                        worker._stdout_q.put(l)
                    worker._stdout_q.put(None)
                worker._reader_thread = threading.Thread(target=_pump, daemon=True)
                worker._reader_thread.start()
                return True

            worker.close()
            worker._spawn = _retry_spawn  # type: ignore[method-assign]
            assert worker.ask("retry test") == "recovered after retry"
            assert retry_calls["n"] == 2

            # Account switch closes stale warm worker so next turn respawns on the new active account.
            acct_state = {"active": "crift", "spawns": []}

            def _acct_spawn(use_agent: bool = True) -> bool:
                acct_state["spawns"].append(acct_state["active"])
                proc = subprocess.Popen(
                    [sys.executable, str(flaky_script)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                )
                worker._proc = proc
                worker._stdout_q = queue.Queue()
                worker._initialized_persona = False
                worker._turns = 0
                worker._last_input_tokens = 0
                worker._spawned_account = acct_state["active"]
                def _pump() -> None:
                    assert proc.stdout is not None
                    for l in proc.stdout:
                        worker._stdout_q.put(l)
                    worker._stdout_q.put(None)
                worker._reader_thread = threading.Thread(target=_pump, daemon=True)
                worker._reader_thread.start()
                return True

            worker.close()
            worker.active_account_fn = lambda: acct_state["active"]
            worker._spawn = _acct_spawn  # type: ignore[method-assign]
            assert worker.ask("turn on crift") == "recovered after retry"
            acct_state["active"] = "vendetta"
            assert worker.ask("turn on vendetta") == "recovered after retry"
            assert acct_state["spawns"] == ["crift", "vendetta"]
        finally:
            worker.close()

    print("jules_worker.py self-test: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_self_test())
