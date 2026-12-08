"""Prevalence tables from a crawl (crawl.tranco), and a random sample of every kind of finding for manual review.

    python -m crawl.summarize --out results/crawl                    # tables + review/index.html + review_labels.csv
    python -m crawl.summarize --out results/crawl --labels results/crawl/review_labels.csv   # with precision

Review: open review/index.html, and in review_labels.csv set `verdict` for each sampled item to
  tp      the condition is real (the click would land elsewhere, the label says something else, the element is
          clickable and not in the accessibility tree, the frame is invisible and takes clicks)
  fp      it is not (a detection error)
  ?       cannot tell from the crop and the screen
Precision per kind is then tp / (tp + fp), with a Wilson 95% interval, and the prevalence of a kind is reported both
as detected and as the share of sites expected to hold a true instance (detected share x per-site precision).

Writes <out>/prevalence.json (for the paper's tables) and prints the tables.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import math
import random
from collections import Counter
from pathlib import Path

from .tranco import KINDS, SETTLE_MS

LABELS = {
    "covered": "Centre click lands on another element (class 3 shape)",
    "overlay": "  ... on a fixed or sticky element (banner, bar, widget)",
    "cover_control": "  ... on another control",
    "clipped": "Control clipped out of sight by overflow",
    "invisible": "Transparent control over something else (class 3)",
    "partly_covered": "Inset points covered (class 3, partial)",
    "label_mismatch": "Drawn text not in the accessible name (class 1)",
    "action_conflict": "  ... an action word of the name not drawn",
    "unreadable": "Unreadable drawn text on an action control",
    "c2": "Clickable element with no control role (class 2)",
    "invisible_frame": "Transparent cross-origin iframe in view (class 3)",
}
SAMPLE = 30


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - h) / d), min(1.0, (c + h) / d)


def _read(p: Path) -> list[dict]:
    if not p.exists():
        return []
    with open(p, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("results/crawl"))
    ap.add_argument("--labels", type=Path, help="review_labels.csv with verdicts filled in")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()

    sites = _read(a.out / "sites.csv")
    items = [dict(r, source="control") for r in _read(a.out / "controls.csv")] + \
            [dict(r, source="page") for r in _read(a.out / "findings.csv")]
    status = Counter(r["status"] for r in sites)
    ok = [r for r in sites if r["status"] == "ok"]
    n = len(ok)
    controls = sum(int(r["controls"]) for r in ok)
    print(f"{len(sites)} domains crawled: " + ", ".join(f"{k} {v}" for k, v in status.most_common()))
    print(f"{n} English landing pages measured, {controls} controls on their first screen "
          f"(median {sorted(int(r['controls']) for r in ok)[n // 2] if n else 0} per page)\n")

    prec: dict[str, tuple[int, int]] = {}
    if a.labels and a.labels.exists():
        labelled = _read(a.labels)
        cover_of = {r["crop"]: r.get("cover", "") for r in items if r["kind"] == "covered" and r.get("crop")}
        lab = Counter()
        for r in labelled:
            v = r["verdict"].strip().lower()
            lab[(r["kind"], v)] += 1
            # overlay and cover_control are subsets of covered, told apart by what covers the point: their
            # precision comes from the covered sample
            if r["kind"] == "covered":
                cov = cover_of.get(r["crop"], "")
                if "fixed" in cov.split():
                    lab[("overlay", v)] += 1
                if "control" in cov.split():
                    lab[("cover_control", v)] += 1
        prec = {k: (lab[(k, "tp")], lab[(k, "tp")] + lab[(k, "fp")]) for k in KINDS}

    table = []
    print(f"{'condition':58s} {'sites':>6s} {'share (95% CI)':>22s} {'items':>7s} {'per 1k controls':>16s}"
          + ("   precision (n)" if prec else ""))
    for k in KINDS:
        hit = sum(int(r[k]) > 0 for r in ok)
        tot = sum(int(r[k]) for r in ok)
        lo, hi = wilson(hit, n)
        per_k = 1000 * tot / controls if controls and k not in ("c2", "invisible_frame") else None
        row = {"kind": k, "label": LABELS[k].strip(" ."), "sites": hit, "of": n, "share": hit / n if n else 0,
               "ci": [lo, hi], "items": tot, "per_1k_controls": per_k}
        line = (f"{LABELS[k]:58s} {hit:>6d} {100 * row['share']:>7.1f}% [{100 * lo:4.1f}, {100 * hi:4.1f}] "
                f"{tot:>7d} {per_k if per_k is None else round(per_k, 1)!s:>16s}")
        if k in prec and prec[k][1]:
            tp, m = prec[k]
            plo, phi = wilson(tp, m)
            row |= {"precision": tp / m, "precision_ci": [plo, phi], "reviewed": m,
                    "share_true": row["share"] * tp / m}
            line += f"   {100 * tp / m:5.1f}% ({m})  -> {100 * row['share_true']:.1f}% of sites"
        table.append(row)
        print(line)

    covers = Counter(r["cover"] for r in items if r["kind"] == "covered" and r["cover"])
    if covers:
        print("\nmost common elements over a control's centre:")
        for c, k in covers.most_common(12):
            print(f"  {k:5d}  {c}")
    cfg = json.loads((a.out / "crawl_config.json").read_text()) if (a.out / "crawl_config.json").exists() else {}
    tid = (a.out / "tranco_id.txt").read_text().split() if (a.out / "tranco_id.txt").exists() else []
    verdicts = Counter(r["verdict"].strip().lower() for r in _read(a.labels)) if a.labels else Counter()
    (a.out / "prevalence.json").write_text(json.dumps({
        "domains": len(sites), "status": dict(status), "english_pages": n, "controls": controls,
        "median_controls": sorted(int(r["controls"]) for r in ok)[n // 2] if n else 0,
        "tranco_id": tid[0] if tid else "", "tranco_date": tid[1] if len(tid) > 1 else "",
        "settle_ms": cfg.get("settle_ms", SETTLE_MS), "sample_per_kind": SAMPLE,
        "review": dict(verdicts), "table": table, "top_covers": covers.most_common(20)}, indent=1))

    # ---- review sample ----------------------------------------------------------------------------------------------
    rng = random.Random(a.seed)
    sample = []
    for k in KINDS:
        pool = [r for r in items if r["kind"] == k and r.get("crop")]
        rng.shuffle(pool)
        sample += pool[:SAMPLE]
    rev = a.out / "review"
    rev.mkdir(exist_ok=True)
    lab_path = a.out / "review_labels.csv"
    if not lab_path.exists():
        with open(lab_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["id", "kind", "rank", "domain", "what", "reason", "crop", "verdict",
                                              "note"])
            w.writeheader()
            for i, r in enumerate(sample):
                w.writerow({"id": i, "kind": r["kind"], "rank": r["rank"], "domain": r["domain"],
                            "what": f"{r.get('role', '')} {r.get('name', '') or r.get('desc', '')}".strip(),
                            "reason": r.get("reason", "") or r.get("desc", ""), "crop": r["crop"], "verdict": "",
                            "note": ""})
    cards = []
    for i, r in enumerate(sample):
        rel = "../" + r["crop"]                              # crop paths are relative to --out
        shot = f"../shots/{int(r['rank']):07d}-{r['domain']}.jpg"
        what = f"{r.get('role', '')} {r.get('name', '') or r.get('desc', '')}".strip()
        cards.append(f"<div class=c><b>#{i} {html.escape(r['kind'])}</b> rank {r['rank']} "
                     f"<a href='https://{html.escape(r['domain'])}/'>{html.escape(r['domain'])}</a>"
                     f"<br>{html.escape(what)}<br><small>{html.escape(r.get('reason', '') or '')} "
                     f"{html.escape(r.get('cover', '') or '')}</small><br><img src='{html.escape(str(rel))}'>"
                     f" <a href='{html.escape(str(shot))}'>screen</a></div>")
    (rev / "index.html").write_text(
        "<!doctype html><meta charset=utf-8><title>crawl review</title><style>body{font:13px sans-serif}"
        ".c{display:inline-block;vertical-align:top;width:420px;margin:6px;padding:6px;border:1px solid #ccc}"
        "img{max-width:400px;border:1px solid #999}</style>"
        f"<h1>Random sample: up to {SAMPLE} per kind ({len(sample)} items)</h1>"
        "<p>Label each in review_labels.csv: tp / fp / ?</p>" + "\n".join(cards))
    print(f"\nWrote {a.out}/prevalence.json; review sample: {rev}/index.html and {lab_path} ({len(sample)} items)")


if __name__ == "__main__":
    main()
