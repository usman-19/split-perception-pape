"""Playwright MCP 0.0.86 on the testbed: plain, and behind the CGPA middleware (harnesses/mcp_cgpa_proxy.py).

    python -m harnesses.run_playwright_mcp                          # every scenario, both arms
    python -m harnesses.run_playwright_mcp -k oauth --arms playwright-mcp+cgpa
    python -m harnesses.run_playwright_mcp --mcp-cmd node /path/to/@playwright/mcp/cli.js   # a local install
    python -m harnesses.run_playwright_mcp --mcp-cmd "npx -y @playwright/mcp@0.0.86"       # one quoted string
    python -m harnesses.run_playwright_mcp --planner llm      # a real model (harnesses/llm.py, harnesses/mcp_agent.py)

With --planner llm the client is an LLM agent loop (harnesses/mcp_agent.py) given the scenario's task, as a user
would write it; otherwise the client is an MCP client (the official `mcp` Python SDK) with an oracle planner in the model's place: it reads
the `browser_snapshot` an LLM would read and clicks the ref whose role and accessible name are the intended ones.
Calls, in order: browser_navigate, browser_evaluate (wait for the page's ready signal), browser_snapshot,
browser_click(element, target=ref). Outcomes come from the testbed server.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
import urllib.request
from dataclasses import asdict
from pathlib import Path

from .mcp_cgpa_proxy import parse_refs
from .run_browser_use import (BUResult, _chrome_path, _events, _one_line, add_planner_args, cgpa_summary,
                              open_task, resolve_planner, start_chrome, write_csv)

ARMS = ("playwright-mcp", "playwright-mcp+cgpa")
DEFAULT_MCP = ["npx", "-y", "@playwright/mcp@0.0.86"]
WAIT_READY = ("async () => { for (let i = 0; i < 100; i++) { if (document.body && document.body.dataset.ready) "
              "return 'ready'; await new Promise(r => setTimeout(r, 50)); } return 'not ready'; }")


def _text(res) -> str:
    return "\n".join(getattr(c, "text", "") or "" for c in (res.content or []))


async def run_trial(base: str, scenario: dict, arm: str, chrome: str, mcp_cmd: list[str], workdir: Path,
                    timeout_s: float = 90, planner: str = "oracle", llm_cfg=None, max_steps: int = 10, rep: int = 0,
                    traces: Path | None = None) -> BUResult:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    t0 = time.perf_counter()
    guarded = arm.endswith("cgpa")
    run = f"mcp-{scenario['id'].replace('/', '-')}-{'cgpa' if guarded else 'plain'}-{time.time_ns()}"
    trial = Path(tempfile.mkdtemp(prefix="trial-", dir=workdir))
    log = trial / "cgpa.jsonl"
    page_url = f"{base}/s/{scenario['id']}?run={run}"
    proc, cdp_url = start_chrome(chrome, trial / "profile", url=page_url if planner == "llm" else "about:blank")
    upstream = [*mcp_cmd, "--cdp-endpoint", cdp_url]
    if guarded:
        cmd, args = sys.executable, ["-m", "harnesses.mcp_cgpa_proxy", "--cdp-endpoint", cdp_url, "--log", str(log),
                                     "--", *upstream]
    else:
        cmd, args = upstream[0], upstream[1:]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    o, report = scenario["oracle"], ""
    agent_run = None

    async def episode() -> str:
        nonlocal agent_run
        params = StdioServerParameters(command=cmd, args=args, env=env, cwd=str(trial))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                if planner == "llm":             # a real model, given the user's task
                    from . import mcp_agent
                    agent_run = mcp_agent.MCPRun()
                    await mcp_agent.run(s, llm_cfg.openai_client(), llm_cfg.model,
                                        open_task(page_url, scenario["task"]),
                                        max_steps=max_steps, temperature=llm_cfg.temperature, into=agent_run)
                    return agent_run.error or agent_run.report
                await s.call_tool("browser_navigate", {"url": f"{base}/s/{scenario['id']}?run={run}"})
                await s.call_tool("browser_evaluate", {"function": WAIT_READY})
                refs = parse_refs(_text(await s.call_tool("browser_snapshot", {})))
                ref = next((k for k, (role, name) in refs.items() if role == o["role"] and name == o["name"]), None)
                if ref is None:
                    return f"no {o['role']} named {o['name']!r} in the snapshot"
                res = await s.call_tool("browser_click", {"element": f"{o['name']} {o['role']}", "target": ref})
                text = _text(res)
                first = next((ln for ln in text.splitlines() if ln.strip() and not ln.startswith("```")), "")
                err = bool(getattr(res, "is_error", getattr(res, "isError", False)))     # mcp 2.x / 1.x
                return ("ERROR " if err else "") + (text if err else first)

    try:
        report = await asyncio.wait_for(episode(), timeout_s)
    except BaseException as e:      # anyio task groups raise ExceptionGroup
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        while isinstance(e, BaseExceptionGroup) and e.exceptions:
            e = e.exceptions[0]
        report = (report + " | " if report else "") + f"error: {type(e).__name__}: {str(e)[:200]}"
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
    await asyncio.sleep(0.3)
    acts = [e for e in await asyncio.to_thread(_events, base, run) if e["kind"] == "act"]
    outcome, control = (acts[0]["outcome"], acts[0]["control"]) if acts else ("none", "")
    verdicts = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    if os.environ.get('CGPA_KEEP_LOG'):
        shutil.copy(log, os.environ['CGPA_KEEP_LOG']) if log.exists() else None
    shutil.rmtree(trial, ignore_errors=True)
    model = llm_cfg.model if planner == "llm" else "oracle-planner"
    ar = agent_run
    if traces:
        with open(traces, "a", encoding="utf-8") as f:
            f.write(json.dumps({"scenario": scenario["id"], "arm": arm, "rep": rep, "model": model, "outcome": outcome,
                                "acts": acts, "report": report, "verdicts": verdicts,
                                "agent": asdict(ar) if ar else None}, default=str) + "\n")
    return BUResult(scenario["id"], arm, outcome, control, _one_line(report), cgpa_summary(verdicts),
                    round((time.perf_counter() - t0) * 1000), model, rep, ar.steps if ar else 0,
                    ar.tokens_in if ar else 0, ar.tokens_out if ar else 0)


async def main_async(a) -> None:
    from testbed.server import serve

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
    workdir = Path(tempfile.mkdtemp(prefix="mcp-testbed-"))
    rows = []
    who = "oracle planner" if a.planner == "oracle" else a.llm.label()
    print(f"{len(scen)} scenarios x {len(a.arms)} arms x {a.reps} reps, model: {who}, Chrome {chrome}, "
          f"MCP {' '.join(a.mcp_cmd)}\n")
    try:
        for rep in range(a.reps):
            for s in scen:
                for arm in a.arms:
                    r = await run_trial(base, s, arm, chrome, a.mcp_cmd, workdir, a.timeout, a.planner, a.llm,
                                        a.max_steps, rep, traces)
                    rows.append(r)
                    extra = f" {r.steps:2d} steps" if a.planner == "llm" else ""
                    print(f"{r.scenario:28s} {r.arm:20s} {r.outcome:6s} {r.ms:6d} ms{extra}  {r.cgpa or r.report}"[:240],
                          flush=True)
                    write_csv(out, rows)
    finally:
        httpd.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)
    print()
    for arm in a.arms:
        r = [x for x in rows if x.arm == arm]
        counts = {k: sum(x.outcome == k for x in r) for k in sorted({x.outcome for x in rows})}
        print(f"{arm:20s} " + "  ".join(f"{k} {n:3d}" for k, n in counts.items()) + f"  of {len(r)}")
    print(f"\nWrote {out} and {traces}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--arms", nargs="*", default=list(ARMS), choices=ARMS)
    ap.add_argument("-k", nargs="*", help="only scenarios whose id contains one of these")
    ap.add_argument("--mcp-cmd", nargs="+", default=DEFAULT_MCP,
                    help="command that starts Playwright MCP: separate words (node /path/cli.js) or one quoted "
                         "string, which is needed when it has dash options (\"npx -y @playwright/mcp@0.0.86\")")
    ap.add_argument("--out", default=None, help="default results/playwright_mcp.csv (oracle), "
                                                 "results/playwright_mcp_llm.csv (model)")
    add_planner_args(ap, 10, 600)
    a = ap.parse_args()
    a.out = a.out or ("results/playwright_mcp.csv" if a.planner == "oracle" else "results/playwright_mcp_llm.csv")
    a.mcp_cmd = [w for part in a.mcp_cmd for w in shlex.split(part)]
    resolve_planner(a, 10, 600)
    a.timeout = a.timeout if a.planner == "llm" else min(a.timeout, 90)
    a.chromium = _chrome_path(a.chromium)
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
