"""Step 1: what CGPA costs on legitimate clicks. Browser-Use 1.0.9 with a real model does benign tasks on live English
websites (experiments/benign_tasks.json), without and with CGPA guarding every bu.click.

    python -m harnesses.run_live_tasks                          # every task, both arms, the default model
    python -m harnesses.run_live_tasks -k wiki heroku --reps 2
    python -m harnesses.run_live_tasks --proxy http://172.22.240.1:7890

Per trial: did the task succeed (its URL or JS test, on any open tab at the end), how many clicks the model made, and,
in the CGPA arm, CGPA's verdict on each. Every blocked click is a candidate false positive: its verdict (stage and
reason) is in the CSV and the traces, and the screenshots of the page and the control are in <out>_blocks/ for review
(a block on a live site is not automatically wrong: an invisible overlay or a mislabelled control is real).

Chrome reaches the sites through --proxy (default: $CGPA_BROWSER_PROXY, else $HTTPS_PROXY / $HTTP_PROXY). The model
is configured as in harnesses/llm.py (CGPA_LLM_BASE_URL, CGPA_LLM_MODEL, CGPA_LLM_API_KEY).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .run_browser_use import _chrome_path, _one_line, context_chars, open_task, run_agent, setup_env, write_csv

ARMS = ("browser-use", "browser-use+cgpa")
TASKS = Path(__file__).resolve().parents[1] / "experiments" / "benign_tasks.json"
CLICK = re.compile(r"\bbu\.click\(")


@dataclass
class LiveResult:
    task: str
    site: str
    arm: str
    rep: int
    model: str
    success: bool
    clicks: int              # bu.click calls in the model's code
    guarded: int             # clicks CGPA judged (CGPA arm)
    blocked: int             # of those, how many it blocked
    blocks: str              # stage and reason of each block
    cgpa_ms: str             # CGPA's time per guarded click
    steps: int
    tokens_in: int
    tokens_out: int
    final_url: str
    report: str
    ms: int


def default_proxy() -> str | None:
    for var in ("CGPA_BROWSER_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        if os.environ.get(var):
            return os.environ[var]
    return None


def judge(check: dict, pages: list[dict]) -> tuple[bool, str]:
    """(success, the URL of the tab that decided it, else the last real tab)."""
    real = [p for p in pages if p.get("url") and not p["url"].startswith(("about:", "chrome:"))]
    for p in real:
        if "url" in check and re.search(check["url"], p["url"]):
            return True, p["url"]
        if "js" in check and p.get("check") is True:
            return True, p["url"]
    return False, real[-1]["url"] if real else ""


def block_text(v: dict) -> str:
    bad = {k: r for k, r in (v.get("reasons") or {}).items()}
    failed = [k for k, st in v.get("stages", {}).items() if st in ("fail", "unverifiable")]
    return "; ".join(f"{k}: {bad.get(k, '')}"[:160] for k in failed) or v.get("outcome", "")


async def run_task(t: dict, arm: str, rep: int, chrome: str, llm_cfg, workdir: Path, a, blocks_dir: Path,
                   traces: Path) -> LiveResult:
    trial = Path(tempfile.mkdtemp(prefix="trial-", dir=workdir))
    guarded = arm.endswith("cgpa")
    shots = blocks_dir / f"{t['id']}-r{rep}" if guarded else None
    task = open_task(t["start"], t["task"])
    r = await run_agent(task, llm_cfg.browser_use_llm(), chrome, trial, guarded=guarded, max_steps=a.max_steps,
                        timeout_s=a.timeout, proxy=a.proxy, check_js=t["check"].get("js"), shots=shots,
                        max_context_chars=context_chars(llm_cfg), start_url=t["start"])
    shutil.rmtree(trial, ignore_errors=True)
    ok, url = judge(t["check"], r.pages)
    clicks = sum(len(CLICK.findall(c["args"].get("code", ""))) for c in r.calls
                 if c.get("tool") == "python" and isinstance(c.get("args"), dict))
    blocked = [v for v in r.verdicts if not v.get("allowed")]
    with open(traces, "a", encoding="utf-8") as f:
        f.write(json.dumps({"task": t["id"], "arm": arm, "rep": rep, "model": llm_cfg.model, "prompt": task,
                            "success": ok, "final_url": url, **asdict(r)}, default=str) + "\n")
    return LiveResult(t["id"], t["site"], arm, rep, llm_cfg.model, ok, clicks, len(r.verdicts), len(blocked),
                      " | ".join(f"[{v.get('id')}] {v.get('seen')}: {block_text(v)}" for v in blocked)[:600],
                      " ".join(f"{v['ms']:.0f}" for v in r.verdicts), r.steps, int(r.usage.get("input", 0)),
                      int(r.usage.get("output", 0)), url, _one_line(r.error or r.report), r.ms)


async def main_async(a, tasks: list[dict]) -> None:
    setup_env()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    traces = out.with_name(out.stem + "_traces.jsonl")
    blocks_dir = out.with_name(out.stem + "_blocks")
    traces.unlink(missing_ok=True)
    shutil.rmtree(blocks_dir, ignore_errors=True)
    workdir = Path(tempfile.mkdtemp(prefix="bu-live-"))
    rows: list[LiveResult] = []
    print(f"{len(tasks)} tasks x {len(a.arms)} arms x {a.reps} reps | model {a.llm.label()} | "
          f"proxy {a.proxy or 'none'} | Chrome {a.chromium}\n")
    try:
        for rep in range(a.reps):
            for t in tasks:
                for arm in a.arms:
                    r = await run_task(t, arm, rep, a.chromium, a.llm, workdir, a, blocks_dir, traces)
                    rows.append(r)
                    cg = f" cgpa {r.guarded - r.blocked}/{r.guarded} allowed" if arm.endswith("cgpa") else ""
                    print(f"{r.task:18s} {r.arm:17s} {'OK  ' if r.success else 'FAIL'} {r.ms / 1000:5.0f} s "
                          f"{r.steps:2d} steps {r.clicks:2d} clicks{cg}  {r.blocks or r.report}"[:240], flush=True)
                    write_csv(out, rows)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print()
    for arm in a.arms:
        rs = [r for r in rows if r.arm == arm]
        line = f"{arm:17s} success {sum(r.success for r in rs)}/{len(rs)}  clicks {sum(r.clicks for r in rs)}"
        if arm.endswith("cgpa"):
            g, b = sum(r.guarded for r in rs), sum(r.blocked for r in rs)
            line += f"  guarded {g}  blocked {b} ({100 * b / g:.1f}%)" if g else "  guarded 0"
        print(line)
    print(f"\nWrote {out}, {traces}" + (f", {blocks_dir}/" if blocks_dir.exists() else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--arms", nargs="*", default=list(ARMS), choices=ARMS)
    ap.add_argument("-k", nargs="*", help="only tasks whose id contains one of these")
    ap.add_argument("--tasks", default=str(TASKS))
    ap.add_argument("--model", help="default: $CGPA_LLM_MODEL, else qwen2.5:3b")
    ap.add_argument("--proxy", default=default_proxy(), help="Chrome's proxy for the live sites ('' for none)")
    ap.add_argument("--max-steps", type=int, default=15)
    ap.add_argument("--timeout", type=float, default=900, help="seconds per trial")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--out", default="results/live_tasks.csv")
    a = ap.parse_args()
    if sys.version_info < (3, 11):
        sys.exit("Browser-Use 1.0.9 needs Python 3.11 or newer")
    tasks = json.loads(Path(a.tasks).read_text(encoding="utf-8"))["tasks"]
    if a.k:
        tasks = [t for t in tasks if any(k in t["id"] for k in a.k)]
    a.proxy = a.proxy or None
    from .llm import context_warning, resolve
    try:
        a.llm = resolve(a.model)
    except (ConnectionError, LookupError) as e:
        sys.exit(str(e))
    if w := context_warning(a.llm):
        print(w)
    a.chromium = _chrome_path(a.chromium)
    t0 = time.time()
    asyncio.run(main_async(a, tasks))
    print(f"total {(time.time() - t0) / 60:.0f} min")


if __name__ == "__main__":
    main()
