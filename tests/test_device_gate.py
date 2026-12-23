"""Tests for cross-process DeviceGate locking, HAL isolation guard, and plugin manifest validity."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from toco.core.types import DeviceBusyError
from toco.devices.base import DeviceGate

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_device_gate_reentrant_and_thread_serialized(tmp_path: Path):
    gate = DeviceGate(tmp_path / "device.lock", default_timeout_s=5.0)
    events: list[str] = []

    def worker(tag: str) -> None:
        with gate.acquire(reason=tag):
            events.append(f"enter:{tag}")
            # Re-entrant inside same thread must succeed without deadlock
            with gate.acquire(reason=f"{tag}:nested"):
                time.sleep(0.05)
            events.append(f"exit:{tag}")

    t1 = threading.Thread(target=worker, args=("t1",))
    t2 = threading.Thread(target=worker, args=("t2",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Must never interleave enter/exit across threads
    assert (events == ["enter:t1", "exit:t1", "enter:t2", "exit:t2"]) or (
        events == ["enter:t2", "exit:t2", "enter:t1", "exit:t1"]
    )


def test_device_gate_cross_process_exclusion_and_crash_recovery(tmp_path: Path):
    lock_file = tmp_path / "device.lock"
    holder_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from toco.devices.base import DeviceGate\n"
        "g = DeviceGate(Path(sys.argv[1]))\n"
        "with g.acquire(reason='child_holder'):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(5)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(lock_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED"

        gate = DeviceGate(lock_file, default_timeout_s=0.15)
        with pytest.raises(DeviceBusyError) as exc_info:
            with gate.acquire(reason="parent_attempt", timeout_s=0.15):
                pass
        assert str(proc.pid) in str(exc_info.value)

        # Simulate sudden holder crash (SIGKILL) -> OS kernel must auto-release flock!
        proc.kill()
        proc.wait(timeout=5)

        with gate.acquire(reason="after_crash", timeout_s=1.0):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_hal_isolation_zero_adb_outside_devices_adb():
    """Architectural guard: ONLY `src/toco/devices/adb/` may invoke `adb`; subprocess outside adb is limited to local OCR."""
    src_root = REPO_ROOT / "src" / "toco"
    adb_dir = (src_root / "devices" / "adb").resolve()
    allowed_non_adb_subprocess = {
        (src_root / "tools" / "ocr_engine.py").resolve(),
        (src_root / "tools" / "transcript_brief.py").resolve(),
    }

    for py_file in sorted(src_root.rglob("*.py")):
        resolved = py_file.resolve()
        if adb_dir in resolved.parents:
            continue
        text = py_file.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if resolved not in allowed_non_adb_subprocess:
                        assert alias.name != "subprocess", f"Forbidden subprocess import in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                if resolved not in allowed_non_adb_subprocess:
                    assert node.module != "subprocess", f"Forbidden subprocess import in {py_file}"
                # Upper layers outside runtime composition root must not even import toco.devices.adb
                if resolved.name != "controller.py":
                    assert not (node.module or "").startswith("toco.devices.adb"), (
                        f"Upper layer {py_file} must depend on DeviceDriver HAL, not {node.module}"
                    )
        if resolved in allowed_non_adb_subprocess:
            assert '"adb"' not in text and "'adb'" not in text, f"OCR helper must never invoke adb: {py_file}"


def test_antigravity_plugin_bundle_schema():
    plugin_dir = REPO_ROOT / ".agents" / "plugins" / "toco"
    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    allowed_fields = {
        "name",
        "description",
        "logo",
        "suggestedPrompts",
        "displayName",
        "version",
        "author",
        "homepage",
        "repository",
        "disabled",
    }
    assert set(manifest.keys()).issubset(allowed_fields)
    assert manifest["name"] == "toco"
    assert len(manifest.get("suggestedPrompts", [])) <= 3

    mcp_cfg = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "toco-mobile" in mcp_cfg["mcpServers"]
    cmd = mcp_cfg["mcpServers"]["toco-mobile"]["command"]
    assert cmd == "uv" or cmd.endswith("python") or cmd.endswith("python3")

    skill_md = (plugin_dir / "skills" / "toco-android" / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\nname: toco-android\n")

    for agent_name in ("toco-commander", "toco-operator", "toco-explorer"):
        agent_md = (plugin_dir / "agents" / f"{agent_name}.md").read_text(encoding="utf-8")
        assert f"name: {agent_name}" in agent_md
        assert "subagent: true" in agent_md and "mainAgent: false" in agent_md
