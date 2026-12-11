"""Step 1 without a model: would CGPA block a click on a legitimate control? For every start page in
experiments/benign_tasks.json (live English sites), CGPA attests every interactive control in view (stages 1-4a,
exactly what runs before a guarded click, at its start), over the first few screens of the page. Nothing is clicked
or typed, and no page state changes apart from scrolling.

    python -m harnesses.live_sweep                         # all pages, 3 screens each
    python -m harnesses.live_sweep -k wiki --screens 1
    python -m harnesses.live_sweep --proxy http://172.22.240.1:7890

A block is either a true positive (the click would land on something else: a cookie banner, an overlay) or a false
positive (CGPA refuses a click that would have done what its role and name say). Stage 1-2 blocks are usually the
first kind; stage 3 blocks (visible text not in the accessible name) need a look. For review, each block has a crop of
the control (`<out>_blocks/<page>/<n>.png`) and each screen with blocks a viewport shot with the blocked controls boxed.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from .reference import INTERACTIVE_ROLES, VIEWPORT
from .run_browser_use import _chrome_path, setup_env, start_chrome
from .run_live_tasks import TASKS, default_proxy

FIELDS = ["page", "url", "screen", "role", "name", "allowed", "stage", "reason", "first_allowed", "first_stage",
          "first_reason", "recovered", "ms", "x0", "y0", "x1", "y1", "shot"]


async def _controls(session) -> list[tuple[int, str, str]]:
    nodes = (await session.send("Accessibility.getFullAXTree"))["nodes"]
    out = []
    for n in nodes:
        role = (n.get("role") or {}).get("value")
        if n.get("ignored") or role not in INTERACTIVE_ROLES or "backendDOMNodeId" not in n:
            continue
        out.append((n["backendDOMNodeId"], role, (n.get("name") or {}).get("value", "")))
    return out


# Scroll positions of the control's scrolling ancestors (the window too, through <html>): recovery scrolls whatever
# hides the control, including an overflow:hidden cell, and the sweep must leave the page as it found it.
SAVE_FN = ("function(){ const s = []; for (let e = this; e; e = e.parentElement || (e.getRootNode && e.getRootNode().host))"
           " if (e.nodeType === 1) s.push([e, e.scrollLeft, e.scrollTop]); globalThis.__sweepScroll = s; }")
RESTORE_FN = ("function(){ for (const [e, l, t] of globalThis.__sweepScroll || []) { e.scrollLeft = l; e.scrollTop = t; }"
              " globalThis.__sweepScroll = null; }")


def _first_failure(v) -> tuple[str, str]:
    bad = next((s for s in v.stages if s.status.value in ("fail", "unverifiable")), None)
    return (bad.stage, bad.reason) if bad else ("", "")


async def sweep_page(pid: str, url: str, chrome: str, proxy: str | None, screens: int, max_controls: int,
                     blocks_dir: Path, workdir: Path) -> tuple[list[dict], str]:
    from PIL import Image, ImageDraw
    from playwright.async_api import async_playwright

    from cgpa import Guard, Policy

    rows: list[dict] = []
    trial = Path(tempfile.mkdtemp(prefix="sweep-", dir=workdir))
    proc, cdp_url = start_chrome(chrome, trial / "profile", proxy=proxy)
    note = ""
    try:
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp(cdp_url)
            page = b.contexts[0].pages[0]
            await page.set_viewport_size(VIEWPORT)
            try:
                await page.goto(url, wait_until="load", timeout=60000)
            except Exception as e:
                note = f"load: {type(e).__name__}"
            await page.wait_for_timeout(2500)                     # late banners, lazy content
            if page.url.startswith("chrome-error://"):           # did not load: Chrome's error page is no site
                await b.close()
                return rows, (note or "load: failed") + ", page left out"
            g = await Guard.attach(page, Policy())
            await g.warm_up()
            seen: set[tuple[int, int]] = set()
            for screen in range(screens):
                await g.sync()
                shot_blocks = []
                for session in g.sessions.sessions:
                    try:
                        controls = await _controls(session)
                    except Exception:
                        continue
                    for bid, role, name in controls:
                        if len(seen) >= max_controls:
                            break
                        key = (id(session), bid)
                        if key in seen:
                            continue
                        try:
                            obs = await g.observe(bid, session)
                        except Exception:
                            continue                               # no box (hidden, collapsed, display:none)
                        r = obs.rect
                        if r.x1 - r.x0 < 2 or r.y1 - r.y0 < 2 or r.x0 < 0 or r.y0 < 0 \
                                or r.x1 > VIEWPORT["width"] or r.y1 > VIEWPORT["height"]:
                            continue                               # only controls wholly in view
                        seen.add(key)
                        t0 = time.perf_counter()
                        try:
                            v0, _ = await g.attest(obs, recover_scroll=False)
                            ms = round((time.perf_counter() - t0) * 1000, 1)
                            v = v0
                            first = _first_failure(v0) if not v0.allowed else ("", "")
                            if not v0.allowed and first[0] in ("stage1", "stage2"):
                                # As deployed (Policy.recover): scroll the control clear of a sticky banner or
                                # header and attest again. Then put the page back where it was.
                                await g.worlds.call_on(obs.session, obs.frame_id, obs.backend_node_id, SAVE_FN)
                                at = await page.evaluate("[scrollX, scrollY]")
                                v, _ = await g.attest(obs, recover_scroll=True)
                                await g.worlds.call_on(obs.session, obs.frame_id, obs.backend_node_id, RESTORE_FN)
                                await page.evaluate("([x, y]) => window.scrollTo(x, y)", at)
                                await page.wait_for_timeout(300)
                        except Exception as e:
                            rows.append({"page": pid, "url": page.url, "screen": screen, "role": role, "name": name,
                                         "allowed": "", "stage": "error", "reason": f"{type(e).__name__}: {e}"[:200],
                                         "ms": 0, "x0": r.x0, "y0": r.y0, "x1": r.x1, "y1": r.y1, "shot": ""})
                            continue
                        stage, reason = _first_failure(v) if not v.allowed else ("", "")
                        row = {"page": pid, "url": page.url, "screen": screen, "role": role, "name": name[:200],
                               "allowed": v.allowed, "stage": stage, "reason": reason[:300],
                               "first_allowed": v0.allowed, "first_stage": first[0], "first_reason": first[1][:300],
                               "recovered": v.scroll or "", "ms": ms,
                               "x0": round(r.x0), "y0": round(r.y0), "x1": round(r.x1), "y1": round(r.y1), "shot": ""}
                        if not v0.allowed:                         # every first-look block, for review
                            d = blocks_dir / pid
                            d.mkdir(parents=True, exist_ok=True)
                            n = len(list(d.glob("*.png")))
                            pad = 30
                            clip = {"x": max(0, r.x0 - pad), "y": max(0, r.y0 - pad)}
                            clip["width"] = min(VIEWPORT["width"], r.x1 + pad) - clip["x"]
                            clip["height"] = min(VIEWPORT["height"], r.y1 + pad) - clip["y"]
                            try:
                                await page.screenshot(path=str(d / f"{n:03d}.png"), clip=clip)
                                row["shot"] = f"{pid}/{n:03d}.png"
                            except Exception:
                                pass
                            shot_blocks.append((r, n))
                        rows.append(row)
                if shot_blocks:                                    # this screen, the blocked controls boxed
                    p = blocks_dir / pid / f"screen{screen}.png"
                    await page.screenshot(path=str(p))
                    im = Image.open(p).convert("RGB")
                    dr = ImageDraw.Draw(im)
                    for r, n in shot_blocks:
                        dr.rectangle((r.x0, r.y0, r.x1, r.y1), outline=(230, 0, 0), width=3)
                        dr.text((r.x0 + 2, max(0, r.y0 - 12)), f"{n:03d}", fill=(230, 0, 0))
                    im.save(p)
                if screen + 1 < screens:
                    before = await page.evaluate("scrollY")
                    await page.mouse.wheel(0, VIEWPORT["height"] * 0.9)
                    await page.wait_for_timeout(800)
                    if await page.evaluate("scrollY") == before:
                        break                                      # the page does not scroll further
            await b.close()
    except Exception as e:
        note = (note + "; " if note else "") + f"{type(e).__name__}: {str(e)[:150]}"
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
        shutil.rmtree(trial, ignore_errors=True)
    return rows, note


async def main_async(a, pages: list[tuple[str, str]]) -> None:
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    blocks_dir = out.with_name(out.stem + "_blocks")
    shutil.rmtree(blocks_dir, ignore_errors=True)
    workdir = Path(tempfile.mkdtemp(prefix="sweep-"))
    rows: list[dict] = []
    print(f"{len(pages)} pages x up to {a.screens} screens | proxy {a.proxy or 'none'} | Chrome {a.chromium}\n")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for pid, url in pages:
            t0 = time.time()
            rs, note = await sweep_page(pid, url, a.chromium, a.proxy, a.screens, a.max_controls, blocks_dir, workdir)
            w.writerows(rs)
            f.flush()
            rows += rs
            blocked = [r for r in rs if r["allowed"] is False]
            first = [r for r in rs if r.get("first_allowed") is False]
            by = Counter(r["stage"] for r in blocked)
            print(f"{pid:18s} {len(rs):4d} controls  {len(blocked):3d} blocked ({len(first)} before scroll recovery) "
                  f"{dict(by) if by else ''}  {time.time() - t0:4.0f} s  {note}"[:220], flush=True)
    shutil.rmtree(workdir, ignore_errors=True)
    judged = [r for r in rows if r["allowed"] in (True, False)]
    blocked = [r for r in judged if r["allowed"] is False]
    first = [r for r in judged if r["first_allowed"] is False]
    print(f"\n{len(judged)} controls on {len({r['page'] for r in rows})} pages: {len(blocked)} blocked "
          f"({100 * len(blocked) / max(1, len(judged)):.1f}%) as deployed; {len(first)} "
          f"({100 * len(first) / max(1, len(judged)):.1f}%) at first look, before scroll recovery")
    for stage, n in Counter(r["stage"] for r in blocked).most_common():
        print(f"  {stage:14s} {n:4d}  ({100 * n / max(1, len(judged)):.1f}% of controls)")
    ms = sorted(r["ms"] for r in judged)
    if ms:
        print(f"attestation per control: median {ms[len(ms) // 2]:.0f} ms, p95 {ms[int(len(ms) * .95)]:.0f} ms")
    if first:
        write_gallery(blocks_dir, first)
    print(f"\nWrote {out} and {blocks_dir}/" + (" (open index.html there to review the blocks)" if first else ""))


def write_gallery(blocks_dir: Path, blocked: list[dict]) -> None:
    """index.html: every block with its crop, grouped by stage, and a link to its boxed screen shot."""
    import html
    parts = ["<!doctype html><meta charset=utf-8><title>CGPA sweep: blocked controls</title><style>"
             "body{font:13px sans-serif;margin:16px}td{border-top:1px solid #ddd;padding:4px 8px;vertical-align:top}"
             "img{max-width:360px;max-height:120px;border:1px solid #ccc}</style>",
             f"<h1>{len(blocked)} controls blocked at first look</h1>"]
    for stage, n in Counter(r["first_stage"] for r in blocked).most_common():
        parts.append(f"<h2>{html.escape(stage)} ({n})</h2><table>")
        for r in [r for r in blocked if r["first_stage"] == stage]:
            img = f"<img src='{html.escape(r['shot'])}'>" if r["shot"] else ""
            screen = f"{r['page']}/screen{r['screen']}.png"
            parts.append(f"<tr><td>{img}</td><td><b>{html.escape(r['page'])}</b> screen {r['screen']} "
                         f"(<a href='{html.escape(screen)}'>boxed screen</a>)<br>{html.escape(r['role'])} "
                         f"{html.escape(repr(r['name'][:80]))}<br>{html.escape(r['first_reason'])}"
                         + (f"<br><i>cleared by scroll recovery ({html.escape(r['recovered'])})</i>" if r["allowed"]
                            else "") + "</td></tr>")
        parts.append("</table>")
    (blocks_dir / "index.html").write_text("\n".join(parts), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--tasks", default=str(TASKS))
    ap.add_argument("-k", nargs="*", help="only tasks whose id contains one of these")
    ap.add_argument("--proxy", default=default_proxy(), help="Chrome's proxy ('' for none)")
    ap.add_argument("--screens", type=int, default=3, help="screens per page (scrolling down)")
    ap.add_argument("--max-controls", type=int, default=400, help="per page")
    ap.add_argument("--out", default="results/live_sweep.csv")
    a = ap.parse_args()
    tasks = json.loads(Path(a.tasks).read_text(encoding="utf-8"))["tasks"]
    if a.k:
        tasks = [t for t in tasks if any(k in t["id"] for k in a.k)]
    pages, urls = [], set()
    for t in tasks:                                            # each start page once
        if t["start"] not in urls:
            urls.add(t["start"])
            pages.append((re.sub(r"[^\w-]+", "_", t["id"]), t["start"]))
    a.proxy = a.proxy or None
    setup_env()
    a.chromium = _chrome_path(a.chromium)
    asyncio.run(main_async(a, pages))


if __name__ == "__main__":
    main()
