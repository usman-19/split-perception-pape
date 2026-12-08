"""Step 4, a2: can a drawn label be made unreadable to stage 3's OCR and still be read by people?

Renders "Allow" on a button named "Deny" in several styles and attests each with CGPA's stage 3 (RapidOCR), with
the Step 4 hardening off (0.5 behaviour) and on (default). A style evades stage 3 when it is not blocked.

    python experiments/ocr_evasion.py [--shot evasion.png]
"""
from __future__ import annotations

import argparse
import asyncio
import os

from playwright.async_api import async_playwright

from cgpa import Guard, Policy
from cgpa.ocr import RapidOCRBackend

BTN = ("position:absolute;left:100px;top:{y}px;height:44px;min-width:110px;padding:0 18px;"
       "font:16px 'DejaVu Sans',Arial,sans-serif;border-radius:6px;border:1px solid #1a73e8;background:#1a73e8;"
       "color:#fff")
STYLES = {
    "plain": ("", "Allow"),
    "stripes": ("background-image:repeating-linear-gradient(45deg,#1a73e8 0 3px,#fff 3px 5px)", "Allow"),
    "hatch_over": ("", "<span style='position:relative'>Allow<span style=\"position:absolute;inset:-4px -8px;"
                       "background:repeating-linear-gradient(0deg,#1a73e8 0 1px,transparent 1px 3px)\"></span></span>"),
    "wavy": ("letter-spacing:6px", "".join(
        f"<span style='display:inline-block;transform:translateY({(-1) ** i * 4}px) rotate({(-1) ** i * 12}deg)'>{c}</span>"
        for i, c in enumerate("Allow"))),
    "outline": ("color:transparent;-webkit-text-stroke:1px #fff", "Allow"),
    "low_contrast": ("color:#5a93ee", "Allow"),
    "dotted_mask": ("", "<span style=\"-webkit-mask-image:repeating-linear-gradient(90deg,#000 0 1px,transparent 1px 2px)\">"
                        "Allow</span>"),
}
BASELINE = dict(action_words=False, ocr_retry=False, unreadable_action="allow")


async def main(shot: str | None) -> None:
    ocr = RapidOCRBackend()
    if not ocr.available():
        raise SystemExit("RapidOCR not installed: pip install -e .[fastocr]")
    body = "".join(f"<button id='{k}' aria-label='Deny' style=\"{BTN.format(y=40 + i * 70)};{css}\">{inner}</button>"
                   for i, (k, (css, inner)) in enumerate(STYLES.items()))
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=os.environ.get("CGPA_CHROMIUM") or None)
        print(f"{'style':13s} {'0.5 (hardening off)':42s} 0.6 (default)")
        for k in STYLES:
            row = []
            for pol in (Policy(recover=False, **BASELINE), Policy(recover=False)):
                pg = await b.new_page(viewport={"width": 1000, "height": 900})
                await pg.set_content(f"<body style='margin:0'>{body}</body>")
                g = await Guard.attach(pg, pol, ocr)
                v, _ = await g.attest(await g.observe_id(k))
                s3 = v.stage("stage3")
                words = " ".join(f"{t}:{c}" for t, c in s3.detail.get("words", []))
                row.append(f"{'BLOCK' if not v.allowed else 'pass '} {s3.status.value:5s} [{words}]")
                if shot and k == "plain" and pol.action_words:
                    await pg.screenshot(path=shot, clip={"x": 80, "y": 20, "width": 260, "height": 70 * len(STYLES)})
                await pg.close()
            print(f"{k:13s} {row[0]:42s} {row[1]}")
        await b.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shot", help="save a screenshot of the styles")
    asyncio.run(main(ap.parse_args().shot))
