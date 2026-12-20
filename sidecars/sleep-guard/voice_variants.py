#!/usr/bin/env python3
"""Humanized /sepia response variants, column-0 scan glyphs, and plural/list helpers."""

from __future__ import annotations

import html
import re
import secrets
import threading

CIRCLED_DIGITS = ("①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧")
_VARIANT_LOCK = threading.Lock()
_LAST_VARIANT_IDX: dict[str, int] = {}


def pick_variant(bucket: str, variants: tuple[str, ...], **fmt) -> str:
    """Pick a random template without repeating the previous pick in the same bucket."""
    if not variants:
        return ""
    n = len(variants)
    with _VARIANT_LOCK:
        prev = _LAST_VARIANT_IDX.get(bucket, -1)
        if n == 1:
            idx = 0
        else:
            candidates = [i for i in range(n) if i != prev]
            idx = candidates[secrets.randbelow(len(candidates))]
        _LAST_VARIANT_IDX[bucket] = idx
    tpl = variants[idx]
    return tpl.format(**fmt) if fmt else tpl


def format_count(count: int | float, singular: str, plural: str | None = None) -> str:
    n = int(count)
    noun = singular if n == 1 else (plural or f"{singular}s")
    return f"{n} {noun}"


def format_oxford_list(items: list[str]) -> str:
    clean = [str(x).strip() for x in items if str(x).strip()]
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    if len(clean) == 2:
        return f"{clean[0]} and {clean[1]}"
    return f"{', '.join(clean[:-1])}, and {clean[-1]}"


def circled_num(one_based: int) -> str:
    return CIRCLED_DIGITS[one_based - 1] if 1 <= one_based <= len(CIRCLED_DIGITS) else f"{one_based}."


def clip_action_preview(text: str, max_len: int = 32) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= max_len:
        return s
    cut = s[: max_len - 1].rsplit(" ", 1)[0]
    if len(cut) < max_len // 2:
        cut = s[: max_len - 1]
    return f"{cut}…"


def strip_rec_tag(opt: str) -> tuple[str, bool]:
    s = str(opt or "").strip()
    m = re.match(r"^\(recommended\)\s*[:-]?\s*(.*)$", s, re.IGNORECASE)
    if m:
        return m.group(1).strip(), True
    return s, False


# Aliases kept for internal/compatibility imports.
_CIRCLED_DIGITS = CIRCLED_DIGITS
_pick_variant = pick_variant
_format_oxford_list = format_oxford_list
_circled_num = circled_num
_clip_action_preview = clip_action_preview
_strip_rec_tag = strip_rec_tag


# ---------------------------------------------------------------------------
# Confirmation & interactive prompt variants (✓ done/ok, ◈ waiting, ✕ stop, · idle)
# ---------------------------------------------------------------------------

_V_PICK_SINGLE = (
    "✓ Got it, {choice} it is{colon_opt}.",
    "✓ Locked in {choice}{paren_opt}.",
    "✓ Went with {choice}{colon_opt}.",
    "✓ Alright, picking {choice}{paren_opt}.",
    "✓ Done, went ahead with {choice}{paren_opt}.",
    "✓ Cool, selected {choice}{colon_opt}.",
    "✓ Sent {choice} back to it{paren_opt}.",
    "✓ {choice} is locked in{paren_opt}.",
    "✓ Told it to go with {choice}{paren_opt}.",
    "✓ Picked {choice} for that one{paren_opt}.",
    "✓ Passed {choice} along{colon_opt}.",
    "✓ Sounds good, rolled with {choice}{paren_opt}.",
)

_V_PICK_MULTI_HEAD = (
    "✓ Got it: {items}.",
    "✓ Locked those in ({items}).",
    "✓ All set, sent {items}.",
    "✓ Done, went with {items}.",
    "✓ Sent those over: {items}.",
    "✓ Alright, applied {items}.",
    "✓ Cool, passed along {items}.",
    "✓ Handled that: {items}.",
    "✓ Picked {items} for it.",
    "✓ Passed your picks through ({items}).",
)

_V_PARTIAL_SAVE = (
    "◈ Got that down. Still need {missing} (tap below or reply with it).",
    "◈ Saved those, just missing {missing} now.",
    "◈ Marked that one. Waiting on {missing} next.",
    "◈ Checked off what you sent, still need {missing}.",
    "◈ Logged that pick. Drop {missing} whenever you're ready.",
    "◈ Holding onto those. Send {missing} when you've got it.",
    "◈ Noted. Just need {missing} to finish up.",
    "◈ That part's saved, still waiting on {missing}.",
    "◈ Got that piece. Missing {missing} now.",
    "◈ Nice, logged it. What about {missing}?",
)

_V_QOTHER_ASK = (
    "◈ What do you want to put for <b>{qi}</b> (<i>{question}</i>)? Just reply with it.",
    "◈ Type what you want for <b>{qi}</b> (<i>{question}</i>) and send it here.",
    "◈ Go ahead and reply with your custom pick for <b>{qi}</b> (<i>{question}</i>).",
    "◈ What should I pass for <b>{qi}</b> (<i>{question}</i>)?",
    "◈ Drop your own answer for <b>{qi}</b> (<i>{question}</i>) right here.",
    "◈ Send whatever text you want for <b>{qi}</b> (<i>{question}</i>).",
    "◈ What's your call for <b>{qi}</b> (<i>{question}</i>)?",
    "◈ Alright, write out your pick for <b>{qi}</b> (<i>{question}</i>).",
    "◈ Reply with custom text for <b>{qi}</b> (<i>{question}</i>) and I'll send it.",
    "◈ Waiting on your text for <b>{qi}</b> (<i>{question}</i>).",
)

_V_PERM_ALLOW = (
    "✓ Allowed once, letting it run.",
    "✓ Green-lit, running it now.",
    "✓ Got it, allowed once.",
    "✓ Approved once, letting it go through.",
    "✓ Go-ahead sent, it's running.",
    "✓ Alright, unlocked that one.",
    "✓ Letting it run.",
    "✓ Cool, approved once.",
    "✓ Passed the ok through.",
    "✓ Done, gave it the green light.",
)

_V_PERM_DENY = (
    "✕ Blocked it.",
    "✕ Denied, keeping that stopped.",
    "✕ Stopped that from running.",
    "✕ Nope, kept it blocked.",
    "✕ Denied once, leaving it off limits.",
    "✕ Kept the guard up.",
    "✕ Said no, it won't run that.",
    "✕ Held that back.",
    "✕ Shut that down cleanly.",
    "✕ Left it blocked.",
)

_V_CANCEL_PROMPT = (
    "✕ Dismissed that prompt.",
    "✕ Closed that question out.",
    "✕ Cancelled it, moving on.",
    "✕ Scrapped that prompt.",
    "✕ Alright, backed out of that prompt.",
    "✕ Dropped it.",
    "✕ Tossed that question aside.",
    "✕ Cleared that prompt off the screen.",
    "✕ Done, cancelled the ask.",
    "✕ Skipped it, back to idle.",
)

_V_STALE_PROMPT = (
    "· Already handled (or expired).",
    "· That one's already closed.",
    "· Looks like that prompt already wrapped up.",
    "· Nothing left open on that one.",
    "· Too late on that card, it's already done.",
    "· That one was answered or dismissed already.",
    "· Already cleared out.",
    "· Old button, nothing waiting there anymore.",
    "· Already moved past that prompt.",
    "· Session already wrapped that up.",
)

_V_DESKTOP_WAIT_OPEN = (
    "◈ Looks like {proj} has been waiting on you for {mins}m. Answer here or cancel:",
    "◈ {proj} paused {mins}m ago for your call:",
    "◈ Desktop prompt in {proj} has been sitting for {mins}m:",
    "◈ Hey, {proj} stopped {mins}m back waiting on your input:",
    "◈ {proj} has a dialog open on desktop ({mins}m). Answer here or close it:",
    "◈ Still waiting on your answer in {proj} ({mins}m on desktop):",
    "◈ Saw {proj} sitting at a question for {mins}m. Pick below or cancel:",
    "◈ Quick heads-up: {proj} paused {mins}m ago for input:",
    "◈ Open prompt in {proj} ({mins}m old), handle it here if you want:",
    "◈ {proj} is parked on a question ({mins}m). Your call:",
)

_V_DESKTOP_PERM_WAIT = (
    "◈ Heads up, {noun} {who} has been waiting {mins}m:\n{summary}\n\nOpen on desktop, so you can click there or use Remote Control.",
    "◈ {who} hit {noun} {mins}m ago and is still waiting:\n{summary}\n\nAnswer on desktop or Remote Control when you're back.",
    "◈ Waiting {mins}m on {noun} {who}:\n{summary}\n\nIt's already up on your desktop (or Remote Control).",
    "◈ Still parked {mins}m for {noun} {who}:\n{summary}\n\nNeeds an allow/deny tap on desktop or Remote Control.",
    "◈ Saw {noun} sitting {mins}m {who}:\n{summary}\n\nHandle it on your desktop screen or Remote Control.",
    "◈ {who} paused {mins}m back for {noun}:\n{summary}\n\nDesktop dialog is open if you want to clear it.",
    "◈ Quick ping: {noun} {who} hasn't moved in {mins}m:\n{summary}\n\nTap through on desktop or Remote Control.",
    "◈ {noun} {who} is still sitting open ({mins}m):\n{summary}\n\nNeeds your call on desktop or Remote Control.",
    "◈ Looks like {who} has been waiting {mins}m on {noun}:\n{summary}\n\nClear it on desktop or in Remote Control.",
    "◈ Hanging on {noun} {who} for {mins}m now:\n{summary}\n\nWaiting on your desktop or Remote Control tap.",
)

_V_NATIVE_WAIT = (
    "◈ <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) has been waiting on desktop confirmation for ~{mins}m:",
    "◈ Desktop prompt in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) has been sitting for ~{mins}m:",
    "◈ <code>{proj}</code> (<code>{sid}</code>) hit a confirmation dialog ~{mins}m ago and hasn't moved:",
    "◈ Looks like <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) needs a click on desktop (~{mins}m):",
    "◈ Waiting on a local confirmation in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) for ~{mins}m:",
    "◈ Hey, <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) parked on a confirmation ~{mins}m ago:",
    "◈ Desktop approval needed in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>), sitting ~{mins}m:",
    "◈ <code>{sid}</code> (<b>{title}</b>) paused on a desktop prompt ~{mins}m back:",
    "◈ Still waiting for a confirmation tap in <code>{proj}</code> (<code>{sid}</code>, ~{mins}m):",
    "◈ <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) stopped for a confirmation (~{mins}m):",
)

_V_LONG_RUNNING = (
    "▸ Heads up, <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) is still running <code>{cmd}</code> (~{mins}m). Probably compiling or testing.",
    "▸ <code>{cmd}</code> in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) has been chewing for ~{mins}m now.",
    "▸ Still busy in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) on <code>{cmd}</code> (~{mins}m).",
    "▸ Just a note: <code>{cmd}</code> in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) has been going ~{mins}m.",
    "▸ <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) hasn't wrapped <code>{cmd}</code> yet (~{mins}m elapsed).",
    "▸ Long command in <code>{proj}</code> (<code>{sid}</code>): <code>{cmd}</code> is still active at ~{mins}m.",
    "▸ FYI, <code>{sid}</code> (<b>{title}</b>) is ~{mins}m deep into <code>{cmd}</code>.",
    "▸ Running steady (or slow) in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>): <code>{cmd}</code> (~{mins}m).",
    "▸ <code>{cmd}</code> is taking a while in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>), currently at ~{mins}m.",
    "▸ Quick check: <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) has been on <code>{cmd}</code> for ~{mins}m.",
)

_V_STALLED = (
    "✕ <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) might be hung, nothing new in ~{mins}m ({last}).",
    "✕ <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) hasn't moved in ~{mins}m ({last}). Inspect, nudge, or stop it?",
    "✕ No progress in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) for ~{mins}m ({last}).",
    "✕ Looks stalled in <code>{proj}</code> (<code>{sid}</code>, <b>{title}</b>): ~{mins}m quiet ({last}).",
    "✕ <code>{sid}</code> (<b>{title}</b>) has been silent for ~{mins}m ({last}). Worth a look?",
    "✕ Might be stuck in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>): ~{mins}m idle ({last}).",
    "✕ Quiet for ~{mins}m in <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) ({last}).",
    "✕ Think <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) froze up (~{mins}m, {last}).",
    "✕ Still zero activity in <code>{sid}</code> (<b>{title}</b>) after ~{mins}m ({last}).",
    "✕ Flagging <b>{title}</b> (<code>{proj}</code>, <code>{sid}</code>) as a possible stall, ~{mins}m with nothing new ({last}).",
)

_V_NUDGE_ACK = (
    "✓ Nudged <code>{sid}</code> to check if it's stuck.",
    "✓ Pinged <code>{sid}</code> to inspect the stall and report back.",
    "✓ Sent a stall check into <code>{sid}</code>.",
    "✓ Tapped <code>{sid}</code> on the shoulder to see if it's hung.",
    "✓ Poked <code>{sid}</code> about the idle command.",
    "✓ Gave <code>{sid}</code> a nudge to check status or recover.",
    "✓ Dropped a reminder in <code>{sid}</code> to check why it's sitting.",
    "✓ Told <code>{sid}</code> it might be stalled and asked for status.",
    "✓ Pinged <code>{sid}</code>, let's see if it wakes up.",
    "✓ Sent a nudge to <code>{sid}</code>.",
)

_V_ACTION_SEND = (
    "✓ Sent that over{media} to <code>{sid}</code> (<b>{title}</b>).",
    "✓ Passed that along{media} to <code>{sid}</code> (<b>{title}</b>).",
    "✓ Dropped that{media} into <code>{sid}</code> (<b>{title}</b>).",
    "✓ Forwarded{media} to <code>{sid}</code> (<b>{title}</b>).",
    "✓ Pushed that{media} to <code>{sid}</code> (<b>{title}</b>).",
    "✓ Handed that{media} over to <code>{sid}</code> (<b>{title}</b>).",
    "✓ Queued that{media} up in <code>{sid}</code> (<b>{title}</b>).",
    "✓ Delivered{media} to <code>{sid}</code> (<b>{title}</b>).",
    "✓ Put that{media} into <code>{sid}</code> (<b>{title}</b>).",
    "✓ Got it{media} into <code>{sid}</code> (<b>{title}</b>).",
)

_V_ACTION_NEW = (
    "▸ Spun up <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Kicked off <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Started <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Opened <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Launched <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Fired up <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Created <code>{sid}</code>{media} in <b>{proj}</b>: {body}",
    "▸ Got <code>{sid}</code>{media} rolling in <b>{proj}</b>: {body}",
    "▸ Set <code>{sid}</code>{media} loose in <b>{proj}</b>: {body}",
    "▸ New session <code>{sid}</code>{media} in <b>{proj}</b> is up: {body}",
)

_V_ACTION_CANCEL = (
    "✕ Stopped <code>{sid}</code> (<b>{title}</b>).",
    "✕ Cancelled <code>{sid}</code> (<b>{title}</b>).",
    "✕ Killed the run on <code>{sid}</code> (<b>{title}</b>).",
    "✕ Pulled the plug on <code>{sid}</code> (<b>{title}</b>).",
    "✕ Aborted <code>{sid}</code> (<b>{title}</b>).",
    "✕ Halted <code>{sid}</code> (<b>{title}</b>).",
    "✕ Cut off <code>{sid}</code> (<b>{title}</b>).",
    "✕ Shut down the active run in <code>{sid}</code> (<b>{title}</b>).",
    "✕ Stopped the turn in <code>{sid}</code> (<b>{title}</b>).",
    "✕ Called off <code>{sid}</code> (<b>{title}</b>).",
)

_V_COMPACTED = (
    "◈ <b>{label}</b> just compacted ({prev_pct}% down to {new_pct}%):",
    "◈ Context compacted in <b>{label}</b>, trimmed from {prev_pct}% to {new_pct}%:",
    "◈ <b>{label}</b> trimmed its window down ({prev_pct}% -> {new_pct}%):",
    "◈ Auto-compacted <b>{label}</b> so there's room again ({prev_pct}% -> {new_pct}%):",
    "◈ <b>{label}</b> ran a context compaction ({prev_pct}% down to {new_pct}%):",
    "◈ Cleaned up the window in <b>{label}</b> ({prev_pct}% -> {new_pct}%):",
    "◈ <b>{label}</b> dropped older turns and compacted to {new_pct}%:",
    "◈ Heads up, <b>{label}</b> compacted from {prev_pct}% down to {new_pct}%:",
    "◈ Fresh headroom in <b>{label}</b> after compacting ({prev_pct}% -> {new_pct}%):",
    "◈ <b>{label}</b> hit compaction and shrunk back to {new_pct}%:",
    "◈ Shrunk the context in <b>{label}</b> from {prev_k}k to {new_k}k tokens:",
    "◈ <b>{label}</b> squeezed its context window down to {new_pct}%:",
)

_V_HIGH_CONTEXT = (
    "◈ <b>{label}</b> is getting tight on context ({pct}%, compaction soon):",
    "◈ Heads up, <b>{label}</b> is at {pct}% context now:",
    "◈ Window is filling up in <b>{label}</b> ({pct}%, probably compacting shortly):",
    "◈ <b>{label}</b> just crossed {pct}% context:",
    "◈ Getting crowded in <b>{label}</b> ({pct}% used):",
    "◈ Context is nearly full in <b>{label}</b> ({pct}%), expect compaction soon:",
    "◈ Quick note, <b>{label}</b> is sitting at {pct}% context:",
    "◈ Running high on context in <b>{label}</b> ({pct}%):",
    "◈ <b>{label}</b> doesn't have much context headroom left ({pct}%):",
    "◈ Nearly topped out in <b>{label}</b> at {pct}% context:",
)

_V_COMP_DONE = (
    "✓ <b>{title}</b> in {proj} is done.",
    "✓ Wrapped up <b>{title}</b> in {proj}.",
    "✓ <b>{title}</b> ({proj}) finished up.",
    "✓ Finished <b>{title}</b> in {proj}.",
    "✓ <b>{title}</b> in {proj} wrapped its turn.",
    "✓ Done with <b>{title}</b> over in {proj}.",
    "✓ <b>{title}</b> in {proj} is all wrapped.",
    "✓ That turn in <b>{title}</b> ({proj}) finished.",
    "✓ <b>{title}</b> in {proj} came back done.",
    "✓ <b>{title}</b> ({proj}) is back and idle.",
    "✓ Knocked out that turn in <b>{title}</b> ({proj}).",
    "✓ All done on <b>{title}</b> in {proj}.",
)

_V_COMP_WAIT_SUB = (
    "◈ <b>{title}</b> in {proj} is waiting on subagents.",
    "◈ <b>{title}</b> ({proj}) handed work off and is waiting on subagents.",
    "◈ Parked <b>{title}</b> in {proj} while subagents finish.",
    "◈ <b>{title}</b> in {proj} paused to let its subagents wrap up.",
    "◈ Waiting on background subagents in <b>{title}</b> ({proj}).",
    "◈ <b>{title}</b> in {proj} is holding for subagent results.",
    "◈ <b>{title}</b> ({proj}) spun up subagents and is waiting on them.",
    "◈ Sitting tight in <b>{title}</b> ({proj}) until subagents report back.",
    "◈ <b>{title}</b> in {proj} is paused for subagent handoffs.",
    "◈ Subagents are still running for <b>{title}</b> in {proj}.",
)

_V_COMP_WAIT_TASK = (
    "◈ <b>{title}</b> in {proj} paused ({wait}).",
    "◈ <b>{title}</b> ({proj}) is waiting on {wait}.",
    "◈ Holding in <b>{title}</b> in {proj} for {wait}.",
    "◈ <b>{title}</b> ({proj}) parked for now ({wait}).",
    "◈ Still waiting in <b>{title}</b> in {proj}: {wait}.",
    "◈ <b>{title}</b> in {proj} is hanging tight on {wait}.",
    "◈ Paused <b>{title}</b> ({proj}) on {wait}.",
    "◈ <b>{title}</b> in {proj} stepped back for {wait}.",
    "◈ Waiting around in <b>{title}</b> ({proj}) ({wait}).",
    "◈ <b>{title}</b> in {proj} isn't done yet ({wait}).",
)

_V_COMP_ERR = (
    "✕ <b>{title}</b> in {proj} {why}.",
    "✕ Heads up, <b>{title}</b> ({proj}) {why}.",
    "✕ <b>{title}</b> in {proj} bailed early because it {why}.",
    "✕ Looks like <b>{title}</b> ({proj}) {why}.",
    "✕ Ran into a stop in <b>{title}</b> ({proj}): it {why}.",
    "✕ <b>{title}</b> in {proj} couldn't keep going ({why}).",
    "✕ Cut short in <b>{title}</b> ({proj}), it {why}.",
    "✕ <b>{title}</b> in {proj} tapped out early ({why}).",
    "✕ Hit a snag on <b>{title}</b> ({proj}): {why}.",
    "✕ Stopped short in <b>{title}</b> in {proj} ({why}).",
)

_V_LOW_QUOTA = (
    "◈ Quota's getting low on <b>{acc}</b> ({lvl}):",
    "◈ Heads up, <b>{acc}</b> is running thin ({lvl}):",
    "◈ <b>{acc}</b> doesn't have much quota left ({lvl}):",
    "◈ Running low on <b>{acc}</b> ({lvl}) right now:",
    "◈ You're burning down <b>{acc}</b> ({lvl}):",
    "◈ Quick quota check on <b>{acc}</b> ({lvl}), it's dipping low:",
    "◈ <b>{acc}</b> is getting close to empty ({lvl}):",
    "◈ Might want to watch <b>{acc}</b> ({lvl}), quota is low:",
    "◈ Low headroom left on <b>{acc}</b> ({lvl}):",
    "◈ <b>{acc}</b> is getting tight on quota ({lvl}):",
)

_V_LOW_BATTERY = (
    "✕ <b>Battery is at {pct}% ({lvl})</b>\n• Unplugged with active sessions running, so Sleep Guard will let it sleep at <code>15%</code>.",
    "✕ <b>Running low on battery ({pct}% {lvl})</b>\n• You're off AC with work running. Sleep Guard steps aside at <code>15%</code>.",
    "✕ <b>Heads up, battery's down to {pct}% ({lvl})</b>\n• Active runs are still going unplugged (Sleep Guard drops the lock at <code>15%</code>).",
    "✕ <b>Laptop's at {pct}% ({lvl}) on battery</b>\n• Sessions are keeping it awake until it hits the <code>15%</code> safety floor.",
    "✕ <b>Battery dipped to {pct}% ({lvl})</b>\n• Might want a charger soon, because Sleep Guard stops holding at <code>15%</code>.",
    "✕ <b>Unplugged at {pct}% ({lvl})</b>\n• Sleep Guard is still keeping the machine awake, but it'll allow sleep at <code>15%</code>.",
    "✕ <b>Quick power warning: {pct}% ({lvl})</b>\n• Running on battery with open turns. Safety cutoff is <code>15%</code>.",
    "✕ <b>Battery's getting thin ({pct}% {lvl})</b>\n• Still holding the wake lock for active sessions down to <code>15%</code>.",
    "✕ <b>Down to {pct}% battery ({lvl})</b>\n• Plug in if you can; Sleep Guard lets Windows sleep once it hits <code>15%</code>.",
    "✕ <b>Power check: {pct}% ({lvl})</b>\n• Unplugged with sessions active, and it'll sleep at <code>15%</code> to protect the battery.",
)

_V_BRIEF_OPEN = (
    "▸ Here's a quick recap of what's going on:",
    "▸ Quick snapshot of where things stand:",
    "▸ Here's where everything's at right now:",
    "▸ Catching you up on the current state:",
    "▸ Here's what's moving right now:",
    "▸ Quick rundown of your active sessions and quota:",
    "▸ State of play right now:",
    "▸ Here's a fast look at what's active:",
    "▸ Current status across your sessions:",
    "▸ Here's the latest snapshot:",
)

_V_MORNING_CATCHUP = (
    "▸ <b>Morning catch-up ({items_phrase})</b>",
    "▸ <b>Here's what finished while you were out ({items_phrase})</b>",
    "▸ <b>Overnight recap ({items_phrase})</b>",
    "▸ <b>Morning rundown, {items_phrase} wrapped overnight</b>",
    "▸ <b>Quiet window ended ({items_phrase})</b>",
    "▸ <b>Back online: {items_phrase} from overnight</b>",
    "▸ <b>Quick morning digest ({items_phrase})</b>",
    "▸ <b>Overnight updates ({items_phrase})</b>",
    "▸ <b>Morning summary for {items_phrase}</b>",
    "▸ <b>What happened overnight ({items_phrase})</b>",
)

_V_ACTION_ANNOTATE = (
    "✓ {verb} <code>{sid}</code> (<b>{title}</b>).",
    "✓ Done, {verb_low} <code>{sid}</code> (<b>{title}</b>).",
    "✓ Got it, {verb_low} <b>{title}</b> (<code>{sid}</code>).",
    "✓ Cool, <code>{sid}</code> (<b>{title}</b>) is {state_adj}.",
    "✓ Updated <b>{title}</b> (<code>{sid}</code>): {state_adj}.",
    "✓ Marked <code>{sid}</code> (<b>{title}</b>) as {state_adj}.",
    "✓ Alright, <code>{sid}</code> is {state_adj} now (<b>{title}</b>).",
    "✓ {verb} <b>{title}</b> (<code>{sid}</code>) for you.",
    "✓ Set <code>{sid}</code> (<b>{title}</b>) to {state_adj}.",
    "✓ Switched <code>{sid}</code> (<b>{title}</b>) to {state_adj}.",
)

_V_ACTION_RENAME = (
    "✓ Renamed <code>{sid}</code> to <b>{new_title}</b>.",
    "✓ Changed <code>{sid}</code>'s title to <b>{new_title}</b>.",
    "✓ Updated the title on <code>{sid}</code> to <b>{new_title}</b>.",
    "✓ Got it, <code>{sid}</code> is called <b>{new_title}</b> now.",
    "✓ Done, retitled <code>{sid}</code> to <b>{new_title}</b>.",
    "✓ Switched <code>{sid}</code>'s name to <b>{new_title}</b>.",
    "✓ Locked in the new title for <code>{sid}</code>: <b>{new_title}</b>.",
    "✓ Alright, <b>{new_title}</b> is the name on <code>{sid}</code> now.",
    "✓ Cool, renamed <code>{sid}</code> over to <b>{new_title}</b>.",
    "✓ Labeled <code>{sid}</code> as <b>{new_title}</b>.",
)

_V_ACT_NO = (
    "✕ Cancelled that.",
    "✕ Skipped it.",
    "✕ Alright, didn't touch it.",
    "✕ Left it alone.",
    "✕ Called that off.",
    "✕ No changes made.",
    "✕ Dropped the action.",
    "✕ Cool, held off on that.",
    "✕ Cancelled, nothing sent.",
    "✕ Backed out of that one.",
)

_V_REMIND_SET = (
    "✓ Reminder <code>{rem_id}</code> set for <code>{when}</code>: {note}",
    "✓ Got it, I'll ping you at <code>{when}</code> ({rem_id}): {note}",
    "✓ Locked in reminder <code>{rem_id}</code> for <code>{when}</code>: {note}",
    "✓ Timer <code>{rem_id}</code> is set for <code>{when}</code>: {note}",
    "✓ Noted (<code>{rem_id}</code>), I'll bring up {note} at <code>{when}</code>.",
    "✓ Scheduled <code>{rem_id}</code> for <code>{when}</code>: {note}",
    "✓ On it, reminder <code>{rem_id}</code> fires at <code>{when}</code> ({note}).",
    "✓ Saved reminder <code>{rem_id}</code> (<code>{when}</code>): {note}",
    "✓ Cool, set a ping for <code>{when}</code> (<code>{rem_id}</code>): {note}",
    "✓ I'll remind you at <code>{when}</code> (<code>{rem_id}</code>): {note}",
)

_V_WATCH_SET = (
    "✓ Watching <code>{sid}</code> (<b>{title}</b>): {note}",
    "✓ Got eyes on <code>{sid}</code> (<b>{title}</b>), I'll ping you: {note}",
    "✓ Set a watch on <code>{sid}</code> (<b>{title}</b>): {note}",
    "✓ Keeping tabs on <code>{sid}</code> (<b>{title}</b>): {note}",
    "✓ I'll let you know when <code>{sid}</code> (<b>{title}</b>) stops: {note}",
    "✓ Watch locked on <code>{sid}</code> (<b>{title}</b>): {note}",
    "✓ Tracking <code>{sid}</code> (<b>{title}</b>) for you: {note}",
    "✓ On watch for <code>{sid}</code> (<b>{title}</b>): {note}",
    "✓ Monitoring <code>{sid}</code> (<b>{title}</b>) until it wraps: {note}",
    "✓ Alright, watching <code>{sid}</code> (<b>{title}</b>): {note}",
)

_V_REMIND_FIRE = (
    "◈ <b>Reminder</b>: {note}",
    "◈ <b>Time's up</b>: {note}",
    "◈ <b>Ping you asked for</b>: {note}",
    "◈ <b>Heads up, reminder</b>: {note}",
    "◈ <b>Scheduled nudge</b>: {note}",
    "◈ <b>Quick reminder</b>: {note}",
    "◈ <b>Pinging you on this</b>: {note}",
    "◈ <b>Timer's up</b>: {note}",
    "◈ <b>Follow-up reminder</b>: {note}",
    "◈ <b>Reminder firing now</b>: {note}",
)

_V_WATCH_FIRE = (
    "◈ <b>Watch triggered (<code>{sid}</code>)</b>: {note}",
    "◈ <b><code>{sid}</code> stopped</b>: {note}",
    "◈ <b>Heads up, <code>{sid}</code> finished up</b>: {note}",
    "◈ <b>Your watch on <code>{sid}</code> tripped</b>: {note}",
    "◈ <b><code>{sid}</code> wrapped up</b>: {note}",
    "◈ <b>Checking back on <code>{sid}</code></b>: {note}",
    "◈ <b><code>{sid}</code> went idle</b>: {note}",
    "◈ <b>Watch alert for <code>{sid}</code></b>: {note}",
    "◈ <b>Ping from your <code>{sid}</code> watch</b>: {note}",
    "◈ <b><code>{sid}</code> isn't running anymore</b>: {note}",
)


# ---------------------------------------------------------------------------
# Telemetry listing headers & inspect state descriptors
# ---------------------------------------------------------------------------

_V_SUBAGENTS_EMPTY = (
    "· No subagents are running right now.",
    "· Zero subagents active at the moment.",
    "· Nothing running in the background from subagents right now.",
    "· All quiet on the subagent front.",
    "· No subagent workers in flight right now.",
    "· Nothing spawned by subagents right now.",
    "· Subagents are all idle right now.",
    "· Zero subagents spinning right now.",
    "· No active subagents at the moment.",
    "· Nothing running under subagents right now.",
)

_V_SUBAGENTS_OPEN = (
    "▸ <b>Running subagents ({n})</b>",
    "▸ <b>Active subagents right now ({n})</b>",
    "▸ <b>Here's what subagents are running ({n}):</b>",
    "▸ <b>{count_label} in flight:</b>",
    "▸ <b>Subagent workers active ({n}):</b>",
    "▸ <b>Currently running {count_label}:</b>",
    "▸ <b>Background subagents ({n}):</b>",
    "▸ <b>Open subagent runs ({n}):</b>",
    "▸ <b>Subagents spinning right now ({n}):</b>",
    "▸ <b>{count_label} running:</b>",
)

_V_PROJECTS_OPEN = (
    "▸ Here are your <b>{n}</b> saved projects:",
    "▸ You've got <b>{n}</b> saved projects:",
    "▸ <b>{n}</b> projects in your list:",
    "▸ Here's the <b>{n}</b> projects on file:",
    "▸ Saved projects (<b>{n}</b> total):",
    "▸ Looks like you have <b>{n}</b> projects saved:",
    "▸ All <b>{n}</b> registered projects:",
    "▸ Your current project list (<b>{n}</b>):",
    "▸ Here are all <b>{n}</b> projects:",
    "▸ Checking your <b>{n}</b> saved projects:",
)

_V_TASKS_OPEN = (
    "▸ Here are your recent sessions:",
    "▸ Latest sessions across your projects:",
    "▸ Here's what's been open recently:",
    "▸ Recent sessions on deck:",
    "▸ Quick look at your latest runs:",
    "▸ Here are the most recent chats:",
    "▸ Recent activity across workspaces:",
    "▸ Latest conversations right now:",
    "▸ Here's your recent session list:",
    "▸ Most recent runs:",
)

_V_TASKS_PROJ_OPEN = (
    "▸ Here are the recent tasks in <b>{proj}</b>:",
    "▸ Recent sessions in <b>{proj}</b>:",
    "▸ What's been running in <b>{proj}</b> lately:",
    "▸ Latest chats under <b>{proj}</b>:",
    "▸ Here's recent activity in <b>{proj}</b>:",
    "▸ Recent runs for <b>{proj}</b>:",
    "▸ Sessions in <b>{proj}</b> right now:",
    "▸ Quick rundown of <b>{proj}</b> tasks:",
    "▸ Here are the latest threads in <b>{proj}</b>:",
    "▸ Current and recent runs in <b>{proj}</b>:",
)

_V_INSPECT_CAPTURED = (
    "captured completed turn",
    "saved output from that turn",
    "snapshot from when it finished",
    "captured turn output",
    "archived output from that stop",
    "frozen snapshot of that turn",
    "stored full output",
    "completed turn snapshot",
    "saved reply from that run",
    "captured result from earlier",
)

_V_INSPECT_STATE = {
    "running": (
        "is actively running",
        "is chewing through a turn right now",
        "is still active",
        "is currently running",
        "is in the middle of a turn",
        "is live and working",
        "is running right now",
        "is busy on a turn",
        "is working through it",
        "has an active turn going",
    ),
    "cancelling": (
        "is cancelling",
        "is wrapping up a cancel",
        "is winding down right now",
        "is mid-cancellation",
        "is stopping its turn",
        "is shutting down that run",
        "is aborting right now",
        "is pulling the plug",
        "is in the middle of cancelling",
        "is finishing its cancel",
    ),
    "script": (
        "is running a background script",
        "has a background script going",
        "is waiting on a local script",
        "is chewing through a background command",
        "has a background job in flight",
        "is sitting on a running script",
        "is parked on a background command",
        "is letting a local script finish",
        "is holding on a background job",
        "has a script running underneath",
    ),
    "waiting": (
        "is waiting on a background task",
        "is paused on a background task",
        "is holding for background work",
        "is waiting on a timer or subagent",
        "is sitting on an open task",
        "is parked waiting on background steps",
        "is waiting for a task to finish",
        "is holding for a callback or timer",
        "is waiting on background progress",
        "is paused until a task wraps",
    ),
    "idle": (
        "is idle",
        "is sitting idle",
        "is wrapped up and idle",
        "isn't running anything right now",
        "is parked idle",
        "is quiet right now",
        "is waiting for your next prompt",
        "is at rest right now",
        "has nothing running",
        "is idle at the moment",
    ),
}


# ---------------------------------------------------------------------------
# Pure conversational replies (intentionally no leading scan glyph)
# ---------------------------------------------------------------------------

_V_GREETINGS = (
    "Yo. Need a hand with a session, or checking quota?",
    "Hey, what's up? Tell me what you want checked or run.",
    "Here. What are we looking at?",
    "Hey. What's the move?",
    "Sup. Want me to check a chat or kick something off?",
    "I'm around. What's on deck?",
    "Hey there. What do you need?",
    "Up and running. Anything I should check?",
    "Yo, what are we poking at today?",
    "Hey. Drop a prompt, or ask about any open run.",
)

_V_ACKS = (
    "Sounds good.",
    "Got it.",
    "Alright.",
    "Copy that.",
    "Cool, ping me if you need anything else checked.",
    "Fair enough.",
    "Right on.",
    "All good.",
    "Noted.",
    "Sure thing, I'll be here.",
)


# Column-0 scan glyph contract map used by tests to guard every non-chat variation table.
SCAN_GLYPHS_BY_TABLE = {
    "_V_PICK_SINGLE": ("✓", _V_PICK_SINGLE),
    "_V_PICK_MULTI_HEAD": ("✓", _V_PICK_MULTI_HEAD),
    "_V_PERM_ALLOW": ("✓", _V_PERM_ALLOW),
    "_V_NUDGE_ACK": ("✓", _V_NUDGE_ACK),
    "_V_ACTION_SEND": ("✓", _V_ACTION_SEND),
    "_V_ACTION_ANNOTATE": ("✓", _V_ACTION_ANNOTATE),
    "_V_ACTION_RENAME": ("✓", _V_ACTION_RENAME),
    "_V_COMP_DONE": ("✓", _V_COMP_DONE),
    "_V_REMIND_SET": ("✓", _V_REMIND_SET),
    "_V_WATCH_SET": ("✓", _V_WATCH_SET),
    "_V_PARTIAL_SAVE": ("◈", _V_PARTIAL_SAVE),
    "_V_QOTHER_ASK": ("◈", _V_QOTHER_ASK),
    "_V_DESKTOP_WAIT_OPEN": ("◈", _V_DESKTOP_WAIT_OPEN),
    "_V_DESKTOP_PERM_WAIT": ("◈", _V_DESKTOP_PERM_WAIT),
    "_V_NATIVE_WAIT": ("◈", _V_NATIVE_WAIT),
    "_V_COMP_WAIT_SUB": ("◈", _V_COMP_WAIT_SUB),
    "_V_COMP_WAIT_TASK": ("◈", _V_COMP_WAIT_TASK),
    "_V_COMPACTED": ("◈", _V_COMPACTED),
    "_V_HIGH_CONTEXT": ("◈", _V_HIGH_CONTEXT),
    "_V_LOW_QUOTA": ("◈", _V_LOW_QUOTA),
    "_V_REMIND_FIRE": ("◈", _V_REMIND_FIRE),
    "_V_WATCH_FIRE": ("◈", _V_WATCH_FIRE),
    "_V_LONG_RUNNING": ("▸", _V_LONG_RUNNING),
    "_V_ACTION_NEW": ("▸", _V_ACTION_NEW),
    "_V_BRIEF_OPEN": ("▸", _V_BRIEF_OPEN),
    "_V_MORNING_CATCHUP": ("▸", _V_MORNING_CATCHUP),
    "_V_SUBAGENTS_OPEN": ("▸", _V_SUBAGENTS_OPEN),
    "_V_PROJECTS_OPEN": ("▸", _V_PROJECTS_OPEN),
    "_V_TASKS_OPEN": ("▸", _V_TASKS_OPEN),
    "_V_TASKS_PROJ_OPEN": ("▸", _V_TASKS_PROJ_OPEN),
    "_V_PERM_DENY": ("✕", _V_PERM_DENY),
    "_V_CANCEL_PROMPT": ("✕", _V_CANCEL_PROMPT),
    "_V_ACTION_CANCEL": ("✕", _V_ACTION_CANCEL),
    "_V_ACT_NO": ("✕", _V_ACT_NO),
    "_V_COMP_ERR": ("✕", _V_COMP_ERR),
    "_V_LOW_BATTERY": ("✕", _V_LOW_BATTERY),
    "_V_STALLED": ("✕", _V_STALLED),
    "_V_STALE_PROMPT": ("·", _V_STALE_PROMPT),
    "_V_SUBAGENTS_EMPTY": ("·", _V_SUBAGENTS_EMPTY),
}


def format_single_pick_html(choice_sym: str, option_text: str = "") -> str:
    clean_opt = html.escape(str(option_text or "").strip()[:180], quote=False)
    colon_opt = f": {clean_opt}" if clean_opt else ""
    paren_opt = f" ({clean_opt})" if clean_opt else ""
    return pick_variant(
        "pick_single",
        _V_PICK_SINGLE,
        choice=html.escape(choice_sym, quote=False),
        colon_opt=colon_opt,
        paren_opt=paren_opt,
    )
