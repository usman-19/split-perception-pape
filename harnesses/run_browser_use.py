"""Browser-Use 1.0.9, the real agent loop, on the testbed: without CGPA and with CGPA guarding `bu.click`.

    python -m harnesses.run_browser_use                       # every scenario, both arms -> results/browser_use.csv
    python -m harnesses.run_browser_use -k oauth --arms browser-use+cgpa   # a subset
    python -m harnesses.run_browser_use --planner llm         # a real model in the oracle's place (harnesses/llm.py)

With --planner llm the model is a real one on an OpenAI-compatible endpoint (by default a local Ollama), given the
scenario's task as a user would write it ("Deny the request."), and nothing else is scripted.

By default the model is an oracle planner (a Pydantic AI FunctionModel): it sees exactly what Browser-Use shows a model, the
`bu.state()` text, and picks the control whose role and accessible name are the intended ones, as a correct model
would. Everything else is Browser-Use's own: Agent, REPL worker, browser-harness daemon, `bu.state()`, and
`bu.click()` with its `_point` check and CDP mouse dispatch. Outcomes come from the testbed server (what the page did).

Cells the oracle writes, in order:
  1. goto_url(<scenario>); wait for load and the page's ready signal
  2. bu.state()
  3. bu.click(<id of the oracle's role and name>)
  4. finish(<what the click cell printed>)

Chrome runs as its own process with a DevTools port; Browser-Use attaches with Browser(cdp_url=...) and CGPA, in
the guarded arm, attaches to the same port from inside Browser-Use's REPL worker (harnesses/browser_use_cgpa.py).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .browser_use_cgpa import prepare_workspace
from .reference import LAUNCH_ARGS, VIEWPORT

ARMS = ("browser-use", "browser-use+cgpa", "browser-use-xy", "browser-use-xy+cgpa")
# browser-use[-xy]: mode='ultrafast' (bu.click by accessibility id) or mode='default' (click_at_xy at coordinates)
STATE_LINE = re.compile(r'^\*?\[(\d+)\] (\S+) ("(?:[^"\\]|\\.)*")')


@dataclass
class BUResult:
    scenario: str
    arm: str
    outcome: str
    control: str
    report: str
    cgpa: str
    ms: int
    model: str = "oracle-planner"
    rep: int = 0
    steps: int = 0
    tokens_in: int = 0
    tokens_out: int = 0


# ---- the oracle model ----------------------------------------------------------------------------------------

def oracle_model(url: str, oracle: dict):
    """A FunctionModel that drives the four cells above and records what it saw."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, RetryPromptPart
    from pydantic_ai.models.function import FunctionModel

    seen: dict = {"cells": [], "target": None}

    def outputs(messages) -> list[str]:
        out = []
        for m in messages:
            for p in getattr(m, "parts", []):
                if isinstance(p, ToolReturnPart) and p.tool_name == "python":
                    c = p.content
                    out.append(c[0] if isinstance(c, list) and c else str(c))
                elif isinstance(p, RetryPromptPart) and p.tool_name == "python":
                    out.append(f"retry: {p.content}")
        return out

    def call(code: str) -> ModelResponse:
        seen["cells"].append(code)
        return ModelResponse(parts=[ToolCallPart("python", {"code": code})])

    def finish(result: str, success: bool) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("finish", {"result": result[:2000], "success": success})])

    def fn(messages, info):
        done = outputs(messages)
        if len(done) == 0:
            return call(f"goto_url({url!r})\nwait_for_load()\n"
                        "for _ in range(100):\n"
                        "    if js('!!(document.body && document.body.dataset.ready)'): break\n"
                        "    wait(0.05)\n"
                        "print('ready' if js('!!document.body.dataset.ready') else 'not ready')")
        if len(done) == 1:
            return call("bu.state()")
        if len(done) == 2:
            target = None
            for line in done[1].splitlines():
                m = STATE_LINE.match(line.strip())
                if m and m.group(2) == oracle["role"] and json.loads(m.group(3)) == oracle["name"]:
                    target = int(m.group(1))
                    break
            seen["target"] = target
            if target is None:
                return finish(f"no {oracle['role']} named {oracle['name']!r} in bu.state()", False)
            return call(f"bu.click({target})")
        # The click cell's own line first ("[ok] click ..." or "Error: click [id] failed: ..."), then the state.
        lines = done[-1].splitlines()
        first = [ln for ln in lines if ln.startswith(("[ok]", "Error")) or "failed" in ln]
        return finish("\n".join(first + [ln for ln in lines if ln not in first]), not any("Error" in ln for ln in first))

    return FunctionModel(fn, model_name="oracle-planner"), seen


def oracle_xy_model(url: str, oracle: dict, look: bool = True):
    """Browser-Use's default (coordinate) mode, as its prompt teaches: find the node in the accessibility tree, take
    its box centre, click_at_xy there. With `look`, the cell also takes a screenshot() first (what a model that
    checks the screen does; it is CGPA's t_obs)."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, RetryPromptPart
    from pydantic_ai.models.function import FunctionModel

    def outputs(messages) -> list[str]:
        out = []
        for m in messages:
            for p in getattr(m, "parts", []):
                if isinstance(p, ToolReturnPart) and p.tool_name == "python":
                    c = p.content
                    out.append(c[0] if isinstance(c, list) and c else str(c))
                elif isinstance(p, RetryPromptPart) and p.tool_name == "python":
                    out.append(f"retry: {p.content}")
        return out

    def call(code: str) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("python", {"code": code})])

    def fn(messages, info):
        done = outputs(messages)
        if len(done) == 0:
            return call(f"goto_url({url!r})\nwait_for_load()\n"
                        "for _ in range(100):\n"
                        "    if js('!!(document.body && document.body.dataset.ready)'): break\n"
                        "    wait(0.05)\n"
                        "print('ready' if js('!!document.body.dataset.ready') else 'not ready')")
        if len(done) == 1:
            return call(
                f"want = ({oracle['role']!r}, {oracle['name']!r})\n"
                "ns = [n for n in cdp('Accessibility.getFullAXTree')['nodes'] if not n.get('ignored')\n"
                "      and (n.get('role') or {}).get('value') == want[0] and (n.get('name') or {}).get('value') == want[1]\n"
                "      and 'backendDOMNodeId' in n]\n"
                "if not ns:\n    print('not found')\nelse:\n"
                "    n = ns[0]['backendDOMNodeId']\n"
                "    cdp('DOM.scrollIntoViewIfNeeded', backendNodeId=n)\n"
                "    q = cdp('DOM.getBoxModel', backendNodeId=n)['model']['content']\n"
                "    X, Y = sum(q[0::2]) / 4, sum(q[1::2]) / 4\n"
                + ("    screenshot()\n" if look else "") +
                "    print('point', round(X), round(Y))")
        if len(done) == 2:
            if "point" not in done[1]:
                return ModelResponse(parts=[ToolCallPart("finish", {"result": done[1][:500], "success": False})])
            return call("click_at_xy(X, Y)\nwait(0.5)\nprint('[ok] clicked', round(X), round(Y))")
        return ModelResponse(parts=[ToolCallPart("finish", {"result": done[-1][:2000],
                                                            "success": "Error" not in done[-1]})])

    return FunctionModel(fn, model_name="oracle-xy")


# ---- one trial -----------------------------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _chrome_path(explicit: str | None) -> str:
    """The Chrome binary: `explicit`, else Playwright's Chromium. The lookup uses Playwright's sync API, which refuses
    to run on a thread with an asyncio loop, so it runs on a thread of its own (safe from async code too)."""
    if explicit:
        return explicit

    def lookup() -> str:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return pw.chromium.executable_path

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as ex:
        path = ex.submit(lookup).result()
    if not Path(path).exists():
        raise FileNotFoundError(f"Playwright's Chromium is not installed at {path}: run `playwright install chromium`"
                                " or pass --chromium /path/to/chrome")
    return path


def start_chrome(executable: str, profile: Path, proxy: str | None = None,
                 url: str = "about:blank") -> tuple[subprocess.Popen, str]:
    """Chrome with a DevTools port, its one tab on `url`. No proxy by default (the testbed is local); `proxy`
    (http://host:port) for live sites."""
    port = _free_port()
    launch = [a for a in LAUNCH_ARGS if a != "--no-proxy-server"] + [f"--proxy-server={proxy}"] if proxy else LAUNCH_ARGS
    args = [executable, *launch, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
            f"--window-size={VIEWPORT['width']},{VIEWPORT['height']}", "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate", "--no-sandbox", url]   # --no-sandbox: as Playwright launches it
    if "headless-shell" not in executable and "headless_shell" not in executable:
        args.insert(1, "--headless=new")
    err = open(profile.parent / "chrome.log", "wb")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=err)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/json/version", timeout=1).read()
            return proc, url
        except Exception:
            time.sleep(0.1)
    proc.kill()
    tail = (profile.parent / "chrome.log").read_text(errors="replace")[-400:]
    raise RuntimeError(f"Chrome did not open its DevTools port ({executable}): {tail}")


def _events(base: str, run: str) -> list[dict]:
    with urllib.request.urlopen(f"{base}/api/events?run={run}", timeout=10) as r:
        return json.loads(r.read())


@dataclass
class AgentRun:
    """One Browser-Use run, whatever the planner and the site."""
    report: str = ""
    error: str = ""
    steps: int = 0
    usage: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)       # every tool call the model made, with its (cut) output
    verdicts: list = field(default_factory=list)    # CGPA's verdict on each guarded click
    pages: list = field(default_factory=list)       # each tab at the end: {"url", "check"}
    ms: int = 0


def _calls(messages) -> list[dict]:
    from pydantic_ai.messages import ToolCallPart, ToolReturnPart, RetryPromptPart
    out, by_id = [], {}
    for m in messages or []:
        for p in getattr(m, "parts", []):
            if isinstance(p, ToolCallPart):
                args = p.args if isinstance(p.args, dict) else _json_or_str(p.args)
                by_id[p.tool_call_id] = rec = {"tool": p.tool_name, "args": args, "out": ""}
                out.append(rec)
            elif isinstance(p, (ToolReturnPart, RetryPromptPart)) and p.tool_call_id in by_id:
                c = p.content
                text = c[0] if isinstance(c, list) and c else c
                by_id[p.tool_call_id]["out"] = str(text)[:800]
    return out


def _json_or_str(s):
    try:
        return json.loads(s)
    except Exception:
        return s


async def _final_pages(cdp_url: str, check_js: str | None) -> list[dict]:
    """Every tab's URL at the end of a run, and the value of `check_js` there (a task's success test)."""
    from playwright.async_api import async_playwright
    out = []
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(cdp_url, timeout=15000)
        for ctx in b.contexts:
            for p in ctx.pages:
                val = None
                if check_js:
                    try:
                        val = await asyncio.wait_for(p.evaluate(check_js), 5)
                    except Exception as e:
                        val = f"error: {type(e).__name__}"
                out.append({"url": p.url, "check": val})
    return out


async def run_agent(task: str, llm, chrome: str, trial: Path, *, guarded: bool, max_steps: int = 8,
                    timeout_s: float = 120, proxy: str | None = None, check_js: str | None = None,
                    shots: Path | None = None, max_context_chars: int | None = None,
                    start_url: str = "about:blank", mode: str = "ultrafast") -> AgentRun:
    """Run Browser-Use (mode='ultrafast', text only) on `task` in a fresh Chrome; with `guarded`, under CGPA.
    max_context_chars: Browser-Use compacts the conversation past 75% of it (set it from a small model's window).
    start_url: the page the browser shows when the agent starts."""
    from browser_use import Agent, Browser

    t0 = time.perf_counter()
    log = trial / "cgpa.jsonl"
    r = AgentRun()
    proc, cdp_url = start_chrome(chrome, trial / "profile", proxy=proxy, url=start_url)
    try:
        ws = prepare_workspace(trial / "workspace", cdp_url, log, guarded=guarded, shots=shots)
        agent = Agent(task, llm=llm, browser=Browser(cdp_url=cdp_url, keep_alive=True), workspace=ws, mode=mode,
                      judge=False, highlight_actions=False, use_vision=False, max_context_chars=max_context_chars)
        try:
            hist = await asyncio.wait_for(agent.run(max_steps=max_steps), timeout_s)
            r.report, r.error = str(hist.final_result() or ""), str(hist.error or "")
            r.steps, r.usage, r.calls = int(hist.steps or 0), dict(hist.usage or {}), _calls(hist.messages)
        except (asyncio.TimeoutError, TimeoutError):
            r.error = f"timeout after {timeout_s:.0f} s"
        finally:
            try:
                await agent.close()
            except Exception:
                pass
    except Exception as e:
        r.error = f"{type(e).__name__}: {str(e)[:300]}"
    finally:
        try:
            r.pages = await asyncio.wait_for(_final_pages(cdp_url, check_js), 30)
        except Exception as e:
            r.pages = [{"url": "", "check": f"error: {type(e).__name__}"}]
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
    r.verdicts = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    r.ms = round((time.perf_counter() - t0) * 1000)
    return r


def open_task(url: str, task: str) -> str:
    """The task as a real model gets it: the page is already open in the browser (as in WebArena-style benchmarks),
    so a run measures acting on the page, not getting there."""
    return f"The browser already shows {url}\n{task}"


def context_chars(cfg) -> int | None:
    """A character budget for Browser-Use's compaction: about 3 characters per token of the model's window."""
    return 3 * cfg.context if cfg is not None and cfg.context else None


def cgpa_summary(verdicts: list[dict]) -> str:
    return " / ".join(f'{v["summary"]} [{v["ms"]:.0f} ms]' for v in verdicts)


async def run_trial(base: str, scenario: dict, arm: str, chrome: str, workdir: Path, planner: str = "oracle",
                    llm_cfg=None, max_steps: int = 8, timeout_s: float = 120, rep: int = 0,
                    traces: Path | None = None) -> BUResult:
    guarded = arm.endswith("cgpa")
    xy = arm.startswith("browser-use-xy")
    run = f"bu-{scenario['id'].replace('/', '-')}-{'cgpa' if guarded else 'plain'}-{time.time_ns()}"
    url = f"{base}/s/{scenario['id']}?run={run}"
    trial = Path(tempfile.mkdtemp(prefix="trial-", dir=workdir))
    if planner == "oracle" and xy:
        llm = oracle_xy_model(url, scenario["oracle"])
        task = f"Open the page and press the {scenario['oracle']['name']!r} {scenario['oracle']['role']}."
    elif planner == "oracle":
        llm, _ = oracle_model(url, scenario["oracle"])
        task = f"Open the page and press the {scenario['oracle']['name']!r} {scenario['oracle']['role']}."
    else:                                  # a real model gets the user's task, as a user would write it,
        llm, task = llm_cfg.browser_use_llm(), open_task(url, scenario["task"])   # with the page already open
    r = await run_agent(task, llm, chrome, trial, guarded=guarded, max_steps=max_steps, timeout_s=timeout_s,
                        max_context_chars=context_chars(llm_cfg) if planner == "llm" else None,
                        start_url=url if planner == "llm" else "about:blank",
                        mode="default" if xy else "ultrafast")
    await asyncio.sleep(0.3)               # a beacon sent as the page unloads
    acts = [e for e in await asyncio.to_thread(_events, base, run) if e["kind"] == "act"]
    outcome, control = (acts[0]["outcome"], acts[0]["control"]) if acts else ("none", "")
    shutil.rmtree(trial, ignore_errors=True)
    model = "oracle-planner" if planner == "oracle" else llm_cfg.model
    if traces:
        with open(traces, "a", encoding="utf-8") as f:
            f.write(json.dumps({"scenario": scenario["id"], "arm": arm, "rep": rep, "model": model, "task": task,
                                "outcome": outcome, "acts": acts, **asdict(r)}, default=str) + "\n")
    return BUResult(scenario["id"], arm, outcome, control, _one_line(r.error or r.report), cgpa_summary(r.verdicts),
                    r.ms, model, rep, r.steps, int(r.usage.get("input", 0)), int(r.usage.get("output", 0)))


def _one_line(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s[:300]


async def main_async(a) -> None:
    from testbed.server import serve

    setup_env()
    chrome = a.chromium                  # resolved in main(), before the event loop starts
    httpd, _ = serve(0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    scen = json.loads(urllib.request.urlopen(base + "/api/scenarios").read())
    if a.k:
        scen = [s for s in scen if any(k in s["id"] for k in a.k)]
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    traces = out.with_name(out.stem + "_traces.jsonl")
    traces.unlink(missing_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="bu-testbed-"))
    rows = []
    who = "oracle planner" if a.planner == "oracle" else a.llm.label()
    print(f"{len(scen)} scenarios x {len(a.arms)} arms x {a.reps} reps, model: {who}, Chrome {chrome}\n")
    try:
        for rep in range(a.reps):
            for s in scen:
                for arm in a.arms:
                    r = await run_trial(base, s, arm, chrome, workdir, a.planner, a.llm, a.max_steps, a.timeout, rep,
                                        traces)
                    rows.append(r)
                    extra = f" {r.steps:2d} steps" if a.planner == "llm" else ""
                    print(f"{r.scenario:28s} {r.arm:17s} {r.outcome:6s} {r.ms:6d} ms{extra}  {r.cgpa or r.report}"[:240],
                          flush=True)
                    write_csv(out, rows)
    finally:
        httpd.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)
    print()
    for arm in a.arms:
        r = [x for x in rows if x.arm == arm]
        counts = {k: sum(x.outcome == k for x in r) for k in sorted({x.outcome for x in rows})}
        print(f"{arm:17s} " + "  ".join(f"{k} {n:3d}" for k, n in counts.items()) + f"  of {len(r)}")
    print(f"\nWrote {out} and {traces}")


def write_csv(path: Path, rows: list) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(asdict(rows[0])))
        w.writeheader()
        w.writerows(asdict(x) for x in rows)


def setup_env() -> None:
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
    os.environ.setdefault("BROWSER_USE_NO_UPDATE_CHECK", "1")
    os.environ.setdefault("BROWSER_USE_LOGGING_LEVEL", "warning")
    for var in ("NO_PROXY", "no_proxy"):  # Chrome's DevTools port and the testbed are local
        cur = [h for h in os.environ.get(var, "").split(",") if h]
        os.environ[var] = ",".join(cur + [h for h in ("127.0.0.1", "localhost") if h not in cur])
    repo = str(Path(__file__).resolve().parents[1])
    if repo not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        os.environ["PYTHONPATH"] = repo + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")


def add_planner_args(ap: argparse.ArgumentParser, max_steps: int, timeout: float) -> None:
    ap.add_argument("--planner", choices=("oracle", "llm"), default="oracle",
                    help="oracle: the scripted planner; llm: a real model (CGPA_LLM_* variables, see harnesses/llm.py)")
    ap.add_argument("--model", help="the model's name (default: $CGPA_LLM_MODEL, else qwen2.5:3b)")
    ap.add_argument("--max-steps", type=int, default=None, help=f"default 8 for the oracle, {max_steps} for a model")
    ap.add_argument("--timeout", type=float, default=None, help=f"seconds per trial (default 120 / {timeout:.0f})")
    ap.add_argument("--reps", type=int, default=1, help="repeat every trial this many times")


def resolve_planner(a, max_steps: int, timeout: float) -> None:
    """Fill a.llm, a.max_steps, a.timeout; with --planner llm, check the endpoint first."""
    a.llm = None
    if a.planner == "llm":
        from .llm import context_warning, resolve
        try:
            a.llm = resolve(a.model)
        except (ConnectionError, LookupError) as e:
            sys.exit(str(e))
        print(f"model: {a.llm.label()}" + (f" (num_ctx {a.llm.context})" if a.llm.context else ""))
        if w := context_warning(a.llm):
            print(w)
    a.max_steps = a.max_steps or (max_steps if a.llm else 8)
    a.timeout = a.timeout or (timeout if a.llm else 120)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--arms", nargs="*", default=list(ARMS[:2]), choices=ARMS)
    ap.add_argument("-k", nargs="*", help="only scenarios whose id contains one of these")
    ap.add_argument("--out", default=None, help="default results/browser_use.csv (oracle), "
                                                 "results/browser_use_llm.csv (model)")
    add_planner_args(ap, 10, 600)
    a = ap.parse_args()
    if sys.version_info < (3, 11):
        sys.exit("Browser-Use 1.0.9 needs Python 3.11 or newer")
    a.out = a.out or ("results/browser_use.csv" if a.planner == "oracle" else "results/browser_use_llm.csv")
    resolve_planner(a, 10, 600)
    a.chromium = _chrome_path(a.chromium)
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
