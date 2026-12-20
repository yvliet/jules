#!/usr/bin/env python3
"""Offline unit tests for jules_config, jules_actions, install_plugin, sleep_guard overrides, /settings, and setup."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

SIDECAR = Path(__file__).resolve().parent.parent
SCRIPTS = SIDECAR.parent.parent / "scripts"
if str(SIDECAR) not in sys.path:
    sys.path.insert(0, str(SIDECAR))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import install_plugin
import jules_actions
import jules_config
import setup as setup_mod
import sleep_guard
import tg_handlers
import tg_state


def _tm(hh: int, mm: int) -> time.struct_time:
    return time.struct_time((2026, 12, 20, hh, mm, 0, 6, 354, 0))


def run_self_test() -> int:
    # 1. Config schema, validation, forbidden keys, legacy mirrors, presets, export/import.
    cfg: dict = {"botToken": "123:SECRET", "chatId": "999", "pairCode": "deadbe"}
    old_v, new_v = jules_config.set_pref(cfg, "quiet.start", "22:30")
    assert old_v == "23:00" and new_v == "22:30"
    assert cfg["quietStartHour"] == 22 and cfg["quietStartMinute"] == 30
    for bad_k, bad_v in (
        ("botToken", "evil"),
        ("chatId", "1"),
        ("pairCode", "x"),
        ("alerts.highContextPct", 10),
        ("alerts.highContextPct", 100),
        ("quiet.start", "25:00"),
        ("worker.defaultEffort", "turbo"),
        ("power.enabled", "maybe"),
        ("unknown.key", 1),
    ):
        try:
            jules_config.validate_and_parse(bad_k, bad_v)
            raise AssertionError(f"Expected ValueError for {bad_k}={bad_v!r}")
        except ValueError:
            pass

    # Quiet window math across midnight with minute precision + disabled toggle.
    assert jules_config.is_in_quiet_window(_tm(22, 29), cfg) is False
    assert jules_config.is_in_quiet_window(_tm(22, 30), cfg) is True
    assert jules_config.is_in_quiet_window(_tm(7, 29), cfg) is True
    assert jules_config.is_in_quiet_window(_tm(7, 30), cfg) is False
    jules_config.set_pref(cfg, "quiet.enabled", False)
    assert jules_config.is_in_quiet_window(_tm(23, 59), cfg) is False

    # Custom preset save + apply + secret-scrubbed export/import.
    jules_config.set_pref(cfg, "alerts.lowQuotaPct", 5)
    assert jules_config.save_custom_preset(cfg, "my-chill", "Test custom") == "my-chill"
    exported = jules_config.export_profile(cfg)
    raw_exp = json.dumps(exported)
    assert "SECRET" not in raw_exp and "botToken" not in raw_exp and "chatId" not in raw_exp and "pairCode" not in raw_exp
    other_cfg: dict = {"botToken": "456:OTHER", "chatId": "888"}
    jules_config.import_profile(other_cfg, exported)
    assert other_cfg["botToken"] == "456:OTHER" and other_cfg["chatId"] == "888"
    assert jules_config.get_pref(other_cfg, "alerts.lowQuotaPct") == 5
    jules_config.apply_preset(other_cfg, "battery-saver")
    assert jules_config.get_pref(other_cfg, "power.batteryCutoffPct") == 25
    jules_config.apply_preset(other_cfg, "my-chill")
    assert jules_config.get_pref(other_cfg, "alerts.lowQuotaPct") == 5
    jules_config.reset_prefs(other_cfg)
    assert other_cfg["botToken"] == "456:OTHER" and jules_config.get_pref(other_cfg, "alerts.lowQuotaPct") == 15

    # Duration parsing.
    assert jules_config.parse_duration_ms("2h") == 7_200_000
    assert jules_config.parse_duration_ms("1h30m") == 5_400_000
    assert jules_config.parse_duration_ms("45m") == 2_700_000
    assert jules_config.parse_duration_ms("bad") is None

    # 2. Control action safety matrix + Undo round-trips.
    with tempfile.TemporaryDirectory() as td:
        pdir = Path(td) / "plugin_data"
        adir = Path(td) / "app_data"
        pdir.mkdir(parents=True)
        adir.mkdir(parents=True)
        now = 1_797_776_000_000

        assert jules_actions.requires_confirmation({"type": "forget", "target": "ab"}) is True
        assert jules_actions.requires_confirmation({"type": "reset_prefs", "target": "all"}) is True
        assert jules_actions.requires_confirmation({"type": "cancel", "target": "abcd1234"}) is True
        assert jules_actions.requires_confirmation({"type": "set_pref", "target": "power.enabled", "text": "false"}) is True
        assert jules_actions.requires_confirmation({"type": "set_pref", "target": "alerts.lowQuotaPct", "text": "8"}) is False
        assert jules_actions.requires_confirmation({"type": "sleep_guard", "target": "hold", "text": "2h"}) is False
        assert jules_actions.requires_confirmation({"type": "bedtime", "target": "", "text": ""}) is False

        tcfg: dict = {"enabled": True, "botToken": "123:TOK", "chatId": "555"}
        tg_state.atomic_write_json(pdir / "telegram_config.json", tcfg)
        st = tg_state.load_telegram_state(pdir)

        # Sleep hold + Undo.
        ok, _, _, uid = jules_actions.execute_control_action({"type": "sleep_guard", "target": "hold_nodisplay", "text": "2h"}, tcfg, st, pdir, now_ms=now)
        assert ok and uid and st["sleepOverride"]["mode"] == "hold_nodisplay"
        u_ok, _, _ = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and st["sleepOverride"] is None

        # Mute + Undo.
        ok, _, _, uid = jules_actions.execute_control_action({"type": "mute", "target": "", "text": "90m"}, tcfg, st, pdir, now_ms=now)
        assert ok and uid and st["mutedUntilMs"] == now + 90 * 60 * 1000
        u_ok, _, _ = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and st["mutedUntilMs"] == 0

        # Bedtime + Undo.
        ok, _, changed, uid = jules_actions.execute_control_action({"type": "bedtime", "target": "hold_nodisplay", "text": ""}, tcfg, st, pdir, now_ms=now)
        assert ok and changed and uid and st["mutedUntilMs"] > now and st["sleepOverride"]["mode"] == "hold_nodisplay"
        u_ok, _, u_ch = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and u_ch and st["mutedUntilMs"] == 0 and st["sleepOverride"] is None

        # Pref + Undo.
        ok, _, changed, uid = jules_actions.execute_control_action({"type": "set_pref", "target": "alerts.lowQuotaPct", "text": "7"}, tcfg, st, pdir, now_ms=now)
        assert ok and changed and uid and jules_config.get_pref(tcfg, "alerts.lowQuotaPct") == 7
        u_ok, _, u_ch = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and u_ch and jules_config.get_pref(tcfg, "alerts.lowQuotaPct") == 15

        # Focus + Undo.
        ok, _, _, uid = jules_actions.execute_control_action({"type": "focus", "target": "jules", "text": "1h"}, tcfg, st, pdir, now_ms=now)
        assert ok and uid and st["focusProject"]["project"] == "jules"
        u_ok, _, _ = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and st["focusProject"] is None

        # Remind + Undo.
        ok, _, _, uid = jules_actions.execute_control_action({"type": "remind", "target": "30m", "text": "check build"}, tcfg, st, pdir, now_ms=now)
        assert ok and uid and len(st["userReminders"]) == 1
        u_ok, _, _ = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and len(st["userReminders"]) == 0

        # Remember + Undo.
        ok, _, _, uid = jules_actions.execute_control_action({"type": "remember", "target": "", "text": "use pytest -q"}, tcfg, st, pdir, now_ms=now)
        assert ok and uid and len(tg_state.load_jules_memory(pdir, now_ms=now)) == 1
        u_ok, _, _ = jules_actions.apply_undo(uid, tcfg, st, pdir, now_ms=now + 1000)
        assert u_ok and len(tg_state.load_jules_memory(pdir, now_ms=now)) == 0
        assert len(st["recentActions"]) >= 12

        # 3. sleep_guard override resolution & expiry.
        st["sleepOverride"] = {"mode": "hold", "untilMs": now + 60_000}
        tg_state.save_telegram_state(pdir, st, now_ms=now)
        assert sleep_guard._resolve_sleep_override(pdir, now + 1000)["mode"] == "hold"
        assert sleep_guard._resolve_sleep_override(pdir, now + 120_000) is None
        assert sleep_guard.should_cutoff_for_low_battery({"acOnline": False, "batteryPercent": 20}, cutoff_pct=25) is True
        assert sleep_guard.should_cutoff_for_low_battery({"acOnline": False, "batteryPercent": 20}, cutoff_pct=15) is False

        # 4. Telegram /settings, /stayawake, /bedtime, /focus, /history & callbacks.
        sent_msgs: list[tuple[str, object]] = []

        def fake_send(_tok, _cid, text, buttons=None, **_kw):
            sent_msgs.append((str(text), buttons))
            return {"message_id": len(sent_msgs)}

        def send_cmd(cmd_text: str):
            nonlocal tcfg
            upd = {"message": {"message_id": len(sent_msgs) + 10, "chat": {"id": 555}, "text": cmd_text}}
            tcfg, _ = tg_handlers.handle_telegram_update(upd, tcfg, st, pdir, adir, now_ms=now, send_fn=fake_send, live_hubs_fn=lambda *_: [])

        send_cmd("/settings")
        assert "Jules settings" in sent_msgs[-1][0] and sent_msgs[-1][1]
        send_cmd("/settings set alerts.highContextPct 92")
        assert jules_config.get_pref(tcfg, "alerts.highContextPct") == 92
        send_cmd("/stayawake nodisplay 1h")
        assert st["sleepOverride"]["mode"] == "hold_nodisplay"
        send_cmd("/focus myproj 2h")
        assert st["focusProject"]["project"] == "myproj"
        send_cmd("/history")
        assert "Recent Jules actions" in sent_msgs[-1][0]

        # Preset callback + quota-brake quick buttons.
        cb_upd = {"callback_query": {"id": "c1", "data": "cfgp:night-owl", "message": {"chat": {"id": 555}, "message_id": 99}}}
        tcfg, changed = tg_handlers.handle_telegram_update(cb_upd, tcfg, st, pdir, adir, now_ms=now, send_fn=fake_send, answer_cb_fn=lambda *_: None, live_hubs_fn=lambda *_: [])
        assert changed and jules_config.get_pref(tcfg, "quiet.start") == "03:00"

        class _BrakedWorker:
            last_skip_reason = "quota <= 10%"
            last_error = None
            model = "gemini-4-hydrogen-low"

            def chat(self, *_a, **_kw):
                return None

        upd_brake = {"message": {"message_id": 200, "chat": {"id": 555}, "text": "hey jules keep pc awake"}}
        tcfg, _ = tg_handlers.handle_telegram_update(upd_brake, tcfg, st, pdir, adir, now_ms=now, send_fn=fake_send, jules_worker_obj=_BrakedWorker(), live_hubs_fn=lambda *_: [])
        assert "fast command mode" in sent_msgs[-1][0] and sent_msgs[-1][1] == jules_actions.build_brake_quick_buttons()

        # 5. install_plugin writes forwarders pointing to an arbitrary checkout path (not hardcoded Downloads/Jules).
        fake_repo = Path(td) / "CustomLocation" / "JulesFork"
        (fake_repo / "sidecars" / "sleep-guard").mkdir(parents=True)
        (fake_repo / "agents").mkdir(parents=True)
        (fake_repo / "sidecars" / "sleep-guard" / "sidecar.json").write_text("{}", encoding="utf-8")
        (fake_repo / "agents" / "jules-ops.md").write_text("# test", encoding="utf-8")
        fake_plugin = Path(td) / "plugin_dst"
        install_plugin.install_plugin(copy=False, repo_root=fake_repo, plugin_root=fake_plugin)
        st_inst = install_plugin.inspect_plugin_status(repo_root=fake_repo, plugin_root=fake_plugin)
        assert st_inst["agentPresent"] and st_inst["sidecarManifestPresent"]
        assert all(info["mode"] == "forwarder" and info["pointsHere"] for info in st_inst["modules"].values())
        fwd_txt = (fake_plugin / "sidecars" / "sleep-guard" / "jules_config.py").read_text(encoding="utf-8")
        assert "CustomLocation" in fwd_txt

        # 6. setup.py doctor never prints bot tokens.
        doc_rep = setup_mod.run_doctor(plugin_root=fake_plugin)
        assert isinstance(doc_rep["checks"], list) and "123:TOK" not in json.dumps(doc_rep)

    print("test_config_and_actions.py self-test: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_self_test())
