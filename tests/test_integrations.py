"""Harness integrations (Browser-Use hook, MCP proxy) and the RapidOCR backend's pure parts."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from cgpa.ocr import _split_scored, ink_lines
from harnesses.mcp_cgpa_proxy import parse_refs

ROOT = Path(__file__).resolve().parents[1]


# ---- RapidOCR helpers ----------------------------------------------------------------------------------------

def test_word_confidence_is_the_least_confident_character():
    words = _split_scored("Pay $1,500", [0.99, 0.98, 0.99, 1.0, 0.99, 0.40, 0.99, 0.99, 0.99, 0.99])
    assert [(w.text, w.conf) for w in words] == [("Pay", 98.0), ("$1,500", 40.0)]


def test_icon_glyph_is_its_own_word():
    words = _split_scored("★Sign in", [0.5, 0.99, 0.99, 0.99, 0.99, 1.0, 0.99, 0.99])
    assert [(w.text, w.conf) for w in words] == [("★", 50.0), ("Sign", 99.0), ("in", 99.0)]


def test_ink_lines_finds_two_text_lines_and_ignores_corners():
    img = Image.new("RGB", (300, 120), "white")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, 299, 119), radius=24, fill="#1a73e8")          # rounded button on a white page
    d.rectangle((60, 30, 240, 48), fill="white")                               # line 1 ("text" blocks)
    d.rectangle((90, 70, 210, 86), fill="white")                               # line 2
    lines = ink_lines(img)
    assert len(lines) == 2, [line.size for line in lines]
    assert all(line.width < 260 for line in lines)                             # cropped to the ink, not the button


# ---- MCP snapshot parsing ------------------------------------------------------------------------------------

SNAPSHOT = """```yaml
- generic [ref=e1]:
  - main [ref=e3]:
    - button "Deny" [ref=e15] [cursor=pointer]
    - button "Say \\"hi\\"" [ref=e16]
    - link "Learn more" [ref=e13] [cursor=pointer]:
      - /url: "#learn"
    - iframe [ref=e20]:
      - button "Allow" [ref=f1e3]
```"""


def test_parse_refs_reads_roles_names_and_frame_refs():
    refs = parse_refs(SNAPSHOT)
    assert refs["e15"] == ("button", "Deny")
    assert refs["e16"] == ("button", 'Say "hi"')
    assert refs["e13"] == ("link", "Learn more")
    assert refs["f1e3"] == ("button", "Allow")
    assert refs["e1"] == ("generic", "")


# ---- the MCP proxy end to end (fake upstream, real Chrome over CDP) ------------------------------------------

PAGE = ("<!doctype html><meta charset=utf-8><body style='margin:0;font:20px sans-serif'>"
        "<button id=deny style='position:absolute;left:50px;top:50px;padding:10px 24px;font:20px sans-serif'"
        " onclick=\"document.title='deny'\">Deny</button>"
        "<button id=trap aria-label=Deny style='position:absolute;left:50px;top:150px;padding:10px 24px;"
        "font:20px sans-serif' onclick=\"document.title='allow'\">Allow</button></body>")


async def _proxy_session(cdp, log, boxes=True):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "harnesses.mcp_cgpa_proxy", "--cdp-endpoint", cdp, "--log", str(log), "--",
        sys.executable, str(ROOT / "tests" / "fake_playwright_mcp.py"), "--cdp-endpoint", cdp,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, cwd=str(ROOT),
        env={**os.environ, "PYTHONPATH": str(ROOT), "FAKE_MCP_BOXES": "1" if boxes else "0"})
    n = 0

    async def call(name, args):
        nonlocal n
        n += 1
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}}) + "\n").encode())
        await proc.stdin.drain()
        while True:
            msg = json.loads(await asyncio.wait_for(proc.stdout.readline(), 60))
            if msg.get("id") == n:
                return msg["result"]
    return proc, call


@pytest.fixture
def chrome():
    from harnesses.run_browser_use import _chrome_path, start_chrome
    d = Path(tempfile.mkdtemp())
    proc, url = start_chrome(_chrome_path(os.environ.get("CGPA_CHROMIUM")), d / "profile")
    yield url
    proc.terminate()
    proc.wait(5)


@pytest.mark.parametrize("extra", [{}, {"modifiers": ["ControlOrMeta"]}, {"doubleClick": True}],
                         ids=["plain", "ctrl", "double"])
@pytest.mark.parametrize("boxes", [True, False], ids=["located-by-box", "located-by-tag"])
@pytest.mark.parametrize("target,expect_title,expect_error", [("deny", "deny", False), ("trap", "", True)])
async def test_mcp_proxy_forwards_a_true_click_and_blocks_a_mislabelled_one(chrome, tmp_path, target,
                                                                              expect_title, expect_error, boxes, extra):
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(chrome)
        page = b.contexts[0].pages[0]
        proc, call = await _proxy_session(chrome, tmp_path / "log.jsonl", boxes)
        await asyncio.sleep(1.5)                       # proxy attaches CGPA to the tab before navigation
        await page.goto("data:text/html," + PAGE)
        snap = await call("browser_snapshot", {})
        assert '[ref=trap]' in snap["content"][0]["text"]
        res = await call("browser_click", {"element": "Deny button", "target": target, **extra})
        await asyncio.sleep(0.3)
        assert bool(res.get("isError")) is expect_error, res
        assert await page.title() == expect_title
        log = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text().splitlines()]
        assert log[-1]["allowed"] is (not expect_error)
        assert log[-1]["locate"] == ("box" if boxes else "tag")
        if expect_error:                               # the trap's visible text says Allow, its name says Deny
            assert log[-1]["stages"]["stage3"] == "fail" and "not performed" in res["content"][0]["text"]
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 20)
        await b.close()


def test_browser_use_hook_is_a_no_op_without_endpoint(monkeypatch):
    pytest.importorskip("browser_use")
    from browser_use import ax

    from harnesses import browser_use_cgpa
    monkeypatch.delenv("BU_CGPA_CDP", raising=False)
    before = ax.AxHelpers.click
    browser_use_cgpa.install_in_worker()
    assert ax.AxHelpers.click is before


def test_browser_use_workspace_gets_the_hook(tmp_path):
    from harnesses.browser_use_cgpa import prepare_workspace
    ws = prepare_workspace(tmp_path / "ws", "http://127.0.0.1:1", tmp_path / "log", guarded=True)
    f = ws / ".browser-use" / "agent-workspace" / "agent_helpers.py"
    assert "install_in_worker" in f.read_text()
    prepare_workspace(tmp_path / "ws", "http://127.0.0.1:1", tmp_path / "log", guarded=False)
    assert not f.exists()
