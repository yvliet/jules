#!/usr/bin/env python3
"""Link or sync this Jules repository into the Antigravity developer-standards plugin."""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

MODULES = (
    "jules_config.py",
    "jules_actions.py",
    "jules_worker.py",
    "telemetry_reader.py",
    "telegram_bridge.py",
    "sleep_guard.py",
)


def default_plugin_root() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / "developer-standards"


def _forwarder_code(module_filename: str, source_dir: Path) -> str:
    src_repr = repr(str(source_dir.resolve()))
    return (
        "import importlib.util, runpy, sys\n"
        "from pathlib import Path\n\n"
        f"_DIR = Path({src_repr})\n"
        "if str(_DIR) not in sys.path:\n"
        "    sys.path.insert(0, str(_DIR))\n"
        f"_TARGET = _DIR / '{module_filename}'\n"
        "if __name__ == '__main__':\n"
        "    runpy.run_path(str(_TARGET), run_name='__main__')\n"
        "else:\n"
        "    _spec = importlib.util.spec_from_file_location(__name__, _TARGET)\n"
        "    _mod = importlib.util.module_from_spec(_spec)\n"
        "    sys.modules[__name__] = _mod\n"
        "    _spec.loader.exec_module(_mod)\n"
    )


def inspect_plugin_status(
    repo_root: Path | None = None,
    plugin_root: Path | None = None,
) -> dict:
    eff_repo = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    eff_plugin = (plugin_root or default_plugin_root()).resolve()
    dst_sidecar = eff_plugin / "sidecars" / "sleep-guard"
    dst_agent = eff_plugin / "agents" / "jules-ops.md"
    src_sidecar = str((eff_repo / "sidecars" / "sleep-guard").resolve())

    modules: dict[str, dict] = {}
    for name in MODULES:
        p = dst_sidecar / name
        mode = "missing"
        points_here = False
        if p.exists():
            txt = p.read_text(encoding="utf-8", errors="replace")
            if "runpy.run_path" in txt:
                mode = "forwarder"
                points_here = src_sidecar in txt or repr(src_sidecar) in txt
            else:
                mode = "copy/link"
                points_here = True
        modules[name] = {"mode": mode, "pointsHere": points_here}

    return {
        "repoRoot": str(eff_repo),
        "pluginRoot": str(eff_plugin),
        "pluginExists": eff_plugin.exists(),
        "modules": modules,
        "agentPresent": dst_agent.exists(),
        "sidecarManifestPresent": (dst_sidecar / "sidecar.json").exists(),
    }


def install_plugin(
    copy: bool = False,
    repo_root: Path | None = None,
    plugin_root: Path | None = None,
) -> dict:
    eff_repo = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    eff_plugin = (plugin_root or default_plugin_root()).resolve()
    src_sidecar = eff_repo / "sidecars" / "sleep-guard"
    src_agent = eff_repo / "agents" / "jules-ops.md"

    dst_sidecar = eff_plugin / "sidecars" / "sleep-guard"
    dst_agent = eff_plugin / "agents" / "jules-ops.md"

    dst_sidecar.mkdir(parents=True, exist_ok=True)
    dst_agent.parent.mkdir(parents=True, exist_ok=True)

    shutil.copy2(src_sidecar / "sidecar.json", dst_sidecar / "sidecar.json")
    if copy:
        for py_file in sorted(src_sidecar.glob("*.py")):
            shutil.copy2(py_file, dst_sidecar / py_file.name)
        src_tests = src_sidecar / "tests"
        if src_tests.is_dir():
            dst_tests = dst_sidecar / "tests"
            dst_tests.mkdir(parents=True, exist_ok=True)
            for test_file in sorted(src_tests.glob("*.py")):
                shutil.copy2(test_file, dst_tests / test_file.name)
    else:
        for name in MODULES:
            (dst_sidecar / name).write_text(_forwarder_code(name, src_sidecar), encoding="utf-8")

    try:
        if dst_agent.exists():
            dst_agent.unlink()
        os.link(src_agent, dst_agent)
    except OSError:
        shutil.copy2(src_agent, dst_agent)

    return {
        "mode": "copy" if copy else "forwarder",
        "repoRoot": str(eff_repo),
        "pluginRoot": str(eff_plugin),
        "sidecarDir": str(dst_sidecar),
        "agentPath": str(dst_agent),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or inspect Jules plugin forwarders.")
    parser.add_argument("--status", action="store_true", help="Print link status and exit.")
    parser.add_argument("--copy", action="store_true", help="Copy files instead of installing thin forwarders.")
    parser.add_argument("--plugin-dir", default="", help="Override plugin destination directory.")
    args = parser.parse_args()

    plugin_root = Path(args.plugin_dir).expanduser() if args.plugin_dir else None
    if args.status:
        st = inspect_plugin_status(plugin_root=plugin_root)
        print(f"repo: {st['repoRoot']}")
        print(f"plugin: {st['pluginRoot']} (exists={st['pluginExists']})")
        for name, info in st["modules"].items():
            tag = info["mode"]
            if info["mode"] == "forwarder" and not info["pointsHere"]:
                tag = "forwarder (stale path)"
            print(f"  {name}: {tag}")
        print(f"  jules-ops.md: {'present' if st['agentPresent'] else 'missing'}")
        return 0

    res = install_plugin(copy=args.copy, plugin_root=plugin_root)
    print(f"Installed Jules into {res['pluginRoot']} ({res['mode']} mode).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
