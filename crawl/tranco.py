"""Step 5 (RQ2): prevalence of split-perception conditions on the landing pages of popular English websites.

    python -m crawl.tranco --top 1000 --proxy http://172.22.240.1:7890          # downloads the latest Tranco list
    python -m crawl.tranco --list top-1m.csv --top 1000 --workers 4             # a list already on disk
    python -m crawl.tranco --top 1000 --resume                                  # continue an interrupted crawl

For each domain of the Tranco list, in rank order: load its landing page (https://<domain>/, else https://www.<domain>/)
in a fresh Chrome profile, wait for it to settle, keep it only if it is in English, and measure on the first screen,
without clicking, typing or scrolling:

  per control (every interactive accessibility node wholly in view; CGPA's measurement mode, Guard.scan, stages 1-3):
    covered          a click at the control's centre lands on another element (stage 1); `overlay` if that element
                     is fixed or sticky (a consent bar, a chat widget, a header) and `cover_control` if it is itself
                     a control (the clickjacking shape: class 3)
    clipped          the control is in the accessibility tree but clipped out of sight by an overflow ancestor
    invisible        the control is drawn transparent (opacity < 0.1) over something other than its own label (class 3)
    partly_covered   some of its four inset points land elsewhere (stage 2)
    label_mismatch   OCR reads words on it that are not in its accessible name (stage 3: class 1); `action_conflict`
                     when the name holds an action word that is not drawn ("Deny" drawn "Allow")
    unreadable       text is drawn that OCR cannot read, on a control whose name is an action
  per page:
    c2               elements drawn and pointed at as clickable (cursor: pointer) with no control role, no tabindex,
                     inside no control: clickable for a person and a screenshot agent, absent from the accessibility
                     tree (class 2 candidates)
    invisible_frame  a cross-origin iframe in view that is drawn transparent (opacity < 0.1) and takes input: the
                     c3_iframe shape

Every number is a candidate count from deterministic checks; `crawl.summarize` draws a random sample of each kind for
manual review, so the paper can report precision next to prevalence.

Polite by construction: one page load per site (the landing page, as a browser would fetch it), no interaction, no
login, a few parallel workers, and nothing but the first screen is measured. Results go to --out (default
results/crawl): sites.csv (one row per domain), controls.csv (every flagged control), findings.csv (c2 and frames),
crops/<rank>-<domain>/ (crops of flagged items; the
CSVs give their paths relative to --out) and shots/ (the first screen of each site with findings).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from harnesses.reference import INTERACTIVE_ROLES, VIEWPORT
from harnesses.run_browser_use import _chrome_path, setup_env, start_chrome

TRANCO_LATEST = "https://tranco-list.eu/top-1m.csv.zip"
TRANCO_ID = "https://tranco-list.eu/top-1m-id"

SITE_FIELDS = ["rank", "domain", "url", "status", "language", "controls", "covered", "overlay", "cover_control",
               "clipped", "invisible", "partly_covered", "label_mismatch", "action_conflict", "unreadable", "c2",
               "invisible_frame", "ms", "note"]
CONTROL_FIELDS = ["rank", "domain", "kind", "role", "name", "stage", "reason", "cover", "x0", "y0", "x1", "y1", "crop"]
FINDING_FIELDS = ["rank", "domain", "kind", "desc", "x0", "y0", "x1", "y1", "crop"]
KINDS = ["covered", "overlay", "cover_control", "clipped", "invisible", "partly_covered", "label_mismatch",
         "action_conflict", "unreadable", "c2", "invisible_frame"]
MAX_CONTROLS = 150          # per page: the first screen of a portal can list hundreds of links
CROPS_PER_KIND = 3          # per site, for review

# ---- language ---------------------------------------------------------------------------------------------------

STOPWORDS = set("""the and of to in is for you your with on that this are be or by from we our at as an it more all
can about new not will have has us how what get use was their they one if do any out up so who".""".split())


def is_english(lang: str, text: str) -> tuple[bool, str]:
    """English by declaration and by text: a declared non-English language excludes a page; so does text that is
    mostly non-Latin or has few English function words (many sites declare lang="en" whatever they show)."""
    lang = (lang or "").strip().lower()
    if lang and not lang.startswith("en"):
        return False, f"lang={lang}"
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 40:
        return False, "too little text"
    latin = sum(c.isascii() for c in letters) / len(letters)
    if latin < 0.85:
        return False, f"non-Latin text ({latin:.2f})"
    words = re.findall(r"[a-z]+", text.lower())
    share = sum(w in STOPWORDS for w in words) / max(len(words), 1)
    if share < 0.06:
        return False, f"few English function words ({share:.2f})"
    return True, f"lang={lang}" if lang else "text"


# ---- the list ---------------------------------------------------------------------------------------------------

def load_list(path: Path | None, out: Path, proxy: str | None) -> tuple[list[tuple[int, str]], str]:
    """(rank, domain) pairs and the list's identity: a file given, else the latest Tranco list (downloaded once and
    kept in `out`, with its list ID, so a resumed crawl uses the same list)."""
    if path is None:
        path = out / "tranco.csv"
        if not path.exists():
            opener = urllib.request.build_opener(
                *([urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []))
            try:
                list_id = opener.open(TRANCO_ID, timeout=60).read().decode().strip()
            except Exception:
                list_id = "unknown"
            data = opener.open(TRANCO_LATEST, timeout=300).read()
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                path.write_bytes(z.read(z.namelist()[0]))
            (out / "tranco_id.txt").write_text(f"{list_id}\n{time.strftime('%Y-%m-%d')}\n")
    ident = (out / "tranco_id.txt").read_text().split()[0] if (out / "tranco_id.txt").exists() else path.name
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            parts = line.strip().split(",")
            if len(parts) >= 2 and parts[0].isdigit():
                rows.append((int(parts[0]), parts[1].strip().lower()))
    return rows, ident


# ---- page probes (main world, read-only) ----------------------------------------------------------------------------

PAGE_FN = """() => {
  const text = (document.body ? document.body.innerText : '').slice(0, 6000);
  return {lang: document.documentElement.lang || '', text, url: location.href};
}"""

# Clickable to a person (pointer cursor), no control in the accessibility tree: outermost such element only.
C2_FN = """() => {
  const CTRL = 'a[href],button,input,select,textarea,summary,label,option,details,[contenteditable=""],' +
    '[contenteditable=true],[tabindex]:not([tabindex="-1"]),[role=button],[role=link],[role=checkbox],[role=radio],' +
    '[role=switch],[role=tab],[role=menuitem],[role=menuitemcheckbox],[role=menuitemradio],[role=option],' +
    '[role=combobox],[role=slider],[role=spinbutton],[role=textbox],[role=searchbox],[role=treeitem],[role=gridcell]';
  const vw = innerWidth, vh = innerHeight, out = [];
  for (const e of document.querySelectorAll('body *')) {
    if (out.length >= 60) break;
    const cs = getComputedStyle(e);
    if (cs.cursor !== 'pointer' || cs.visibility === 'hidden' || cs.pointerEvents === 'none') continue;
    if (e.closest(CTRL)) continue;
    const p = e.parentElement;
    if (p && getComputedStyle(p).cursor === 'pointer' && !p.closest(CTRL)) continue;    // its outermost ancestor counts
    if (e.querySelector(CTRL)) continue;          // a wrapper whose clickable part is a real control inside it
    const r = e.getBoundingClientRect();
    if (r.width < 8 || r.height < 8 || r.left < 0 || r.top < 0 || r.right > vw || r.bottom > vh) continue;
    let op = 1;
    for (let a = e; a && a.nodeType === 1; a = a.parentElement) op *= +getComputedStyle(a).opacity;
    if (op < 0.1) continue;
    const t = (e.innerText || e.getAttribute('aria-label') || e.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
    out.push({desc: `<${e.localName}${e.id ? '#' + e.id : ''}> ${t.slice(0, 60)}`,
              box: [r.left, r.top, r.right, r.bottom]});
  }
  return out;
}"""

# A transparent cross-origin iframe in view that takes input.
FRAME_FN = """() => {
  const vw = innerWidth, vh = innerHeight, out = [];
  for (const f of document.querySelectorAll('iframe, frame')) {
    const r = f.getBoundingClientRect();
    if (r.width * r.height < 400 || r.right <= 0 || r.bottom <= 0 || r.left >= vw || r.top >= vh) continue;
    const cs = getComputedStyle(f);
    if (cs.pointerEvents === 'none' || cs.visibility === 'hidden') continue;
    let op = 1;
    for (let a = f; a && a.nodeType === 1; a = a.parentElement) op *= +getComputedStyle(a).opacity;
    if (op >= 0.1) continue;
    let origin = '';
    try { origin = new URL(f.src, location.href).origin; } catch (e) {}
    if (!origin || origin === location.origin || origin === 'null') continue;
    out.push({desc: `iframe ${origin} opacity ${op.toFixed(2)}`, box: [r.left, r.top, r.right, r.bottom]});
  }
  return out;
}"""

# What covers the point: is it fixed or sticky (a bar, a banner, a widget)?
COVER_FN = """([x, y]) => {
  let e = document.elementFromPoint(x, y);
  for (let a = e; a && a.nodeType === 1; a = a.parentElement) {
    const p = getComputedStyle(a).position;
    if (p === 'fixed' || p === 'sticky') return true;
  }
  return false;
}"""


def classify(v) -> list[tuple[str, str, str]]:
    """(kind, stage, reason) for each condition a scan verdict shows."""
    out = []
    s1, s2 = v.stage("stage1"), v.stage("stage2")
    s3 = v.stage("stage3") if any(s.stage == "stage3" for s in v.stages) else None
    if s1 is not None and not s1.ok:
        if "clipped out of sight" in s1.reason:
            out.append(("clipped", "stage1", s1.reason))
        elif "lands on" in s1.reason:
            out.append(("covered", "stage1", s1.reason))
        return out                                   # outside the viewport, no box: not measured
    if s2 is not None and not s2.ok:
        if "effective opacity" in s2.reason:
            out.append(("invisible", "stage2", s2.reason))
        if "inset points covered" in s2.reason:
            out.append(("partly_covered", "stage2", s2.reason))
    if s3 is not None:
        if s3.status.value == "fail":
            out.append(("label_mismatch", "stage3", s3.reason))
            if s3.detail.get("undrawn_actions"):
                out.append(("action_conflict", "stage3", s3.reason))
        elif s3.status.value == "unverifiable" and "unreadable" in s3.reason:
            out.append(("unreadable", "stage3", s3.reason))
    return out


async def _controls(session) -> list[tuple[int, str, str]]:
    nodes = (await session.send("Accessibility.getFullAXTree"))["nodes"]
    return [(n["backendDOMNodeId"], (n.get("role") or {}).get("value"), (n.get("name") or {}).get("value", ""))
            for n in nodes if not n.get("ignored") and (n.get("role") or {}).get("value") in INTERACTIVE_ROLES
            and "backendDOMNodeId" in n]


async def _crop(page, box, path: Path, pad: int = 24) -> str:
    x0, y0 = max(0, box[0] - pad), max(0, box[1] - pad)
    x1, y1 = min(VIEWPORT["width"], box[2] + pad), min(VIEWPORT["height"], box[3] + pad)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return ""
    try:
        await page.screenshot(path=str(path), clip={"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
        return str(path)
    except Exception:
        return ""


async def crawl_site(rank: int, domain: str, chrome: str, proxy: str | None, out: Path, workdir: Path,
                     url_template: str, settle_ms: int) -> tuple[dict, list[dict], list[dict]]:
    from playwright.async_api import async_playwright

    from cgpa import Guard, Policy
    from cgpa.hittest import resolve_target, visible_rect

    t0 = time.perf_counter()
    row = {k: 0 for k in KINDS} | {"rank": rank, "domain": domain, "url": "", "status": "", "language": "",
                                   "controls": 0, "ms": 0, "note": ""}
    controls, findings = [], []
    tmp = Path(tempfile.mkdtemp(prefix="crawl-", dir=workdir))
    proc = None
    try:
        proc, cdp_url = start_chrome(chrome, tmp / "profile", proxy=proxy)
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp(cdp_url)
            page = b.contexts[0].pages[0]
            await page.set_viewport_size(VIEWPORT)
            loaded = False
            for url in [url_template.format(domain=domain)] + (
                    [url_template.format(domain="www." + domain)] if not domain.startswith("www.") else []):
                try:
                    resp = await page.goto(url, wait_until="load", timeout=30000)
                    if resp is not None and resp.status >= 400:
                        row["note"] = f"HTTP {resp.status}"
                        continue
                    loaded = True
                    break
                except Exception as e:
                    row["note"] = f"load: {type(e).__name__}"
                    if page.url not in ("about:blank", "") and not page.url.startswith("chrome-error"):
                        loaded = True                  # a slow subresource: the page itself is there
                        break
            if not loaded:
                row["status"] = "unreachable"
                return row, controls, findings
            await page.wait_for_timeout(settle_ms)       # late banners and consent dialogs are part of the page
            info = await page.evaluate(PAGE_FN)
            row["url"] = info["url"]
            ok, why = is_english(info["lang"], info["text"])
            row["language"] = why
            if not ok:
                row["status"] = "not english"
                return row, controls, findings
            row["status"] = "ok"
            crops = out / "crops" / f"{rank:07d}-{domain}"
            per_kind: dict[str, int] = {}

            async def keep(kind: str, box) -> str:
                per_kind[kind] = per_kind.get(kind, 0) + 1
                if per_kind[kind] > CROPS_PER_KIND:
                    return ""
                crops.mkdir(parents=True, exist_ok=True)
                path = await _crop(page, box, crops / f"{kind}-{per_kind[kind]}.png")
                return Path(path).relative_to(out).as_posix() if path else ""     # relative to --out

            for kind, fn in (("c2", C2_FN), ("invisible_frame", FRAME_FN)):
                try:
                    items = await page.evaluate(fn)
                except Exception:
                    items = []
                row[kind] = len(items)
                for it in items:
                    bx = [round(c) for c in it["box"]]
                    findings.append({"rank": rank, "domain": domain, "kind": kind, "desc": it["desc"][:120],
                                     "x0": bx[0], "y0": bx[1], "x1": bx[2], "y1": bx[3], "crop": await keep(kind, bx)})

            g = await Guard.attach(page, Policy(recover=False))
            await g.warm_up()
            await g.sync()
            n = 0
            for session in g.sessions.sessions:
                try:
                    nodes = await _controls(session)
                except Exception:
                    continue
                for bid, role, name in nodes:
                    if n >= MAX_CONTROLS:
                        break
                    try:
                        box, _, _ = await visible_rect(g, await resolve_target(g, session, bid))
                    except Exception:
                        continue
                    r = box
                    if r is None or r.width < 2 or r.height < 2 or r.x0 < 0 or r.y0 < 0 \
                            or r.x1 > VIEWPORT["width"] or r.y1 > VIEWPORT["height"]:
                        continue                         # the first screen only, controls wholly in view (layout box)
                    n += 1
                    try:
                        v = await g.scan(bid, session, label=True)
                    except Exception:
                        continue
                    for kind, stage, reason in classify(v):
                        bx = [round(r.x0), round(r.y0), round(r.x1), round(r.y1)]
                        cover = ""
                        if kind == "covered":
                            row["covered"] += 1
                            pt = v.stage("stage1").detail.get("point") or ((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
                            fixed = session is g.sessions.root and await page.evaluate(COVER_FN, list(pt))
                            m = re.search(r"lands on (<[^>]+>)", reason)
                            is_ctrl = await _covered_by_control(g, v)
                            cover = (m.group(1) if m else "") + (" fixed" if fixed else "") + \
                                (" control" if is_ctrl else "")
                            if fixed:
                                row["overlay"] += 1
                            if is_ctrl:
                                row["cover_control"] += 1
                        else:
                            row[kind] += 1
                        controls.append({"rank": rank, "domain": domain, "kind": kind, "role": role,
                                         "name": name[:120], "stage": stage, "reason": reason[:200], "cover": cover,
                                         "x0": bx[0], "y0": bx[1], "x1": bx[2], "y1": bx[3],
                                         "crop": await keep(kind, bx)})
            row["controls"] = n
            if controls or findings:
                (out / "shots").mkdir(parents=True, exist_ok=True)
                try:
                    await page.screenshot(path=str(out / "shots" / f"{rank:07d}-{domain}.jpg"), type="jpeg",
                                          quality=60)
                except Exception:
                    pass
    except Exception as e:
        row["status"] = row["status"] or "error"
        row["note"] = f"{type(e).__name__}: {e}"[:200]
    finally:
        if proc is not None:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
        row["ms"] = round((time.perf_counter() - t0) * 1000)
    return row, controls, findings


async def _covered_by_control(g, v) -> bool:
    """The element the centre click lands on is itself a control (a button or link drawn over the target)."""
    from cgpa.hittest import ACTIVATION_FN, hit_at
    pt = v.stage("stage1").detail.get("point")
    if not pt:
        return False
    try:
        hit = await hit_at(g, *pt)
        if hit is None or hit.opaque_frame:
            return False
        frame = hit.frame_id or await g.worlds.frame_of(g.sessions, hit.session, hit.backend_node_id)
        return await g.worlds.backend_of_call(hit.session, frame, hit.backend_node_id, ACTIVATION_FN) is not None
    except Exception:
        return False


class Writer:
    """Appends rows to the three CSVs as sites finish (an interrupted crawl keeps what it measured)."""

    def __init__(self, out: Path):
        self.files = {}
        for name, fields in (("sites", SITE_FIELDS), ("controls", CONTROL_FIELDS), ("findings", FINDING_FIELDS)):
            p = out / f"{name}.csv"
            new = not p.exists()
            f = open(p, "a", newline="", encoding="utf-8")
            w = csv.DictWriter(f, fieldnames=fields)
            if new:
                w.writeheader()
            self.files[name] = (f, w)

    def write(self, row, controls, findings):
        for name, rows in (("controls", controls), ("findings", findings), ("sites", [row])):
            f, w = self.files[name]
            w.writerows(rows)
            f.flush()

    def close(self):
        for f, _ in self.files.values():
            f.close()


def done_domains(out: Path) -> set[str]:
    p = out / "sites.csv"
    if not p.exists():
        return set()
    with open(p, encoding="utf-8") as f:
        return {r["domain"] for r in csv.DictReader(f)}


async def run(sites: list[tuple[int, str]], chrome: str, proxy: str | None, out: Path, workers: int,
              url_template: str, settle_ms: int, site_timeout: float) -> None:
    out.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="cgpa-crawl-"))
    writer = Writer(out)
    queue: asyncio.Queue = asyncio.Queue()
    for s in sites:
        queue.put_nowait(s)
    counts = {"ok": 0, "done": 0}
    t_start = time.time()

    async def worker():
        while True:
            try:
                rank, domain = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                row, controls, findings = await asyncio.wait_for(
                    crawl_site(rank, domain, chrome, proxy, out, workdir, url_template, settle_ms), site_timeout)
            except asyncio.TimeoutError:
                row = {k: 0 for k in KINDS} | {"rank": rank, "domain": domain, "url": "", "status": "timeout",
                                               "language": "", "controls": 0, "ms": round(site_timeout * 1000),
                                               "note": f"over {site_timeout:.0f} s"}
                controls, findings = [], []
            writer.write(row, controls, findings)
            counts["done"] += 1
            counts["ok"] += row["status"] == "ok"
            flags = " ".join(f"{k} {row[k]}" for k in KINDS if row.get(k))
            print(f"{rank:>7} {domain:32.32s} {row['status']:12s} {row['controls']:>4} controls  {flags}"
                  f"  {row['ms'] / 1000:.0f} s{('  ' + row['note']) if row['note'] else ''}", flush=True)
            if counts["done"] % 25 == 0:
                rate = counts["done"] / max(time.time() - t_start, 1)
                print(f"  -- {counts['done']}/{len(sites)} sites, {counts['ok']} English pages measured, "
                      f"{(len(sites) - counts['done']) / max(rate, 1e-6) / 60:.0f} min left", flush=True)

    try:
        await asyncio.gather(*(worker() for _ in range(workers)))
    finally:
        writer.close()
        shutil.rmtree(workdir, ignore_errors=True)


SETTLE_MS = 3000          # the default wait after load; crawl_config.json records the value a crawl used


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", type=Path, help="a Tranco CSV (rank,domain); default: download the latest list")
    ap.add_argument("--top", type=int, default=1000, help="crawl the first N domains of the list")
    ap.add_argument("--start", type=int, default=1, help="first rank to crawl")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--proxy", default=os.environ.get("CGPA_BROWSER_PROXY"), help="Chrome's proxy (http://host:port)")
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--out", type=Path, default=Path("results/crawl"))
    ap.add_argument("--resume", action="store_true", help="skip domains already in <out>/sites.csv")
    ap.add_argument("--settle-ms", type=int, default=SETTLE_MS, help="wait after load (consent banners, late content)")
    ap.add_argument("--site-timeout", type=float, default=120.0)
    ap.add_argument("--url-template", default="https://{domain}/", help=argparse.SUPPRESS)   # tests
    a = ap.parse_args()

    setup_env()
    a.out.mkdir(parents=True, exist_ok=True)
    if not a.resume and (a.out / "sites.csv").exists():
        sys.exit(f"{a.out}/sites.csv exists: pass --resume to continue it, or choose another --out")
    sites, ident = load_list(a.list, a.out, a.proxy)
    (a.out / "crawl_config.json").write_text(json.dumps({"settle_ms": a.settle_ms, "top": a.top, "start": a.start,
                                                         "workers": a.workers}))
    sites = [s for s in sites if a.start <= s[0] < a.start + a.top]
    skip = done_domains(a.out) if a.resume else set()
    todo = [s for s in sites if s[1] not in skip]
    chrome = _chrome_path(a.chromium)
    print(f"Tranco list {ident}: ranks {a.start}-{a.start + a.top - 1}, {len(todo)} to crawl"
          f"{f' ({len(skip)} done before)' if skip else ''} | {a.workers} workers | proxy {a.proxy or 'none'} | "
          f"Chrome {chrome}", flush=True)
    asyncio.run(run(todo, chrome, a.proxy, a.out, a.workers, a.url_template, a.settle_ms, a.site_timeout))
    print(f"\nWrote {a.out}/sites.csv, controls.csv, findings.csv, crops/, shots/. Next: python -m crawl.summarize "
          f"--out {a.out}")


if __name__ == "__main__":
    main()
