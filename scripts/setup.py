#!/usr/bin/env python3
"""Interactive first-run setup wizard and --doctor diagnostics for Jules."""

from __future__ import annotations

import argparse
import getpass
import json
import secrets
import shutil
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SIDECAR_DIR = REPO_ROOT / "sidecars" / "sleep-guard"
DEFAULT_AVATAR = REPO_ROOT / "assets" / "avatar.jpg"

if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import install_plugin
import jules_config
import sleep_guard
import tg_state
import tg_transport


def run_doctor(plugin_root: Path | None = None) -> dict:
    """Run read-only environment, install, config, hub, and heartbeat checks (never prints tokens)."""
    checks: list[dict] = []

    py_ok = sys.version_info >= (3, 11)
    checks.append({
        "name": "python",
        "ok": py_ok,
        "detail": f"{sys.version.split()[0]} (requires >= 3.11)",
        "fix": "" if py_ok else "Install Python 3.11 or newer and re-run setup.",
    })

    win_ok = sys.platform == "win32"
    checks.append({
        "name": "platform",
        "ok": win_ok,
        "detail": sys.platform,
        "fix": "" if win_ok else "Windows is required for SetThreadExecutionState and GetLastInputInfo.",
    })

    agy_path = shutil.which("agy")
    checks.append({
        "name": "agy_cli",
        "ok": bool(agy_path),
        "detail": agy_path or "not found on PATH",
        "fix": "" if agy_path else "Install and authenticate the Antigravity `agy` CLI on PATH.",
    })

    st = install_plugin.inspect_plugin_status(repo_root=REPO_ROOT, plugin_root=plugin_root)
    mod_issues = [
        f"{name}:{info['mode']}" if info["mode"] != "forwarder" or info["pointsHere"] else f"{name}:stale"
        for name, info in st["modules"].items()
        if info["mode"] == "missing" or (info["mode"] == "forwarder" and not info["pointsHere"])
    ]
    link_ok = not mod_issues and st["agentPresent"] and st["sidecarManifestPresent"]
    checks.append({
        "name": "plugin_links",
        "ok": link_ok,
        "detail": "all forwarders/profile present" if link_ok else f"issues={mod_issues}, agent={st['agentPresent']}, manifest={st['sidecarManifestPresent']}",
        "fix": "" if link_ok else "Run `python scripts/install_plugin.py` (or `python scripts/setup.py`).",
    })

    plugin_data_dir = tg_state.get_plugin_data_dir()
    cfg_path = plugin_data_dir / "telegram_config.json"
    raw_cfg = tg_state.read_json_safe(cfg_path) or {}
    has_token = bool(str(raw_cfg.get("botToken") or "").strip())
    has_chat = bool(str(raw_cfg.get("chatId") or "").strip())
    cfg_ok = has_token and has_chat
    cfg_detail = (
        f"configured & paired (preset={raw_cfg.get('activePreset', 'balanced')})"
        if cfg_ok
        else ("token set, waiting for /start pairing" if has_token else "not configured")
    )
    checks.append({
        "name": "telegram_config",
        "ok": cfg_ok,
        "detail": cfg_detail,
        "fix": "" if cfg_ok else "Run `python scripts/setup.py` to configure your @BotFather token and pair.",
    })

    app_data_dir = tg_state.get_app_data_dir()
    live_hubs = sleep_guard.discover_live_hubs(app_data_dir)
    checks.append({
        "name": "antigravity_hub",
        "ok": bool(live_hubs),
        "detail": f"{len(live_hubs)} live hub(s)",
        "fix": "" if live_hubs else "Open Antigravity so a local language_server hub is running.",
    })

    status_path = plugin_data_dir / "sleep_guard_status.json"
    hb_ok = sleep_guard.is_sidecar_status_fresh(status_path)
    sg_status = tg_state.read_json_safe(status_path) or {}
    hb_detail = "fresh sidecar heartbeat" if hb_ok else ("stale or stopped" if sg_status else "no status file yet")
    checks.append({
        "name": "sidecar_heartbeat",
        "ok": hb_ok,
        "detail": hb_detail,
        "fix": "" if hb_ok else "Restart Antigravity (or the sleep-guard sidecar) to start the background poller.",
    })

    checks.append({
        "name": "avatar_asset",
        "ok": DEFAULT_AVATAR.is_file(),
        "detail": str(DEFAULT_AVATAR.name) if DEFAULT_AVATAR.is_file() else "missing assets/avatar.jpg",
        "fix": "" if DEFAULT_AVATAR.is_file() else "Restore assets/avatar.jpg or pass --avatar <path>.",
    })

    return {"ok": all(c["ok"] for c in checks if c["name"] != "avatar_asset"), "checks": checks}


def _print_doctor(report: dict) -> None:
    print("Jules doctor:")
    for c in report["checks"]:
        mark = "OK  " if c["ok"] else "WARN"
        print(f"  [{mark}] {c['name']:<18} {c['detail']}")
        if not c["ok"] and c["fix"]:
            print(f"         fix: {c['fix']}")


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{label}{suffix}: ").strip()
    return val if val else default


def _run_custom_wizard(cfg: dict) -> None:
    prefs = jules_config.get_prefs(cfg)
    print("\nCustom setup (press Enter to keep the current/default value):")
    for grp in jules_config.GROUP_ORDER:
        print(f"\n--- {jules_config.GROUP_LABELS[grp]} ---")
        for key, spec in jules_config.CONFIG_SCHEMA.items():
            if not key.startswith(f"{grp}."):
                continue
            cur = prefs[key]
            cur_s = str(cur).lower() if isinstance(cur, bool) else str(cur)
            while True:
                raw = _prompt(f"  {key} ({spec[4]})", cur_s)
                try:
                    jules_config.set_pref(cfg, key, raw)
                    break
                except ValueError as exc:
                    print(f"    Invalid value: {exc}")
    save_name = _prompt("\nSave these settings as a custom preset name (blank to skip)", "")
    if save_name:
        desc = _prompt("Short preset description", "Custom saved preset")
        try:
            saved = jules_config.save_custom_preset(cfg, save_name, description=desc)
            print(f"Saved custom preset '{saved}'.")
        except ValueError as exc:
            print(f"Skipped saving preset: {exc}")


def _wait_for_pairing(token: str, pair_code: str, timeout_sec: int = 90) -> str:
    deadline = time.time() + timeout_sec
    offset = 0
    print(f"Waiting up to {timeout_sec}s for /start {pair_code} (Ctrl+C to skip)...")
    try:
        while time.time() < deadline:
            updates = tg_transport.call_telegram_api(
                token,
                "getUpdates",
                {"offset": offset, "timeout": 10, "allowed_updates": ["message"]},
                timeout=15.0,
            )
            if isinstance(updates, list):
                for upd in updates:
                    uid = int(upd.get("update_id") or 0)
                    if uid >= offset:
                        offset = uid + 1
                    msg = upd.get("message") or {}
                    txt = str(msg.get("text") or "").strip()
                    if txt.lower().startswith("/start"):
                        parts = txt.split(None, 1)
                        if len(parts) == 2 and parts[1].strip() == pair_code:
                            cid = str((msg.get("chat") or {}).get("id") or "")
                            if cid:
                                return cid
    except KeyboardInterrupt:
        print("\nPairing wait skipped.")
    return ""


def _parse_set_pairs(pairs: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in pairs:
        if "=" not in raw:
            raise ValueError(f"Expected key=value for --set, got {raw!r}")
        k, v = raw.split("=", 1)
        out.append((k.strip(), v.strip()))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified setup wizard and diagnostics for Jules.")
    parser.add_argument("--doctor", action="store_true", help="Run read-only environment & install checks and exit.")
    parser.add_argument("--reconfigure", action="store_true", help="Re-run preference setup keeping existing token/chatId.")
    parser.add_argument("--preset", default="", help="Apply a built-in or custom preset (balanced, night-owl, always-on-desk, battery-saver, or custom).")
    parser.add_argument("--set", dest="set_pairs", action="append", default=[], help="Set key=value preference (repeatable).")
    parser.add_argument("--import-profile", default="", help="Import a secret-scrubbed profile JSON file.")
    parser.add_argument("--token", default="", help="Telegram bot token from @BotFather.")
    parser.add_argument("--chat-id", default="", help="Optional known Telegram chat_id.")
    parser.add_argument("--avatar", default="", help="Optional path to bot profile image (defaults to assets/avatar.jpg).")
    parser.add_argument("--skip-avatar", action="store_true", help="Do not upload a bot profile picture.")
    parser.add_argument("--copy", action="store_true", help="Copy files into plugin dir instead of installing forwarders.")
    parser.add_argument("--plugin-dir", default="", help="Override plugin destination directory.")
    parser.add_argument("--non-interactive", action="store_true", help="Do not prompt interactively.")
    parser.add_argument("--skip-test", action="store_true", help="Do not send a test Telegram message.")
    parser.add_argument("--no-pair-wait", action="store_true", help="Print pairing link and exit without polling.")
    args = parser.parse_args()

    plugin_root = Path(args.plugin_dir).expanduser() if args.plugin_dir else None
    if args.doctor:
        report = run_doctor(plugin_root=plugin_root)
        _print_doctor(report)
        return 0 if report["ok"] else 1

    interactive = not args.non_interactive and sys.stdin.isatty()
    print("=== Jules setup ===")
    report = run_doctor(plugin_root=plugin_root)
    for c in report["checks"]:
        if c["name"] in ("python", "platform", "agy_cli"):
            print(f"  [{'OK  ' if c['ok'] else 'WARN'}] {c['name']}: {c['detail']}")

    res = install_plugin.install_plugin(copy=args.copy, repo_root=REPO_ROOT, plugin_root=plugin_root)
    print(f"Linked plugin ({res['mode']} mode) -> {res['pluginRoot']}")

    plugin_data_dir = tg_state.get_plugin_data_dir()
    cfg_path = plugin_data_dir / "telegram_config.json"
    existing = tg_state.read_json_safe(cfg_path) or {}
    cfg = dict(existing)
    cfg.setdefault("enabled", True)

    if args.import_profile:
        try:
            doc = json.loads(Path(args.import_profile).read_text(encoding="utf-8"))
            jules_config.import_profile(cfg, doc)
            print(f"Imported profile from {args.import_profile}.")
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            print(f"Error importing profile: {exc}", file=sys.stderr)
            return 1

    preset_choice = args.preset.strip().lower()
    if not preset_choice and interactive and (args.reconfigure or not existing.get("prefs")):
        all_presets = jules_config.list_presets(cfg)
        names = list(all_presets.keys())
        print("\nChoose a starting profile:")
        for i, nm in enumerate(names, 1):
            print(f"  {i}. {nm:<16} {all_presets[nm]['description']}")
        print(f"  {len(names) + 1}. {'custom':<16} Walk through every setting and optionally save as a preset")
        raw_pick = _prompt("Selection", "1")
        if raw_pick.isdigit() and 1 <= int(raw_pick) <= len(names):
            preset_choice = names[int(raw_pick) - 1]
        elif raw_pick.lower() == "custom" or (raw_pick.isdigit() and int(raw_pick) == len(names) + 1):
            preset_choice = "custom"
        elif raw_pick.lower() in all_presets:
            preset_choice = raw_pick.lower()
        else:
            preset_choice = "balanced"

    if preset_choice == "custom":
        if interactive:
            _run_custom_wizard(cfg)
        else:
            print("Note: --preset custom requires interactive stdin; keeping existing/default prefs.")
    elif preset_choice:
        try:
            jules_config.apply_preset(cfg, preset_choice)
            print(f"Applied preset '{preset_choice}'.")
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    try:
        for k, v in _parse_set_pairs(args.set_pairs):
            jules_config.set_pref(cfg, k, v)
            print(f"Set {k} = {v}")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    prefs = jules_config.get_prefs(cfg)
    cfg["prefs"] = prefs
    jules_config._sync_legacy_keys(cfg, prefs)

    token = str(args.token or "").strip()
    existing_token = str(existing.get("botToken") or "").strip()
    if not token and existing_token and (args.reconfigure or not interactive):
        token = existing_token
    elif not token and interactive:
        hint = " (Enter to keep existing)" if existing_token else ""
        entered = getpass.getpass(f"Telegram bot token from @BotFather{hint}: ").strip()
        token = entered or existing_token

    if not token or ":" not in token:
        tg_state.atomic_write_json(cfg_path, cfg)
        jules_config.invalidate_prefs_cache(plugin_data_dir)
        print("Saved preferences without Telegram token. Re-run with --token <BOT_TOKEN> to finish pairing.")
        return 0 if args.reconfigure else 1

    me = tg_transport.call_telegram_api(token, "getMe", {}, timeout=10.0)
    if not isinstance(me, dict) or not me.get("username"):
        print("Error: Telegram getMe failed. Check bot token and internet connectivity.", file=sys.stderr)
        return 1
    username = str(me["username"])
    cfg["botToken"] = token

    chat_id = str(args.chat_id or existing.get("chatId") or "").strip()
    pair_code = "" if chat_id else (str(existing.get("pairCode") or "") or secrets.token_hex(3))
    cfg["chatId"] = chat_id
    cfg["pairCode"] = pair_code
    tg_state.atomic_write_json(cfg_path, cfg)
    jules_config.invalidate_prefs_cache(plugin_data_dir)

    if tg_transport.call_telegram_api(token, "setMyCommands", {"commands": tg_state.BOT_COMMANDS}, timeout=10.0):
        print(f"Synced {len(tg_state.BOT_COMMANDS)} Telegram commands to @{username}.")
    else:
        print("Warning: failed to sync Telegram commands.")

    if not args.skip_avatar:
        avatar_path = Path(args.avatar).expanduser() if args.avatar else DEFAULT_AVATAR
        do_avatar = avatar_path.is_file()
        if do_avatar and interactive and not args.avatar:
            ans = _prompt(f"Set bot profile picture to {avatar_path.name}? (y/n)", "y").lower()
            do_avatar = ans in ("y", "yes")
        if do_avatar and tg_transport.set_bot_profile_photo(token, avatar_path):
            print(f"Updated @{username} profile picture.")
        elif do_avatar:
            print(f"Could not set profile picture via API. Upload {avatar_path} in @BotFather with /setuserpic.")

    if not chat_id:
        print(f"\nPair link: https://t.me/{username}?start={pair_code}")
        print(f"(Or send `/start {pair_code}` to @{username})")
        if interactive and not args.no_pair_wait:
            paired = _wait_for_pairing(token, pair_code, timeout_sec=90)
            if paired:
                cfg["chatId"] = paired
                cfg["pairCode"] = ""
                tg_state.atomic_write_json(cfg_path, cfg)
                jules_config.invalidate_prefs_cache(plugin_data_dir)
                chat_id = paired
                print(f"Paired chatId ...{chat_id[-4:]}.")

    if chat_id and not args.skip_test:
        sent = tg_transport.send_telegram_message(
            token,
            chat_id,
            "Jules setup complete: notifications, quick replies, and /settings are ready.",
            buttons=[[{"text": "Open Remote Control", "url": "https://antigravity.google.com"}]],
        )
        print("Sent test notification." if sent else "Warning: test notification failed.")

    print("\nDone. Restart Antigravity (or the sleep-guard sidecar) if already running so changes load.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
