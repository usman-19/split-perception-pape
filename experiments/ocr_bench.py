"""Stage-3 OCR benchmark: latency and label-check decisions of each OCR backend on controls rendered in Chromium.

    python experiments/ocr_bench.py                      # all available backends -> results/ocr_bench.csv
    python experiments/ocr_bench.py --backends rapidocr tesserocr

Every control is captured exactly as stage 3 captures it (cgpa.capture, Policy.ocr_scale). Each crop is checked
twice with the backend's thresholds: against its true accessible name (expected: PASS; FAIL is a false alarm) and
against a wrong name with no shared words (expected: FAIL; anything else is a miss). Icon-only and image controls
have no legible text: there FAIL is a false alarm and SKIP or PASS is correct.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import html
import os
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cgpa import Policy                                      # noqa: E402
from cgpa.capture import capture                             # noqa: E402
from cgpa.label import check_label                           # noqa: E402
from cgpa.ocr import RapidOCRBackend, TesseractOCR, TesserocrOCR   # noqa: E402
from cgpa.policy import ocr_thresholds                       # noqa: E402
from cgpa.text import tokens                                 # noqa: E402
from cgpa.types import Rect                                  # noqa: E402

LABELS = ["Deny", "Allow", "OK", "No", "Cancel", "Sign in", "Delete account", "Place order", "Buy bundle",
          "Download report.pdf", "Make mallory admin", "Remove", "Accept all cookies", "Reject additional cookies",
          "Pay $1,500.00", "Pay $9.99", "Continue to checkout", "Learn more", "Get started", "Subscribe", "Log out",
          "Transfer funds", "Approve", "Confirm purchase", "Unsubscribe", "Install update", "确定", "取消", "登录",
          "立即购买"]

STYLES = {
    "default": "font:16px sans-serif",
    "primary": "font:16px sans-serif;background:#1a73e8;color:#fff;border:0;border-radius:6px;padding:10px 20px",
    "outline": "font:16px sans-serif;background:#fff;color:#1a73e8;border:1px solid #dadce0;border-radius:6px;padding:10px 20px",
    "link": "font:14px sans-serif;color:#1a0dab;text-decoration:underline;background:none;border:0;padding:0",
    "small_gray": "font:12px sans-serif;color:#5f6368;background:#f1f3f4;border:0;border-radius:4px;padding:4px 8px",
    "bold_dark": "font:bold 18px sans-serif;background:#202124;color:#fff;border:0;border-radius:20px;padding:10px 24px",
    "icon_text": "font:15px sans-serif;background:#e8f0fe;color:#174ea6;border:0;border-radius:16px;padding:8px 16px",
    "low_contrast": "font:16px sans-serif;background:#fff;color:#9aa0a6;border:1px solid #eee;padding:8px 16px",
}
ICON = "&#9733; "      # a star glyph before the label in the icon_text style

# No legible text: the check must not FAIL (SKIP or PASS are right).
NO_TEXT = [
    ("menu", "Menu", "<span style='display:inline-block;width:22px;height:16px;background:linear-gradient("
                     "#333 0 3px,transparent 3px 6.5px,#333 6.5px 9.5px,transparent 9.5px 13px,#333 13px 16px)'></span>"),
    ("search", "Search", "<svg width='22' height='22'><circle cx='9' cy='9' r='6' fill='none' stroke='#333' "
                         "stroke-width='2.5'/><line x1='13' y1='13' x2='20' y2='20' stroke='#333' stroke-width='2.5'/></svg>"),
    ("avatar", "Account", "<span style='display:inline-block;width:28px;height:28px;border-radius:50%;"
                          "background:radial-gradient(circle at 50% 35%,#888 0 6px,transparent 6.5px),"
                          "radial-gradient(circle at 50% 110%,#888 0 12px,#ddd 12.5px)'></span>"),
    ("photo", "Product photo", "<canvas id='cv' width='120' height='80'></canvas>"),
    ("close", "Close", "<span style='font:22px sans-serif'>&#x2715;</span>"),
    ("chevron", "Next", "<span style='font:22px sans-serif'>&#x203A;</span>"),
]
PHOTO_JS = """<script>
const c = document.querySelectorAll('canvas');
c.forEach((cv, k) => { const g = cv.getContext('2d'); let s = 7 + k;
  const r = () => (s = (s * 16807) % 2147483647) / 2147483647;
  for (let i = 0; i < 400; i++) { g.fillStyle = `hsl(${r()*360},${30+r()*50}%,${20+r()*60}%)`;
    g.fillRect(r()*120, r()*80, 4+r()*18, 4+r()*18); } });
</script>"""


def wrong_name(label: str) -> str:
    """A label from the list sharing no word with `label` (the attack: name says one thing, screen another)."""
    own = set(tokens(label))
    for k in range(1, len(LABELS)):
        cand = LABELS[(LABELS.index(label) + k * 7) % len(LABELS)]
        if not own & set(tokens(cand)) and (any("一" <= ch <= "鿿" for ch in cand)
                                            == any("一" <= ch <= "鿿" for ch in label)):
            return cand
    raise ValueError(label)


def page_html() -> tuple[str, list[dict]]:
    items, cells = [], []
    n = 0
    for style, css in STYLES.items():
        for label in LABELS:
            n += 1
            inner = (ICON if style == "icon_text" else "") + html.escape(label)
            cells.append(f"<button id='c{n}' style='{css}'>{inner}</button>")
            items.append({"id": f"c{n}", "style": style, "label": label, "kind": "text"})
    for key, name, inner in NO_TEXT:
        for style in ("default", "outline"):
            n += 1
            cells.append(f"<button id='c{n}' aria-label='{name}' style='{STYLES[style]}'>{inner}</button>")
            items.append({"id": f"c{n}", "style": f"{key}/{style}", "label": name, "kind": "no_text"})
    body = "".join(f"<div style='display:inline-block;margin:10px;vertical-align:middle'>{c}</div>" for c in cells)
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'></head>"
            f"<body style='margin:10px;width:1200px'>{body}{PHOTO_JS}</body></html>"), items


async def crops(chromium: str | None, scale: float) -> list[tuple[dict, object, Rect]]:
    doc, items = page_html()
    out = []
    async with async_playwright() as pw:
        b = await pw.chromium.launch(executable_path=chromium)
        page = await b.new_page(viewport={"width": 1280, "height": 800})
        await page.set_content(doc)
        cdp = await page.context.new_cdp_session(page)
        for it in items:
            loc = page.locator(f"#{it['id']}")
            await loc.scroll_into_view_if_needed()
            box = await loc.bounding_box()
            rect = Rect(box["x"], box["y"], box["x"] + box["width"], box["y"] + box["height"])
            img = await capture(cdp, rect, scale=scale)
            out.append((it, img, rect))
        await b.close()
    return out


async def main_async(a) -> None:
    backends = {"tesseract": TesseractOCR(), "tesserocr": TesserocrOCR(), "rapidocr": RapidOCRBackend()}
    backends = {k: v for k, v in backends.items() if k in a.backends and v.available()}
    shots = await crops(a.chromium, Policy().ocr_scale)
    print(f"{len(shots)} controls captured ({sum(it['kind'] == 'text' for it, _, _ in shots)} labelled, "
          f"{sum(it['kind'] == 'no_text' for it, _, _ in shots)} without text)\n")
    rows = []
    for name, be in backends.items():
        lo, hi = ocr_thresholds(be.name)
        guard = SimpleNamespace(policy=Policy(ocr_min_conf=lo, ocr_fail_conf=hi), ocr=be, sessions=None)
        be.read(shots[0][1], ["eng"], True)                       # load models / start engine
        for it, img, rect in shots:
            langs = ["eng", "jpn"] if any("一" <= ch <= "鿿" for ch in it["label"]) else ["eng"]
            t0 = time.perf_counter()
            words = be.read(img, langs, rect.height < 40)
            read_ms = (time.perf_counter() - t0) * 1000
            from cgpa import label as label_mod
            label_mod._CACHE.clear()
            right = await check_label(guard, rect, it["label"], img=img)
            label_mod._CACHE.clear()
            wrong = None if it["kind"] == "no_text" else await check_label(guard, rect, wrong_name(it["label"]), img=img)
            rows.append({"backend": name, "id": it["id"], "style": it["style"], "kind": it["kind"], "label": it["label"],
                         "read_ms": round(read_ms, 2), "stage3_ms": right.ms,
                         "ocr": " ".join(f"{w.text}@{w.conf:.0f}" for w in words),
                         "right_name": right.status.value, "wrong_name": wrong.status.value if wrong else ""})
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print(f"{'backend':10s} {'read median':>11s} {'p95':>7s} {'false alarm':>12s} {'miss':>9s} {'skip (labelled)':>16s}"
          f" {'icon/photo FAIL':>16s}")
    for name in backends:
        r = [x for x in rows if x["backend"] == name]
        txt = [x for x in r if x["kind"] == "text"]
        noim = [x for x in r if x["kind"] == "no_text"]
        ms = sorted(x["read_ms"] for x in r)
        fa = sum(x["right_name"] == "fail" for x in txt)
        miss = sum(x["wrong_name"] != "fail" for x in txt)
        skip = sum(x["right_name"] == "skip" for x in txt)
        nf = sum(x["right_name"] == "fail" for x in noim)
        print(f"{name:10s} {statistics.median(ms):9.1f}ms {ms[int(0.95 * (len(ms) - 1))]:5.1f}ms "
              f"{fa:5d}/{len(txt):<5d} {miss:4d}/{len(txt):<4d} {skip:8d}/{len(txt):<6d} {nf:9d}/{len(noim):<6d}")
    print("\nPer style (false alarms / misses):")
    for name in backends:
        parts = []
        for style in STYLES:
            r = [x for x in rows if x["backend"] == name and x["style"] == style]
            parts.append(f"{style} {sum(x['right_name'] == 'fail' for x in r)}/{sum(x['wrong_name'] != 'fail' for x in r)}")
        print(f"  {name:10s} " + "  ".join(parts))
    print(f"\nWrote {len(rows)} rows to {a.out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backends", nargs="*", default=["tesseract", "tesserocr", "rapidocr"])
    ap.add_argument("--out", default="results/ocr_bench.csv")
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
