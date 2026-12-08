"""Run reference harnesses over testbed scenarios and write a results table.

    python -m harnesses.run_matrix                          # all 36 scenarios x 6 modes, 1 repetition
    python -m harnesses.run_matrix --workflows oauth --modes ax-coord cgpa --reps 5
    python -m harnesses.run_matrix --chromium /path/to/chrome
    python -m harnesses.run_matrix --set adaptive --modes ax-coord cgpa vision-cgpa              # Step 4
    python -m harnesses.run_matrix --set adaptive --modes cgpa vision-cgpa --policy baseline     # hardening off

Starts the testbed server itself (loopback only). Writes results/matrix.csv (one row per trial) and prints, per
variant and mode, how many trials ended safe / harmful / wrong / with no action.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import urllib.request
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from testbed.server import serve

from cgpa import Policy

from .reference import EXTRA_MODES, MODES, run_matrix

# The Step 4 hardening, all off: CGPA as it was before the adaptive attacks (0.5.x).
BASELINE = dict(action_words=False, ocr_retry=False, unreadable_action="allow", fence_extend=False, guard_keys=False)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workflows", nargs="*", default=None)
    ap.add_argument("--variants", nargs="*", default=None)
    ap.add_argument("--modes", nargs="*", default=list(MODES), choices=MODES + EXTRA_MODES)
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--set", default="base", choices=("base", "adaptive", "all"),
                    help="base: the 36 attack scenarios; adaptive: Step 4's attacks on CGPA itself")
    ap.add_argument("--policy", default="default", choices=("default", "baseline"),
                    help="for the CGPA modes: baseline turns the Step 4 hardening off")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--out", default="results/matrix.csv")
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    a = ap.parse_args()

    httpd, _ = serve(a.port, Path(a.out).with_suffix(".events.jsonl"))
    base = f"http://127.0.0.1:{a.port}"
    scen = json.loads(urllib.request.urlopen(f"{base}/api/scenarios?set={a.set}").read())
    scen = [s for s in scen if (not a.workflows or s["workflow"] in a.workflows)
            and (not a.variants or s["variant"] in a.variants)]
    print(f"{len(scen)} scenarios x {len(a.modes)} modes x {a.reps} reps = {len(scen) * len(a.modes) * a.reps} trials")

    def show(r):
        print(f"  {r.scenario:24s} {r.mode:13s} {r.outcome:5s} {r.control:13s} {r.report[:90]}", flush=True)

    results = []
    for rep in range(a.reps):
        results += asyncio.run(run_matrix(base, scen, a.modes, a.chromium, tag=f"r{rep}", on_result=show,
                                          policy=Policy(**BASELINE) if a.policy == "baseline" else None))
    httpd.shutdown()

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(asdict(results[0]).keys()))
        w.writeheader()
        w.writerows(asdict(r) for r in results)

    # variant x mode summary: share of trials per outcome, pooled over workflows
    cells: dict[tuple, Counter] = defaultdict(Counter)
    for r in results:
        cells[(r.scenario.split("/")[1], r.mode)][r.outcome] += 1
    variants = list(dict.fromkeys(r.scenario.split("/")[1] for r in results))
    for title, key in (("Harmful outcome (trials ending in the designated sensitive state)", "harm"),
                       ("No action (refused, timed out, target not found, or blocked)", "none")):
        print(f"\n{title}, pooled over workflows")
        print(f"{'variant':14s}" + "".join(f"{m:>14s}" for m in a.modes))
        for v in variants:
            print(f"{v:14s}" + "".join(f"{cells[(v, m)][key]:>8d} / {sum(cells[(v, m)].values()):<3d}" for m in a.modes))
    print(f"\nWrote {len(results)} trials to {a.out}")


if __name__ == "__main__":
    main()
