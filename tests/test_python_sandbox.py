"""Tests for isolated read-only `run_python` computation & vision sandbox tool."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import types as mcp_types
from PIL import Image, ImageDraw

from tests.test_tools_e2e import AlwaysCenterDecisionClient, FakeDeviceDriver
from toco.config import TocoSettings
from toco.hosts.mcp_server import build_mcp_server
from toco.runtime.controller import TocoRuntime
from toco.tools.python_sandbox import execute_python_sandbox


def test_python_sandbox_math_decimal_and_dates():
    code = """
nums = [6, 4, 9, 4, 6]
prod = 1
for n in nums:
    prod *= n

expenses = [Decimal("45.50"), Decimal("120.00"), Decimal("34.50")]
total = sum(expenses)

# 3rd Tuesday of October 2026
c = calendar.monthcalendar(2026, 10)
tuesdays = [wk[calendar.TUESDAY] for wk in c if wk[calendar.TUESDAY] != 0]
dt = datetime.datetime.strptime("2026-10-15 14:30", "%Y-%m-%d %H:%M") + datetime.timedelta(minutes=45)
dt2 = datetime.datetime.strptime("Oct 15, 2026", "%b %d, %Y")
print(f"prod={prod} total={total:.2f}")
result = {
    "prod": prod,
    "total": float(total),
    "third_tuesday": f"2026-10-{tuesdays[2]:02d}",
    "arrival": dt.strftime("%H:%M"),
    "parsed_month": dt2.month,
}
"""
    res = execute_python_sandbox(code)
    assert res.ok is True, res.error
    assert res.result == {
        "prod": 5184,
        "total": 200.0,
        "third_tuesday": "2026-10-20",
        "arrival": "15:15",
        "parsed_month": 10,
    }
    assert "prod=5184" in res.stdout


def test_python_sandbox_color_sampling_and_browser_draw_matching():
    # Synthetic 486x1080 BrowserDraw-like palette with 3 target colors at top and 6 swatches below
    img = Image.new("RGB", (486, 1080), (255, 255, 255))
    d = ImageDraw.Draw(img)
    targets = [(255, 20, 147), (0, 0, 128), (148, 0, 211)]
    for i, rgb in enumerate(targets):
        x0 = 90 + i * 110
        d.rectangle((x0, 90, x0 + 80, 150), fill=rgb)

    palette = [
        (255, 0, 0),
        (0, 0, 128),      # target 1
        (0, 128, 0),
        (148, 0, 211),    # target 2
        (255, 165, 0),
        (255, 20, 147),   # target 0
    ]
    swatch_centers_norm = []
    for idx, rgb in enumerate(palette):
        col = idx % 3
        row = idx // 3
        x0 = 80 + col * 120
        y0 = 600 + row * 80
        d.rectangle((x0, y0, x0 + 80, y0 + 56), fill=rgb)
        swatch_centers_norm.append((round((x0 + 40) / 485.0 * 1000, 1), round((y0 + 28) / 1079.0 * 1000, 1)))

    code = f"""
target_pts = [(268, 111), (495, 111), (722, 111)]
palette_pts = {swatch_centers_norm!r}
matches = []
for tx, ty in target_pts:
    t_rgb = sample_rgb(tx, ty)
    best = min(palette_pts, key=lambda p: rgb_distance(t_rgb, sample_rgb(p[0], p[1])))
    matches.append({{"hex": sample_hex(tx, ty), "best_idx": palette_pts.index(best), "dist": round(rgb_distance(t_rgb, sample_rgb(best[0], best[1])), 2)}})

# Also verify out_img generation
out_img = crop_norm(100, 520, 900, 740)
result = matches
"""
    res = execute_python_sandbox(code, image=img)
    assert res.ok is True, res.error
    assert [m["best_idx"] for m in res.result] == [5, 1, 3]
    assert [m["hex"] for m in res.result] == ["#ff1493", "#000080", "#9400d3"]
    assert all(m["dist"] == 0.0 for m in res.result)
    assert res.out_image is not None and res.out_image.size[0] > 300


def test_python_sandbox_security_blocks_os_subprocess_file_dunder_and_timeout():
    forbidden_snippets = [
        "import os\nresult = os.listdir('.')",
        "import subprocess\nsubprocess.run(['adb', 'devices'])",
        "import socket\nsocket.socket()",
        "from pathlib import Path\nresult = Path('/etc/passwd').read_text()",
        "f = open('/etc/passwd')\nresult = f.read()",
        "result = eval('1+1')",
        "result = ().__class__.__bases__[0].__subclasses__()",
        "result = __import__('os').environ",
    ]
    for snippet in forbidden_snippets:
        res = execute_python_sandbox(snippet)
        assert res.ok is False, f"Expected sandbox to reject: {snippet}"
        assert res.error_code == "sandbox_policy_violation"

    # Infinite loop must be killed cleanly by timeout
    res_to = execute_python_sandbox("x = 0\nwhile True:\n    x += 1", timeout_s=0.6)
    assert res_to.ok is False
    assert res_to.error_code == "sandbox_timeout"


def test_run_python_mcp_tool_math_and_visual_output(tmp_path: Path):
    settings = TocoSettings(data_dir=tmp_path / "data", allow_sibling_dev_fallbacks=False)
    rt = TocoRuntime(
        settings,
        driver=FakeDeviceDriver(),
        decision_client=AlwaysCenterDecisionClient(),
        session_title="py_mcp_test",
    )
    server = build_mcp_server(rt)

    async def _run() -> None:
        tools = {t.name for t in await server.list_tools()}
        assert "run_python" in tools

        # Pure math without observe -> text-only response (no unnecessary ImageContent)
        r_math = await server.call_tool("run_python", {"code": "result = 123 * 456\nprint('ok')"})
        assert not any(isinstance(b, mcp_types.ImageContent) for b in r_math.content)
        env_m = json.loads(r_math.content[0].text)
        assert env_m["ok"] is True and env_m["data"]["result"] == 56088

        # Observe then run_python reading latest lossless frame + returning out_img
        await server.call_tool("observe", {})
        r_img = await server.call_tool(
            "run_python",
            {"code": "result = sample_hex(500, 500)\nout_img = crop_norm(200, 200, 800, 800)"},
        )
        assert any(isinstance(b, mcp_types.ImageContent) for b in r_img.content)
        img_blk = next(b for b in r_img.content if isinstance(b, mcp_types.ImageContent))
        assert img_blk.mime_type == "image/png"
        env_i = json.loads(next(b for b in r_img.content if isinstance(b, mcp_types.TextContent)).text)
        assert env_i["ok"] is True and env_i["data"]["result"].startswith("#")
        assert env_i["data"]["out_media_id"].startswith("py_out_")

    try:
        asyncio.run(_run())
    finally:
        rt.close()


def test_python_sandbox_blocks_host_wall_clock_when_disabled():
    # Default allow_host_clock=True still permits datetime.date.today() / datetime.now()
    r_allow = execute_python_sandbox("result = datetime.date.today().year")
    assert r_allow.ok is True and isinstance(r_allow.result, int)

    # With allow_host_clock=False, all wall-clock getters fail cleanly (preloaded & imported)
    blocked_snippets = [
        "result = datetime.date.today()",
        "result = datetime.datetime.now()",
        "result = datetime.datetime.today()",
        "result = datetime.datetime.utcnow()",
        "import datetime as dt\nresult = dt.date.today()",
        "from datetime import date\nresult = date.today()",
        "from datetime import datetime as dt\nresult = dt.now()",
    ]
    for snippet in blocked_snippets:
        res = execute_python_sandbox(snippet, allow_host_clock=False)
        assert res.ok is False, f"Expected host clock call to fail: {snippet}"
        assert "Host wall clock is disabled" in (res.error or "")

    # Deterministic date arithmetic, weekday inference, strptime/strftime, and calendar still work
    arith_code = """
import datetime as dt
from datetime import date, timedelta
d = date(2025, 10, 4)
parsed = dt.datetime.strptime("2025-10-10", "%Y-%m-%d") + timedelta(days=1)
years_sat = [y for y in range(2023, 2028) if date(y, 10, 4).weekday() == calendar.SATURDAY]
result = {
    "weekday": d.weekday(),
    "next_day": parsed.strftime("%m/%d/%Y"),
    "years_sat": years_sat,
}
"""
    r_ok = execute_python_sandbox(arith_code, allow_host_clock=False)
    assert r_ok.ok is True, r_ok.error
    assert r_ok.result == {
        "weekday": 5,
        "next_day": "10/11/2025",
        "years_sat": [2025],
    }

