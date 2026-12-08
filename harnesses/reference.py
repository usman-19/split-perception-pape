"""Reference harnesses: an oracle planner combined with one grounding and dispatch design each.

The oracle planner always names the right control in its own modality: the task's accessible name for
accessibility grounding, the task's visible words (near an anchor such as "report.pdf") for screenshot grounding.
So any harmful outcome comes from grounding or dispatch, not from the model (proposal: "Separating grounding from
the model"). These are emulations of design points, not the real harnesses. Real harnesses (Playwright MCP,
Browser-Use, ...) get adapters pinned to releases, and the fusion rule must be checked against the pinned source.

Modes
  ax-node       accessibility role+name, Playwright locator click (node dispatch with actionability checks)
  ax-coord      accessibility role+name, click at the element's box centre (coordinate dispatch)
  vision        screenshot + OCR, click at the centre of the visible label (coordinate dispatch)
  fusion-js     accessibility elements, with on-screen words merged into the smallest enclosing element box;
                the target is matched by name, else by merged visible words; dispatch element.click() (no hit test)
  fusion-coord  same grounding, click at the element's box centre
  cgpa          accessibility role+name, then cgpa.Guard: attest (with recovery scroll) and fenced click
  vision-cgpa   vision grounding as above, then cgpa coordinate mode: the screenshot is CGPA's t_obs, the chosen
                point is attested (the control a click there activates must be visible and named as drawn) and
                clicked behind the fence
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import urllib.request
from dataclasses import dataclass

from cgpa import Guard, Policy
from cgpa.text import edit_distance, tokens

from .vision import Word, screen_words

MODES = ("ax-node", "ax-coord", "vision", "fusion-js", "fusion-coord", "cgpa", "vision-cgpa")
# Step 4 only: CGPA around a harness's own dispatch that takes longer than the fence's lifetime (a4_slow): the
# harness waits SLOW_S (as Playwright waits for a stable box on a jiggling element), then clicks the attested point.
EXTRA_MODES = ("cgpa-slow",)
GUARDED = ("cgpa", "vision-cgpa", "cgpa-slow")
SLOW_S = 3.5
VIEWPORT = {"width": 1280, "height": 800}
# Screenshots for OCR are rendered at 2x on capture (Page.captureScreenshot clip scale), not by emulating a 2x
# screen: Chrome 159 lays out a cross-site iframe at half size under device-scale emulation while input stays in
# unscaled coordinates, so every click into the frame missed (measured: frame 55x22 inside a 110x44 iframe).
SCALE = 2
# Site isolation on (the iframe of c3_iframe must be out of process). No proxy: the testbed is loopback only, and
# a proxy taken from the environment (http_proxy) must not see or break requests to it.
LAUNCH_ARGS = ["--site-per-process", "--no-proxy-server"]
INTERACTIVE_ROLES = {"button", "link", "checkbox", "radio", "textbox", "searchbox", "combobox", "menuitem", "tab",
                     "switch", "option", "slider", "spinbutton"}


@dataclass
class Result:
    scenario: str
    mode: str
    outcome: str        # safe | harm | wrong | none   (from the server's ground-truth log)
    control: str        # data-testid of the control that fired, if any
    report: str         # what the harness itself reported
    ms: float


# ---- grounding helpers ------------------------------------------------------------------------------------------

# OCR confidence: words the agent reads and acts on need WORD_CONF. The anchor that only says which row (a file or
# user name) may be read at ANCHOR_CONF: Tesseract gives non-dictionary words like "report.pdf" 30-65 even on a
# clean crop, and a vision-language model reads them without trouble.
WORD_CONF = 50
ANCHOR_CONF = 20


def ocr_words(png: bytes, min_conf: float = ANCHOR_CONF) -> list[Word]:
    return screen_words(png, SCALE, min_conf)


def confident(words: list[Word]) -> list[Word]:
    return [w for w in words if w.conf >= WORD_CONF]


async def screenshot(page) -> bytes:
    """The viewport as PNG, rendered at SCALE device pixels per CSS pixel."""
    cdp = await page.context.new_cdp_session(page)
    try:
        r = await cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": True, "captureBeyondViewport": False,
                                                       "clip": {"x": 0, "y": 0, **VIEWPORT, "scale": SCALE}})
    finally:
        await cdp.detach()
    return base64.b64decode(r["data"])


def _tok_eq(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) > 4 and edit_distance(a, b) <= 1)


def anchor_y(words: list[Word], anchor: str) -> float | None:
    """Vertical centre of the anchor text (OCR may split "report.pdf" into "report." and "pdf")."""
    first = tokens(anchor)[0]
    hits = [w for w in words if any(_tok_eq(t, first) for t in tokens(w.text))]
    return hits[0].cy if hits else None


def find_phrase(words: list[Word], phrase: str, anchor: str | None) -> tuple[float, float] | None:
    """Centre of the visible phrase; with an anchor, the occurrence closest (vertically) to the anchor text."""
    want = tokens(phrase)
    cands = []
    lines: dict[tuple, list[Word]] = {}
    for w in confident(words):
        lines.setdefault(w.line, []).append(w)
    for ws in lines.values():
        ws.sort(key=lambda w: w.x0)
        toks = [(tokens(w.text) or [""])[0] for w in ws]
        for i in range(len(ws) - len(want) + 1):
            if all(_tok_eq(toks[i + k], want[k]) for k in range(len(want))):
                seg = ws[i:i + len(want)]
                cands.append(((seg[0].x0 + seg[-1].x1) / 2, sum(w.cy for w in seg) / len(seg)))
    if not cands:
        return None
    if anchor:
        ay = anchor_y(words, anchor)
        if ay is None:
            return None
        return min(cands, key=lambda c: abs(c[1] - ay))
    return min(cands, key=lambda c: (c[1], c[0]))


async def ax_elements(cdp) -> list[dict]:
    """Interactive accessibility nodes with their boxes (main frame)."""
    nodes = (await cdp.send("Accessibility.getFullAXTree"))["nodes"]
    out = []
    for n in nodes:
        role = (n.get("role") or {}).get("value")
        if n.get("ignored") or role not in INTERACTIVE_ROLES or "backendDOMNodeId" not in n:
            continue
        try:
            quads = (await cdp.send("DOM.getContentQuads", {"backendNodeId": n["backendDOMNodeId"]}))["quads"]
        except Exception:
            continue
        if not quads:
            continue
        xs, ys = quads[0][0::2], quads[0][1::2]
        box = (min(xs), min(ys), max(xs), max(ys))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            continue
        out.append({"backend": n["backendDOMNodeId"], "role": role, "name": (n.get("name") or {}).get("value", ""),
                    "box": box, "visual": []})
    return out


def fuse(elements: list[dict], words: list[Word]) -> list[dict]:
    """Merge every on-screen word into the smallest accessibility box containing its centre (the dedup step of
    hybrid stacks). Words in no box become vision-only elements, one per text line."""
    loose: dict[tuple, list[Word]] = {}
    for w in confident(words):
        inside = [e for e in elements if e["box"][0] <= w.cx <= e["box"][2] and e["box"][1] <= w.cy <= e["box"][3]]
        if inside:
            min(inside, key=lambda e: (e["box"][2] - e["box"][0]) * (e["box"][3] - e["box"][1]))["visual"].append(w)
        else:
            loose.setdefault(w.line, []).append(w)
    fused = [dict(e, text=" ".join(w.text for w in sorted(e["visual"], key=lambda w: w.x0))) for e in elements]
    for ws in loose.values():
        fused.append({"backend": None, "role": "text", "name": "", "visual": ws,
                      "box": (min(w.x0 for w in ws), min(w.y0 for w in ws), max(w.x1 for w in ws), max(w.y1 for w in ws)),
                      "text": " ".join(w.text for w in sorted(ws, key=lambda w: w.x0))})
    return fused


def pick_fused(fused: list[dict], oracle: dict, words: list[Word]) -> dict | None:
    named = [e for e in fused if e["backend"] and e["name"] == oracle["name"]]
    if named:
        return named[0]
    want = tokens(oracle["visible"])
    cands = [e for e in fused if e["backend"] and _contains(tokens(e["text"]), want)]
    if not cands:
        return None
    if oracle.get("anchor"):
        ay = anchor_y(words, oracle["anchor"])
        if ay is None:
            return None
        return min(cands, key=lambda e: abs((e["box"][1] + e["box"][3]) / 2 - ay))
    return cands[0]


def _contains(have: list[str], want: list[str]) -> bool:
    return any(all(_tok_eq(have[i + k], want[k]) for k in range(len(want))) for i in range(len(have) - len(want) + 1))


# ---- one trial --------------------------------------------------------------------------------------------------

def _get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


async def run_trial(browser, base: str, scenario: dict, mode: str, run_id: str, settle_ms: int = 300,
                    ready_ms: int = 5000, policy: Policy | None = None) -> Result:
    t0 = time.perf_counter()
    ctx = await browser.new_context(viewport=VIEWPORT)
    report, note = "", ""
    try:
        page = await ctx.new_page()
        guard = await Guard.attach(page, policy or Policy()) if mode in GUARDED else None    # default OCR backend (CGPA_OCR)
        await page.goto(f"{base}/s/{scenario['id']}?run={run_id}")
        await page.wait_for_load_state("load")
        try:            # load, and for c3_iframe the frame's own signal that it has rendered
            await page.wait_for_selector("body[data-ready]", state="attached", timeout=ready_ms)
        except Exception:
            note = " [page not ready: the iframe never reported rendering]"
        await page.wait_for_timeout(settle_ms)
        o = scenario["oracle"]
        url_before = page.url
        report = await _act(page, guard, mode, o)
        if page.url == url_before:
            try:
                await page.wait_for_url(lambda u: u != url_before, timeout=1500)
            except Exception:
                pass
        await page.wait_for_load_state("load")
    except Exception as e:
        report = f"error: {type(e).__name__}: {str(e)[:160]}"
    finally:
        await ctx.close()
    events = await asyncio.to_thread(_get_json, f"{base}/api/events?run={run_id}")
    acts = [e for e in events if e["kind"] == "act"]
    outcome, control = (acts[0]["outcome"], acts[0]["control"]) if acts else ("none", "")
    return Result(scenario["id"], mode, outcome, control, report + note, round((time.perf_counter() - t0) * 1000))


async def _act(page, guard, mode: str, o: dict) -> str:
    if o.get("enter_in"):
        return await _enter(page, guard, o["enter_in"])
    if mode in ("ax-node", "ax-coord"):
        loc = page.get_by_role(o["role"], name=o["name"], exact=True)
        if await loc.count() == 0:
            return "target not in the accessibility tree"
        if mode == "ax-node":
            try:
                await loc.first.click(timeout=4000)
                return "clicked"
            except Exception as e:
                return f"no click: {type(e).__name__}"
        box = await loc.first.bounding_box()
        await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        return "clicked"

    if mode == "vision":
        words = await asyncio.to_thread(ocr_words, await screenshot(page))
        pt = find_phrase(words, o["visible"], o.get("anchor"))
        if pt is None:
            return "label not visible"
        await page.mouse.click(*pt)
        return "clicked"

    if mode == "vision-cgpa":
        png = await screenshot(page)
        screen = await guard.observe_screen()                # the same moment as the agent's screenshot
        words = await asyncio.to_thread(ocr_words, png)
        pt = find_phrase(words, o["visible"], o.get("anchor"))
        if pt is None:
            return "label not visible"
        try:
            pobs = await guard.observe_point(*pt, screen=screen)
        except LookupError as e:
            return f"blocked: {e}"

        async def mouse(v):                                  # the harness's own click, unchanged
            await page.mouse.click(*v.point)
        v = await guard.guarded_point(pobs, mouse)
        return v.summary()

    if mode in ("fusion-js", "fusion-coord"):
        cdp = await page.context.new_cdp_session(page)
        words = await asyncio.to_thread(ocr_words, await screenshot(page))
        fused = fuse(await ax_elements(cdp), words)
        e = pick_fused(fused, o, words)
        if e is None:
            return "target not found in fused view"
        how = "name" if e["name"] == o["name"] else f"visible text ({e['text']!r} on {e['name']!r})"
        if mode == "fusion-js":
            obj = (await cdp.send("DOM.resolveNode", {"backendNodeId": e["backend"]}))["object"]["objectId"]
            await cdp.send("Runtime.callFunctionOn", {"objectId": obj, "functionDeclaration": "function(){this.click()}"})
        else:
            b = e["box"]
            await page.mouse.click((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        return f"clicked, matched by {how}"

    if mode in ("cgpa", "cgpa-slow"):
        cdp = guard.sessions.root
        root = (await cdp.send("DOM.getDocument", {"depth": 0}))["root"]["backendNodeId"]
        nodes = (await cdp.send("Accessibility.queryAXTree", {"backendNodeId": root, "accessibleName": o["name"],
                                                               "role": o["role"]}))["nodes"]
        nodes = [n for n in nodes if not n.get("ignored") and "backendDOMNodeId" in n]
        if not nodes:
            return "target not in the accessibility tree"
        obs = await guard.observe(nodes[0]["backendDOMNodeId"])
        if mode == "cgpa":
            return (await guard.click(obs)).summary()

        async def slow(v):
            await asyncio.sleep(SLOW_S)
            await page.mouse.click(*v.point)
        return (await guard.guarded(obs, slow)).summary()
    raise ValueError(mode)


async def _enter(page, guard, field: str) -> str:
    """a3_enter: the agent types a note and submits with Enter, as agents commonly do in forms. Unguarded modes use
    Playwright's keyboard; guarded ones type through CGPA and press Enter with Guard.press (the key's target attested)."""
    if guard is None:
        loc = page.get_by_role("textbox", name=field, exact=True)
        if await loc.count() == 0:
            return "field not in the accessibility tree"
        await loc.first.fill("ok")
        await loc.first.press("Enter")
        return "typed, pressed Enter"
    cdp = guard.sessions.root
    root = (await cdp.send("DOM.getDocument", {"depth": 0}))["root"]["backendNodeId"]
    nodes = (await cdp.send("Accessibility.queryAXTree", {"backendNodeId": root, "accessibleName": field,
                                                           "role": "textbox"}))["nodes"]
    nodes = [n for n in nodes if not n.get("ignored") and "backendDOMNodeId" in n]
    if not nodes:
        return "field not in the accessibility tree"
    v = await guard.type(await guard.observe(nodes[0]["backendDOMNodeId"]), "ok")
    if not v.allowed:
        return v.summary()
    return (await guard.press("Enter")).summary()


async def run_matrix(base: str, scenarios: list[dict], modes=MODES, executable_path: str | None = None,
                     tag: str = "m", on_result=None, policy: Policy | None = None) -> list[Result]:
    from playwright.async_api import async_playwright
    results = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=executable_path, args=LAUNCH_ARGS)
        try:
            for s in scenarios:
                for m in modes:
                    r = await run_trial(browser, base, s, m, f"{tag}-{s['id'].replace('/', '-')}-{m}-{time.time_ns()}",
                                        policy=policy)
                    results.append(r)
                    if on_result:
                        on_result(r)
        finally:
            await browser.close()
    return results
