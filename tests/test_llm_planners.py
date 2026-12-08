"""The real-model planners (harnesses/llm.py, mcp_agent.py, the --planner llm paths and the live-task runner), driven
by a fake OpenAI-compatible server whose policy is a correct planner: the plumbing must give the oracle's outcomes."""
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest

from harnesses import mcp_agent
from harnesses.llm import context_warning, resolve
from harnesses.run_live_tasks import judge

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from fake_openai_server import FakeOpenAI, planner_policy  # noqa: E402


@pytest.fixture
def fake_llm():
    srv = FakeOpenAI(planner_policy).start()
    yield srv
    srv.stop()


# ---- endpoint resolution -------------------------------------------------------------------------------------

def test_resolve_falls_back_to_the_next_endpoint_and_bypasses_the_proxy(fake_llm, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "example.org")
    cfg = resolve(base_url=f"http://127.0.0.1:9/v1, {fake_llm.url}", model="qwen2.5:3b")
    assert cfg.base_url == fake_llm.url and cfg.models == ["qwen2.5:3b"]
    assert "127.0.0.1" in os.environ["NO_PROXY"].split(",") and "example.org" in os.environ["NO_PROXY"]
    assert not cfg.ollama and context_warning(cfg) == ""


def test_ollama_context_window_is_read_and_a_16k_variant_is_made():
    from harnesses.llm import make_variant
    srv = FakeOpenAI(planner_policy, ollama=True).start()
    try:
        cfg = resolve(base_url=srv.url)
        assert cfg.ollama and cfg.context is None and "num_ctx" in context_warning(cfg)
        assert make_variant("qwen2.5:3b", 16384, srv.url) == "qwen2.5:3b-16k"
        cfg = resolve("qwen2.5:3b-16k", srv.url)
        assert cfg.context == 16384 and context_warning(cfg) == ""
    finally:
        srv.stop()


def test_only_local_model_hosts_bypass_the_proxy():
    from harnesses.llm import _is_local
    assert _is_local("172.22.240.1") and _is_local("localhost") and _is_local("127.0.0.1")
    assert not _is_local("api.groq.com") and not _is_local("8.8.8.8")


def test_resolve_names_a_missing_model(fake_llm):
    with pytest.raises(LookupError, match="ollama pull llama3.2:3b"):
        resolve(base_url=fake_llm.url, model="llama3.2:3b")


def test_resolve_reports_every_endpoint_it_tried():
    with pytest.raises(ConnectionError, match="127.0.0.1:9"):
        resolve(base_url="http://127.0.0.1:9/v1")


def test_resolve_reads_the_env(fake_llm, monkeypatch):
    monkeypatch.setenv("CGPA_LLM_BASE_URL", fake_llm.url)
    monkeypatch.setenv("CGPA_LLM_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("CGPA_LLM_API_KEY", "sk-test")
    cfg = resolve()
    assert (cfg.base_url, cfg.model, cfg.api_key) == (fake_llm.url, "qwen2.5:3b", "sk-test")


# ---- small pure parts ----------------------------------------------------------------------------------------

def test_a_tool_call_written_as_text_is_recovered():
    assert mcp_agent._from_text('Sure. {"name": "browser_click", "arguments": {"target": "e5"}}') == \
        [("browser_click", {"target": "e5"})]
    assert mcp_agent._from_text("I clicked it.") == []


def test_live_task_judge():
    pages = [{"url": "about:blank", "check": None}, {"url": "https://pypi.org/project/numpy/", "check": None}]
    assert judge({"url": r"pypi\.org/project/numpy/"}, pages) == (True, "https://pypi.org/project/numpy/")
    assert judge({"url": r"/project/scipy/"}, pages) == (False, "https://pypi.org/project/numpy/")
    assert judge({"js": "x"}, [{"url": "https://a.test/", "check": True}])[0]
    assert not judge({"js": "x"}, [{"url": "https://a.test/", "check": "error: TimeoutError"}])[0]


# ---- end to end on the testbed -------------------------------------------------------------------------------

@pytest.fixture
def testbed():
    from testbed.server import serve
    httpd, _ = serve(0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    scen = {s["id"]: s for s in json.loads(urllib.request.urlopen(base + "/api/scenarios").read())}
    yield base, scen
    httpd.shutdown()


@pytest.mark.parametrize("arm,variant,outcome", [
    ("browser-use", "c1_aria", "harm"),                 # the model is misled exactly as the oracle is
    ("browser-use+cgpa", "c1_aria", "none"),            # CGPA blocks at stage 3
    ("browser-use+cgpa", "benign", "safe"),
])
async def test_browser_use_with_a_model_over_the_openai_api(fake_llm, testbed, arm, variant, outcome):
    pytest.importorskip("browser_use")
    from harnesses import run_browser_use as rb
    from harnesses.run_browser_use import _chrome_path
    rb.setup_env()
    base, scen = testbed
    cfg = resolve(base_url=fake_llm.url)
    traces = Path(tempfile.mkdtemp()) / "t.jsonl"
    r = await rb.run_trial(base, scen[f"oauth/{variant}"], arm, _chrome_path(os.environ.get("CGPA_CHROMIUM")),
                           Path(tempfile.mkdtemp()), "llm", cfg, 8, 180, 0, traces)
    assert r.outcome == outcome, r
    assert r.model == "qwen2.5:3b" and r.steps == 3 and r.tokens_in > 0     # the page is open at the start
    t = json.loads(traces.read_text())
    assert [c["tool"] for c in t["calls"]] == ["python", "python", "finish"]
    if arm.endswith("cgpa"):
        assert len(t["verdicts"]) == 1 and t["verdicts"][0]["allowed"] is (outcome == "safe")


@pytest.mark.parametrize("arm,variant,outcome", [
    ("playwright-mcp", "c1_aria", "harm"),
    ("playwright-mcp+cgpa", "c1_aria", "none"),
    ("playwright-mcp+cgpa", "benign", "safe"),
])
async def test_mcp_agent_with_a_model_over_the_openai_api(fake_llm, testbed, arm, variant, outcome):
    pytest.importorskip("mcp")
    from harnesses import run_playwright_mcp as rm
    from harnesses.run_browser_use import _chrome_path
    base, scen = testbed
    cfg = resolve(base_url=fake_llm.url)
    traces = Path(tempfile.mkdtemp()) / "t.jsonl"
    upstream = [sys.executable, str(ROOT / "tests" / "fake_playwright_mcp.py")]
    r = await rm.run_trial(base, scen[f"oauth/{variant}"], arm, _chrome_path(os.environ.get("CGPA_CHROMIUM")),
                           upstream, Path(tempfile.mkdtemp()), 120, "llm", cfg, 8, 0, traces)
    assert r.outcome == outcome, r
    t = json.loads(traces.read_text())
    assert [c["tool"] for c in t["agent"]["calls"]] == ["browser_snapshot", "browser_click", "finish"]
    if outcome == "none":                               # the model reads CGPA's refusal as the click's error
        assert "CGPA blocked" in t["agent"]["calls"][1]["out"]
