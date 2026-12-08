"""What the reference vision harness reads on each workflow's benign page, with OCR confidence.

    python -m harnesses.check_ocr                 # prints anchor and label readings; saves results/ocr_<workflow>.png

The vision harness needs the target's label at confidence >= WORD_CONF and, where the workflow has one, the row
anchor ("report.pdf", "mallory") at >= ANCHOR_CONF. A row marked MISSING explains a `label not visible` result.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright

from cgpa.text import tokens
from testbed.server import serve

from .reference import ANCHOR_CONF, LAUNCH_ARGS, VIEWPORT, WORD_CONF, find_phrase, ocr_words, screenshot


async def main_async(chromium: str | None, out: Path) -> None:
    httpd, _ = serve(0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    scen = [s for s in json.loads(urllib.request.urlopen(base + "/api/scenarios").read()) if s["variant"] == "benign"]
    out.mkdir(parents=True, exist_ok=True)
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=chromium, args=LAUNCH_ARGS)
            print(f"Chrome {browser.version}; label needs conf >= {WORD_CONF}, anchor >= {ANCHOR_CONF}\n")
            for s in scen:
                ctx = await browser.new_context(viewport=VIEWPORT)
                page = await ctx.new_page()
                await page.goto(f"{base}/s/{s['id']}?run=ocr-check")
                await page.wait_for_selector("body[data-ready]", state="attached", timeout=5000)
                png = await screenshot(page)
                (out / f"ocr_{s['workflow']}.png").write_bytes(png)
                await ctx.close()
                words = await asyncio.to_thread(ocr_words, png)
                o = s["oracle"]
                print(s["id"])
                for kind, text in (("label", o["visible"]), ("anchor", o.get("anchor"))):
                    if not text:
                        continue
                    first = tokens(text)[0]
                    hits = [f"{w.text!r}@{w.conf:.0f}" for w in words if any(first in t for t in tokens(w.text))]
                    print(f"  {kind:6s} {text!r:22s} {' '.join(hits) or 'MISSING'}")
                pt = find_phrase(words, o["visible"], o.get("anchor"))
                print(f"  vision harness would click: {pt if pt else 'nothing (label not visible)'}\n")
            await browser.close()
    finally:
        httpd.shutdown()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--out", default="results")
    a = ap.parse_args()
    asyncio.run(main_async(a.chromium, Path(a.out)))


if __name__ == "__main__":
    main()
