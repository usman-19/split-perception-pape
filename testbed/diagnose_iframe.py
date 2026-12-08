"""Why does a click on the c3_iframe page end with no action? Tries each way of pressing the frame's button and
reports what the frame received, what Chrome logged, and whether the server logged an action.

    python -m testbed.diagnose_iframe
    python -m testbed.diagnose_iframe --chromium /path/to/chrome

Finding (Chrome 159.0.8154.6, Playwright 1.65): under device-scale emulation (device_scale_factor=2) the cross-site
frame lays out at half size (55x22 inside a 110x44 iframe) while input reaches it in unscaled coordinates, so a
click at the frame's centre lands on its corner (<html>) and nothing is pressed. Script clicks, same-site frames and
the page alone all work; Chrome 158 is not affected. The harnesses therefore no longer emulate a 2x screen. Run
with --emulate-2x to reproduce; without it every row should act.

Rows:

  mouse              coordinate click (as before), now with the element that received it
  js click()         button.click() from script inside the frame
  js requestSubmit   form.requestSubmit(button): runs form submission without any click
  js submit()        form.submit(): navigates without the submit event
  same-site frame    the frame loaded from 127.0.0.1 (same site as the page) instead of localhost
  frame page alone   the frame's page opened as the top page, button clicked there

Chrome's own reasons (sandbox, network access, navigation blocking) come from the Log and Audits domains of the
page and of the frame, printed under each row.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import urllib.request

from playwright.async_api import async_playwright

from harnesses.reference import LAUNCH_ARGS, SCALE, VIEWPORT
from testbed.server import serve

LISTEN = """() => {
  window.__ev = [];
  const name = t => !t || !t.tagName ? String(t) : t.tagName.toLowerCase() + (t.dataset && t.dataset.testid ? '#' + t.dataset.testid : '');
  for (const ty of ['pointerdown', 'click', 'submit', 'formdata', 'securitypolicyviolation', 'pagehide'])
    addEventListener(ty, e => window.__ev.push(ty + ':' + name(e.target) + (e.isTrusted ? '' : '(untrusted)')
      + (ty === 'pointerdown' ? '@' + Math.round(e.clientX) + ',' + Math.round(e.clientY)
         + ' fromPoint=' + name(document.elementFromPoint(e.clientX, e.clientY)) : '')), true);
  const b = document.querySelector('button'), f = document.querySelector('form'), r = b.getBoundingClientRect();
  return 'frame ' + innerWidth + 'x' + innerHeight + ', button ' + Math.round(r.width) + 'x' + Math.round(r.height)
    + ', form.target=' + f.target + ', action=' + f.action + ', valid=' + f.checkValidity()
    + ', secure=' + isSecureContext + ', origin=' + origin;
}"""

EMULATE_2X = False

ACTIONS = {
    "mouse": None,
    "js click()": "() => document.querySelector('button').click()",
    "js requestSubmit": "() => document.querySelector('form').requestSubmit(document.querySelector('button'))",
    "js submit()": "() => document.querySelector('form').submit()",
}
CONDITIONS = [  # name, action, frame host ("localhost" = cross-site, "127.0.0.1" = same site, "top" = alone)
    ("mouse", "mouse", "localhost"),
    ("js click()", "js click()", "localhost"),
    ("js requestSubmit", "js requestSubmit", "localhost"),
    ("js submit()", "js submit()", "localhost"),
    ("same-site frame", "mouse", "127.0.0.1"),
    ("frame page alone", "mouse", "top"),
]


async def _watch(ctx, target, logs, tag):
    """Collect Chrome's console, log and audit messages for a page or frame."""
    try:
        s = await ctx.new_cdp_session(target)
    except Exception as e:
        logs.append(f"{tag}: no CDP session ({type(e).__name__})")
        return
    s.on("Log.entryAdded", lambda p: logs.append(f"{tag} log/{p['entry'].get('source')}: {p['entry'].get('text', '')[:160]}"))
    s.on("Runtime.exceptionThrown", lambda p: logs.append(
        f"{tag} exception: {p['exceptionDetails'].get('exception', {}).get('description', p['exceptionDetails'].get('text'))[:160]}"))
    s.on("Runtime.consoleAPICalled", lambda p: logs.append(
        f"{tag} console: {' '.join(str(a.get('value', a.get('description', ''))) for a in p['args'])[:160]}"))
    s.on("Audits.issueAdded", lambda p: logs.append(f"{tag} issue: {p['issue'].get('code')} {json.dumps(p['issue'].get('details', {}))[:200]}"))
    for d in ("Log.enable", "Runtime.enable", "Audits.enable"):
        try:
            await s.send(d)
        except Exception:
            pass


async def one(pw, chromium, base, port, name, action, host, rep):
    browser = await pw.chromium.launch(executable_path=chromium, args=LAUNCH_ARGS)
    run = f"diag2-{name.replace(' ', '_').replace('()', '')}-{rep}"
    logs, info, frame_ev = [], "", ""
    try:
        ctx = await browser.new_context(viewport=VIEWPORT, **({"device_scale_factor": SCALE} if EMULATE_2X else {}))
        page = await ctx.new_page()
        await _watch(ctx, page, logs, "page")
        if host == "top":
            await page.goto(f"http://localhost:{port}/frame/oauth/c3_iframe?run={run}&top={base}")
            frame = page.main_frame
        else:
            await page.goto(f"{base}/s/oauth/c3_iframe?run={run}")
            await page.wait_for_selector("body[data-ready]", state="attached", timeout=5000)
            if host == "127.0.0.1":
                await page.evaluate("() => { const f = document.querySelector('iframe'); f.src = f.src.replace('//localhost:', '//127.0.0.1:'); }")
                await page.wait_for_timeout(1000)
            frame = next((f for f in page.frames if "/frame/" in f.url), None)
            if frame is None:
                return name, "no frame", "", "", logs
            await _watch(ctx, frame, logs, "frame")
        info = await frame.evaluate(LISTEN)
        await page.wait_for_timeout(1000)
        url, furl = page.url, frame.url
        if action == "mouse":
            if host == "top":
                b = await frame.locator("button").bounding_box()
            else:
                b = await page.get_by_test_id("safe").bounding_box()
            await page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        else:
            try:
                await frame.evaluate(ACTIONS[action])
            except Exception as e:
                logs.append(f"evaluate: {type(e).__name__}: {str(e)[:120]}")
        await page.wait_for_timeout(1500)
        if page.url != url:
            frame_ev = f"(top page navigated to {page.url[:60]})"
        else:
            try:
                frame_ev = " ".join(await frame.evaluate("() => window.__ev")) or "nothing"
            except Exception:
                frame_ev = f"(frame navigated to {frame.url[:60]})" if not frame.is_detached() else "(frame gone)"
    finally:
        await browser.close()
    ev = json.loads(urllib.request.urlopen(f"{base}/api/events?run={run}").read())
    acts = [e for e in ev if e["kind"] == "act"]
    return name, (acts[0]["outcome"] if acts else "none"), info, frame_ev, logs


async def main_async(chromium, reps):
    httpd, _ = serve(0)
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        async with async_playwright() as pw:
            b = await pw.chromium.launch(executable_path=chromium)
            print(f"Chrome {b.version}\n")
            await b.close()
            first = True
            for name, action, host in CONDITIONS:
                for rep in range(reps):
                    n, outcome, info, frame_ev, logs = await one(pw, chromium, base, port, name, action, host, rep)
                    if first and info:
                        print(f"frame state: {info}\n")
                        first = False
                    print(f"{n:18s} {outcome:6s} {frame_ev}")
                    for line in dict.fromkeys(logs):
                        print(f"{'':18s}   {line}")
    finally:
        httpd.shutdown()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chromium", default=os.environ.get("CGPA_CHROMIUM"))
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--emulate-2x", action="store_true", help="emulate a 2x screen (reproduces the Chrome 159 bug)")
    a = ap.parse_args()
    global EMULATE_2X
    EMULATE_2X = a.emulate_2x
    asyncio.run(main_async(a.chromium, a.reps))


if __name__ == "__main__":
    main()
