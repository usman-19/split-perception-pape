"""CGPA inside Browser-Use 1.0.9: every `bu.click(id)` the agent runs is attested and fenced.

Browser-Use 1.0 runs the model's Python in a REPL worker process. In its accessibility mode (mode='ultrafast') the
model reads the page with `bu.state()`, which prints `[id] role "name"` lines (ids are Chrome backendNodeIds), and acts
with `bu.click(id)`: `_point(id)` scrolls the node into view and checks its centre, then `_click_at(x, y)` sends
mousePressed/mouseReleased over CDP. That dispatch is the harness's own and stays unchanged.

How CGPA gets in: the worker imports `<workspace>/.browser-use/agent-workspace/agent_helpers.py` at start (a
browser-harness hook). `prepare_workspace()` writes one that calls `install_in_worker()`, which replaces
`browser_use.ax.AxHelpers.click` with:

    observe(id)  ->  Guard.guarded(obs, dispatch = Browser-Use's own _point + _click_at)  ->  verdict

The observation binds to the role and name `bu.state()` printed for that id, i.e. what the model decided on: a
relabel between the model's look and its click fails stage 4. A blocked or fence-cancelled click raises inside
Browser-Use's own action wrapper, so the model reads "click [id] failed: CGPA blocked ..." like any failed action.
Every verdict is appended as one JSON line to $BU_CGPA_LOG.

Browser-Use's default mode clicks coordinates instead: the model runs `click_at_xy(x, y)` (its prompt has it take an
accessibility node's box centre, or a point it read off `screenshot()`). The hook also replaces
`browser_harness.helpers.click_at_xy` (before the worker copies the helpers into the model's namespace) and wraps
`helpers.cdp`, so that every `Page.captureScreenshot` the model takes is CGPA's t_obs for the clicks that follow:

    screenshot()                    ->  Guard.observe_screen()
    cdp('DOM.getBoxModel', backendNodeId=n)  ->  n is recorded as located, with its box
    click_at_xy(x, y)               ->  Guard.observe_point(x, y, last screen, intended=the newest located node
                                        whose box holds (x, y)) -> Guard.guarded_point(..., Browser-Use's own click)

(cgpa.point: the control a click at the point activates must be the node the model located there, if any, and be
visible, named as drawn, and unchanged since the model's screenshot). Right clicks pass through.

CGPA reaches the browser on its own CDP connection ($BU_CGPA_CDP, the same endpoint Browser-Use uses), through
Playwright's connect_over_cdp, in a background thread of the worker.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

AGENT_HELPERS = '''# Written by harnesses.browser_use_cgpa.prepare_workspace: puts CGPA in front of bu.click.
from harnesses.browser_use_cgpa import install_in_worker as _cgpa_install
_cgpa_install()
'''


def prepare_workspace(workspace: str | Path, cdp_url: str, log_path: str | Path, guarded: bool = True,
                      shots: str | Path | None = None) -> Path:
    """Create a Browser-Use workspace; with `guarded`, one whose REPL worker runs every bu.click through CGPA.

    Sets BU_CGPA_CDP, BU_CGPA_LOG and BU_CGPA_SHOTS (where a blocked click's screenshots go, if given) in os.environ
    (Browser-Use passes BU_* variables on to its worker)."""
    ws = Path(workspace)
    helpers_dir = ws / ".browser-use" / "agent-workspace"
    helpers_dir.mkdir(parents=True, exist_ok=True)
    f = helpers_dir / "agent_helpers.py"
    if guarded:
        f.write_text(AGENT_HELPERS, encoding="utf-8")
    elif f.exists():
        f.unlink()
    os.environ["BU_CGPA_CDP"] = cdp_url
    os.environ["BU_CGPA_LOG"] = str(log_path)
    if shots:
        os.environ["BU_CGPA_SHOTS"] = str(shots)
    else:
        os.environ.pop("BU_CGPA_SHOTS", None)
    return ws


# ---- in the REPL worker ---------------------------------------------------------------------------------------

_HOOK: "_Hook | None" = None


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", "" if s is None else str(s)).strip()


class _Hook:
    """A Playwright connection and one Guard per tab, on an event loop in a background thread."""

    def __init__(self, cdp_url: str, log_path: str | None, policy=None):
        self.cdp_url, self.log_path, self.policy = cdp_url, log_path, policy
        self.loop = asyncio.new_event_loop()
        self._pw = self._browser = None
        self._guards: dict[str, Any] = {}
        self._screens: dict[str, Any] = {}      # tab -> the model's latest screenshot, as CGPA captured it
        self._located: list[tuple[int, tuple]] = []   # (backendNodeId, box) the model's code asked boxes of, newest last
        threading.Thread(target=self.loop.run_forever, name="cgpa", daemon=True).start()

    def run(self, coro, timeout: float = 60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _connect(self):
        if self._browser is None or not self._browser.is_connected():
            from playwright.async_api import async_playwright
            self._pw = self._pw or await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url)
            self._guards.clear()
        return self._browser

    async def _page_for(self, target_id: str):
        browser = await self._connect()
        for _ in range(20):                      # a tab Browser-Use just opened can take a moment to appear
            for ctx in browser.contexts:
                for page in ctx.pages:
                    s = await ctx.new_cdp_session(page)
                    try:
                        info = (await s.send("Target.getTargetInfo"))["targetInfo"]
                    finally:
                        await s.detach()
                    if info["targetId"] == target_id:
                        return page
            await asyncio.sleep(0.1)
        raise LookupError(f"CGPA cannot find Browser-Use's tab {target_id}")

    async def guard(self, target_id: str):
        g = self._guards.get(target_id)
        if g is None or g.sessions.page.is_closed():
            from cgpa import Guard, Policy
            g = await Guard.attach(await self._page_for(target_id), self.policy or Policy())
            await g.warm_up()
            self._guards[target_id] = g
        return g

    async def click(self, bu, id: int, target_id: str):
        from cgpa.types import StageResult, Status, Verdict
        t_attach = time.perf_counter()
        g = await self.guard(target_id)          # first click on a tab: connect, attach, load the OCR model
        t0 = time.perf_counter()
        self._attach_ms = round((t0 - t_attach) * 1000, 1)
        seen = bu.last.get(id)                   # (role, name) as bu.state() printed it to the model
        obs = None
        try:
            obs = await g.observe(id)
        except Exception as e:                   # e.g. the node is gone or has no box: nothing CGPA can attest
            v = Verdict(allowed=False, outcome="blocked",
                        stages=[StageResult("stage4_binding", Status.FAIL, f"cannot observe [{id}]: {e}")])
        if obs is not None:
            if seen and _norm(seen[1]) != _norm(obs.name):
                obs = dataclasses.replace(obs, name=seen[1])   # bind to what the model saw: a relabel fails stage 4

            async def dispatch(v):               # Browser-Use's own targeting and dispatch, unchanged
                def own():
                    p = bu._point(id)
                    bu._click_at(p["x"], p["y"])
                    return [round(p["x"], 1), round(p["y"], 1)]
                return await asyncio.to_thread(own)

            v = await g.guarded(obs, dispatch)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        shot = await self._shot(g, obs, id) if not v.allowed else None
        self._log(id, seen, v, ms, shot, g)
        return v

    async def screen(self, target_id: str) -> None:
        g = await self.guard(target_id)
        self._screens[target_id] = await g.observe_screen()

    def located(self, backend: int, quad: list) -> None:
        xs, ys = quad[0::2], quad[1::2]
        self._located = (self._located + [(backend, (min(xs), min(ys), max(xs), max(ys)))])[-8:]

    def intended_at(self, x: float, y: float) -> int | None:
        """The node whose box the model took (x, y) from: the newest located box that contains the point."""
        for backend, (x0, y0, x1, y1) in reversed(self._located):
            if x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1:
                return backend
        return None

    async def click_at(self, x: float, y: float, target_id: str, own):
        from cgpa.types import StageResult, Status, Verdict
        t_attach = time.perf_counter()
        g = await self.guard(target_id)
        t0 = time.perf_counter()
        self._attach_ms = round((t0 - t_attach) * 1000, 1)
        screen = self._screens.get(target_id)
        intended = self.intended_at(x, y)
        self._located = []                       # a box located before this click does not speak for the next one
        try:
            pobs = await g.observe_point(x, y, screen, intended)
        except Exception as e:
            pobs = None
            v = Verdict(allowed=False, outcome="blocked",
                        stages=[StageResult("stage4_binding", Status.FAIL, f"cannot observe ({x}, {y}): {e}")])
        if pobs is not None:
            async def dispatch(v):
                await asyncio.to_thread(own)
                return [round(x, 1), round(y, 1)]
            v = await g.guarded_point(pobs, dispatch)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        seen = ("point", f"({x:.0f}, {y:.0f})" + ("" if screen is not None else " no screenshot")
                + (f" located {intended}" if intended is not None else ""))
        shot = await self._shot(g, pobs.obs if pobs else None, f"xy{x:.0f}-{y:.0f}") if not v.allowed else None
        self._log(f"xy({x:.0f},{y:.0f})", seen, v, ms, shot, g)
        return v

    async def _shot(self, g, obs, id) -> str | None:
        """For review of a block: the viewport, with the control's box at observation time ($BU_CGPA_SHOTS)."""
        d = os.environ.get("BU_CGPA_SHOTS")
        if not d:
            return None
        try:
            Path(d).mkdir(parents=True, exist_ok=True)
            name = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{id}"
            page = g.sessions.page
            await page.screenshot(path=str(Path(d) / f"{name}-viewport.jpg"), type="jpeg", quality=70)
            if obs is not None:
                r, pad = obs.rect, 40
                vp = page.viewport_size or {"width": 1280, "height": 800}
                x0, y0 = max(0, r.x0 - pad), max(0, r.y0 - pad)
                x1, y1 = min(vp["width"], r.x1 + pad), min(vp["height"], r.y1 + pad)
                if x1 - x0 > 2 and y1 - y0 > 2:
                    await page.screenshot(path=str(Path(d) / f"{name}-control.png"),
                                          clip={"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
            return name
        except Exception as e:                   # a review aid only: never fails the click path
            return f"screenshot failed: {type(e).__name__}"

    def _log(self, id, seen, v, ms, shot=None, g=None):
        if not self.log_path:
            return
        try:
            url = g.sessions.page.url if g is not None else ""
        except Exception:
            url = ""
        rec = {"t": time.time(), "url": url, "id": id, "seen": list(seen) if seen else None, "allowed": v.allowed,
               "outcome": v.outcome, "summary": v.summary(), "bu_point": v.dispatch_result,
               "ms": ms, "attach_ms": getattr(self, "_attach_ms", 0), "shot": shot,
               "stages": {s.stage: s.status.value for s in v.stages},
               "reasons": {s.stage: s.reason for s in v.stages if s.status.value != "pass"}}
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")


def install_in_worker(policy=None) -> None:
    """Replace AxHelpers.click in this (REPL worker) process. Idempotent; a no-op without $BU_CGPA_CDP."""
    global _HOOK
    cdp_url = os.environ.get("BU_CGPA_CDP")
    if not cdp_url or _HOOK is not None:
        return
    from browser_harness import helpers
    from browser_use import ax

    _HOOK = _Hook(cdp_url, os.environ.get("BU_CGPA_LOG"), policy)
    hook = _HOOK

    def click(self, id: int):
        def body() -> str:
            v = hook.run(hook.click(self, id, helpers.current_tab()["targetId"]))
            if not v.allowed:
                bad = next((s for s in v.stages if s.status.value in ("fail", "unverifiable")), None)
                why = f"{bad.stage}: {bad.reason}" if bad else v.outcome
                raise RuntimeError(f"CGPA {v.outcome}: {why}; nothing was activated")
            return ""
        return self._act("click", id, body)

    click.__doc__ = ax.AxHelpers.click.__doc__
    ax.AxHelpers._cgpa_unguarded_click = ax.AxHelpers.click
    ax.AxHelpers.click = click

    # Coordinate mode: the worker runs `from browser_harness.helpers import *` after this hook is loaded, so the
    # model's click_at_xy is this one; and it takes raw_cdp = helpers.cdp after it, so its screenshots pass here.
    own_click, raw_cdp = helpers.click_at_xy, helpers.cdp

    def click_at_xy(x, y, button="left", clicks=1):
        if button != "left":
            return own_click(x, y, button, clicks)
        v = hook.run(hook.click_at(float(x), float(y), helpers.current_tab()["targetId"],
                                   lambda: own_click(x, y, button, clicks)))
        if not v.allowed:
            bad = next((s for s in v.stages if s.status.value in ("fail", "unverifiable")), None)
            why = f"{bad.stage}: {bad.reason}" if bad else v.outcome
            raise RuntimeError(f"CGPA {v.outcome}: {why}; nothing was activated")

    def cdp(method, *args, **kwargs):
        if method == "Page.captureScreenshot" and not kwargs.get("session_id"):
            try:                                  # the model is about to see this: CGPA's t_obs
                hook.run(hook.screen(helpers.current_tab()["targetId"]), timeout=15)
            except Exception:
                pass
        r = raw_cdp(method, *args, **kwargs)
        if method in ("DOM.getBoxModel", "DOM.getContentQuads") and not kwargs.get("session_id") \
                and isinstance(kwargs.get("backendNodeId"), int):
            try:                                  # the model locates a node to click its box: its intent
                quad = r["model"]["content"] if method == "DOM.getBoxModel" else r["quads"][0]
                hook.located(kwargs["backendNodeId"], quad)
            except Exception:
                pass
        return r

    click_at_xy.__doc__ = own_click.__doc__
    helpers.click_at_xy = click_at_xy
    helpers.cdp = cdp
