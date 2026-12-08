"""Guard: CGPA's public API.

    guard = await Guard.attach(page)              # before page.goto(), so the fence registers first
    obs = await guard.observe_id("delete")        # t_obs: what the agent decided to act on
    verdict = await guard.click(obs)              # t_exec: attest stages 1-4, then dispatch behind the fence
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from . import fence
from .binding import ax_role_name, observe, verify_identity, verify_pixels, agent_hints
from .capture import capture
from .cdp import CDP, FrameSessions, PlaywrightSessions, Worlds
from .hittest import adornment_rects, geometry, recover, resolve_target
from .label import check_label
from .ocr import OCRBackend, default_backend
from .policy import Policy
from .types import Observation, Rect, StageResult, Status, Verdict

if TYPE_CHECKING:
    from .point import PointObservation, ScreenObservation

FOCUSED_FN = ("function(){ const a = globalThis.__cgpa.deepActiveElement();"
              " return !!a && (a === this || globalThis.__cgpa.composedContains(this, a)); }")


class Guard:
    def __init__(self, sessions: FrameSessions, policy: Policy | None = None, ocr: OCRBackend | None = None):
        self.sessions = sessions
        self.policy = policy or Policy()
        self.ocr = ocr if ocr is not None else default_backend()
        self.worlds = Worlds()
        self._installed: set[int] = set()

    @classmethod
    async def attach(cls, page: Any, policy: Policy | None = None, ocr: OCRBackend | None = None) -> "Guard":
        guard = cls(await PlaywrightSessions.create(page), policy, ocr)
        await guard.sync()
        return guard

    async def warm_up(self) -> None:
        """Load the OCR model now rather than on the first click (a no-op for backends without a model)."""
        warm = getattr(self.ocr, "warm", None)
        if warm is not None:
            await asyncio.to_thread(warm)

    async def sync(self) -> None:
        """Find new out-of-process frames and install CGPA's world in their sessions."""
        await self.sessions.refresh()
        for s in self.sessions.sessions:
            if id(s) not in self._installed:
                await self.worlds.install(s)
                await s.send("Accessibility.enable")
                self._installed.add(id(s))

    # ---- locating targets ------------------------------------------------------------------------
    async def find(self, element_id: str, attr: str = "id") -> tuple[CDP, int]:
        """Find an element by id (or another attribute's value) anywhere: shadow roots (open or closed) and every
        frame. Returns the frame's session and the element's backendNodeId."""
        await self.sync()
        for s in self.sessions.sessions:
            root = (await s.send("DOM.getDocument", {"depth": -1, "pierce": True}))["root"]
            hit = _find_attr(root, attr, element_id)
            if hit is not None:
                return s, hit
        raise LookupError(f"no element with {attr}={element_id!r}")

    async def observe(self, backend_node_id: int, session: CDP | None = None) -> Observation:
        await self.sync()
        obs = await observe(self, session or self.sessions.root, backend_node_id)
        await self._release()
        return obs

    async def observe_id(self, element_id: str) -> Observation:
        session, bid = await self.find(element_id)
        return await self.observe(bid, session)

    # ---- attestation -------------------------------------------------------------------------------
    async def attest(self, obs: Observation, recover_scroll: bool | None = None) -> tuple[Verdict, Rect | None]:
        """Run stages 1-4a at t_exec without dispatching anything."""
        p = self.policy
        v = Verdict(allowed=False)
        await self.sync()
        ident = await verify_identity(self, obs)
        v.stages.append(ident)
        if not ident.ok:
            v.outcome = "blocked"
            return v, None
        target = await resolve_target(self, obs.session, obs.backend_node_id, obs.frame_id)
        s1, s2, rect = await geometry(self, target)
        if not (s1.ok and s2.ok) and (p.recover if recover_scroll is None else recover_scroll):
            r1, r2, rrect, block = await recover(self, target)
            if block is not None:
                v.scroll = block
                s1, s2, rect = r1, r2, rrect
                s1.detail["recovered_by_scroll"] = block
        v.stages += [s1, s2]
        if not (s1.ok and s2.ok) or rect is None:
            v.outcome = "blocked"
            return v, rect
        scale = p.ocr_scale if p.stage3 else 1.0
        img = await capture(self.sessions.root, rect, scale=scale)   # one capture, two uses
        masks = await adornment_rects(self, target, rect) if p.stage3 and p.mask_adornments else []
        v.stages.append(await check_label(self, rect, obs.name, img, hints=obs.hints, masks=masks)
                        if p.stage3 else StageResult("stage3", Status.SKIP, "disabled"))
        v.stages.append(await verify_pixels(self, obs, rect, img, scale, box_size=s1.detail.get("box_size")))
        v.point = s1.detail.get("point") or rect.center
        v.allowed = all(s.ok or (s.status is Status.UNVERIFIABLE and p.unverifiable == "allow") for s in v.stages)
        v.outcome = "attested" if v.allowed else "blocked"
        await self._release()
        return v, rect

    async def scan(self, backend_node_id: int, session: CDP | None = None, label: bool = False) -> Verdict:
        """Measurement mode: stages 1-2 (and 3 if `label`) at the current state. Read-only: no recovery
        scroll, no binding, no dispatch. Used by the crawls."""
        session = session or self.sessions.root
        target = await resolve_target(self, session, backend_node_id)
        s1, s2, rect = await geometry(self, target)
        v = Verdict(allowed=False, stages=[s1, s2], point=s1.detail.get("point") or (rect.center if rect else None),
                    outcome="scanned")
        if label and s1.ok and s2.ok and rect is not None:
            _, name = await ax_role_name(session, backend_node_id)
            masks = await adornment_rects(self, target, rect) if self.policy.mask_adornments else []
            v.stages.append(await check_label(self, rect, name, hints=await agent_hints(session, backend_node_id),
                                              masks=masks))
        v.allowed = all(st.ok for st in v.stages)
        await self._release()
        return v

    # ---- dispatch ----------------------------------------------------------------------------------
    async def click(self, obs: Observation) -> Verdict:
        """Attest, then click at the attested point with CDP mouse events, fenced."""
        root = self.sessions.root

        async def mouse(v: Verdict) -> None:
            x, y = v.point
            if self.policy.move_mouse:
                await root.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            for kind in ("mousePressed", "mouseReleased"):
                await root.send("Input.dispatchMouseEvent",
                                {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})

        return await self.guarded(obs, mouse)

    async def guarded(self, obs: Observation, dispatch: Callable[[Verdict], Awaitable[Any]],
                      recover_scroll: bool | None = None) -> Verdict:
        """Guard a click that the harness performs itself.

        Attests `obs` (stages 1-4a); if allowed, arms the fence in every frame and awaits `dispatch(verdict)`, in
        which the harness clicks with its own machinery (`verdict.point` is the attested point, `verdict.scroll`
        any recovery scroll CGPA made). The fence cancels any trusted pointer event that would activate another
        element, so a harness clicking stale coordinates or racing a page change is stopped in the renderer.
        `dispatch` is not called when attestation blocks. Its return value is kept in `verdict.dispatch_result`."""
        v, _ = await self.attest(obs, recover_scroll)
        if not v.allowed:
            return v
        return await self._fenced(obs, v, dispatch)

    # ---- keyboard (cgpa.keys) ----------------------------------------------------------------------------------
    async def attest_key(self, key: str) -> Verdict:
        """What `key` would activate from the focused element, attested like a click on it."""
        from .keys import attest_key
        return await attest_key(self, key)

    async def press(self, key: str) -> Verdict:
        from .keys import press
        return await press(self, key)

    # ---- coordinate mode (cgpa.point) --------------------------------------------------------------------------
    async def observe_screen(self) -> "ScreenObservation":
        """Call when the harness takes the agent's screenshot (t_obs of the coordinate clicks that follow)."""
        from .point import observe_screen
        return await observe_screen(self)

    async def observe_point(self, x: float, y: float, screen: "ScreenObservation | None" = None,
                            intended: int | None = None) -> "PointObservation":
        """The element a click at (x, y) would activate, bound to the agent's screenshot `screen`; `intended`: the
        node the agent located there, if the harness knows it (it must then be what the click activates)."""
        from .point import observe_point
        return await observe_point(self, x, y, screen, intended)

    async def attest_point(self, pobs: "PointObservation") -> Verdict:
        from .point import attest_point
        return await attest_point(self, pobs)

    async def guarded_point(self, pobs: "PointObservation", dispatch: Callable[[Verdict], Awaitable[Any]]) -> Verdict:
        """Guard a coordinate click the harness performs itself at (pobs.x, pobs.y)."""
        v = await self.attest_point(pobs)
        if not v.allowed:
            return v
        return await self._fenced(pobs.obs, v, dispatch)

    async def click_at(self, pobs: "PointObservation") -> Verdict:
        root = self.sessions.root

        async def mouse(v: Verdict) -> None:
            x, y = v.point
            if self.policy.move_mouse:
                await root.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            for kind in ("mousePressed", "mouseReleased"):
                await root.send("Input.dispatchMouseEvent",
                                {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})

        return await self.guarded_point(pobs, mouse)

    async def _fenced(self, obs: Observation, v: Verdict, dispatch: Callable[[Verdict], Awaitable[Any]]) -> Verdict:
        t0 = time.perf_counter()
        arm_id = await fence.arm(self, obs, "pointer") if self.policy.fence else 0
        keeper = (asyncio.create_task(fence.keep_armed(self, arm_id))
                  if self.policy.fence and self.policy.fence_extend else None)
        try:
            v.dispatch_result = await dispatch(v)
            if self.policy.fence:
                await fence.settle(self, arm_id, "click")
        finally:
            if keeper is not None:
                keeper.cancel()
            log = await fence.disarm(self, arm_id) if self.policy.fence else []
        v.dispatched = True
        v.stages.append(_fence_result(log, "click", t0) if self.policy.fence else StageResult("stage4_fence", Status.SKIP, "disabled"))
        v.allowed = v.stages[-1].ok
        v.outcome = "clicked" if v.allowed else ("cancelled by fence" if v.stages[-1].status is Status.FAIL else "delivery unconfirmed")
        return v

    async def type(self, obs: Observation, text: str) -> Verdict:
        v = await self.click(obs)
        if not v.allowed:
            return v
        t0 = time.perf_counter()
        focused = await self.worlds.call_on(obs.session, obs.frame_id, obs.backend_node_id, FOCUSED_FN)
        if not focused:
            v.allowed, v.outcome = False, "blocked"
            v.stages.append(StageResult("stage4_focus", Status.FAIL, "focus is not on the target", ms=_ms(t0)))
            return v
        arm_id = await fence.arm(self, obs, "input") if self.policy.fence else 0
        try:
            await self.sessions.root.send("Input.insertText", {"text": text})
            if self.policy.fence:
                await fence.settle(self, arm_id, "input")
        finally:
            log = await fence.disarm(self, arm_id) if self.policy.fence else []
        r = _fence_result(log, "input", t0) if self.policy.fence else StageResult("stage4_fence_input", Status.SKIP)
        r.stage = "stage4_fence_input"
        v.stages.append(r)
        v.allowed = r.ok
        v.outcome = "typed" if r.ok else ("cancelled by fence" if r.status is Status.FAIL else "delivery unconfirmed")
        return v

    async def _release(self) -> None:
        for s in self.sessions.sessions:
            await self.worlds.release(s)


def _fence_result(log: list[dict], confirm: str, t0: float) -> StageResult:
    bad = [e for e in log if not e["ok"]]
    if bad:
        return StageResult("stage4_fence", Status.FAIL, f"{bad[0]['type']} landed on {bad[0]['target']}; cancelled",
                           {"log": log}, _ms(t0))
    if not any(e["type"] == confirm and e["ok"] for e in log):
        return StageResult("stage4_fence", Status.UNVERIFIABLE, f"no {confirm} event reached the target",
                           {"log": log}, _ms(t0))
    return StageResult("stage4_fence", Status.PASS, "", {"events": len(log)}, _ms(t0))


def _find_attr(node: dict, attr: str, value: str) -> int | None:
    a = node.get("attributes") or []
    if any(a[i] == attr and a[i + 1] == value for i in range(0, len(a) - 1, 2)):
        return node["backendNodeId"]
    for key in ("children", "shadowRoots"):
        for c in node.get(key, []) or []:
            r = _find_attr(c, attr, value)
            if r is not None:
                return r
    if node.get("contentDocument"):
        return _find_attr(node["contentDocument"], attr, value)
    return None


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)
