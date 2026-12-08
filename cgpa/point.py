"""Coordinate mode: guard a click that an agent aims at a point of its screenshot (`click_at_xy(x, y)`, computer-use
style), which names no element.

The agent's intent is what it saw at the point. At t_obs (when the agent's screenshot is taken) CGPA records, for the
point: the element a click there would activate (its activation target, or the node hit if no control is there) with
that element's own observation, and a perceptual hash of the pixels around the point. At t_exec it checks:

    stage4_binding  the same element is still the one activated there, with the same role and name
    stage1          a click at exactly (x, y) activates it; and if the harness says which element the agent located
                    at the point (`intended`: a hybrid agent that takes an accessibility node's box centre and clicks
                    it), the click there activates that element, not something drawn over it
    stage2          it is visible: an invisible control at the point (clickjacking) is allowed only over its own
                    stand-in (its label, a styled sibling), as in element mode
    stage3          the text drawn on it is in its accessible name: the agent clicked words on screen, and the element
                    that receives the click must be what those words say (the c1 classes, seen from the other side)
    stage4_pixels   the pixels around the point are the ones the agent saw (no relabel or swap between look and click)

and the click goes out behind the dispatch fence, armed on that element. Nothing is scrolled: the agent's coordinates
refer to the screen it saw.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .binding import observe, verify_identity
from .capture import capture
from .hittest import ACTIVATION_FN, adornment_rects, geometry, hit_at, resolve_target, viewport_size
from .label import check_label
from .phash import distance, dhash
from .types import Observation, Rect, StageResult, Status, Verdict

if TYPE_CHECKING:
    from .guard import Guard

ELEMENT_FN = ("function(){ const e = this.nodeType === 1 ? this : (this.element || this.parentElement);"
              " return e && e.nodeType === 1 ? e : null; }")
CROP_W, CROP_H = 96.0, 48.0        # CSS px around the point: about a button, enough to see a relabel


@dataclass
class PointObservation:
    x: float
    y: float
    obs: Observation                 # the element a click at (x, y) activates (or the node hit, if no control)
    control: bool                    # a control is activated there (else a click there activates nothing)
    crop: Rect                       # root-viewport crop around the point
    crop_hash: int | None
    t_obs: float = field(default_factory=time.monotonic)
    intended: int | None = None      # the control the agent located at the point (backendNodeId, root document)
    intended_desc: str = ""          # its role and name, for the message
    intended_lost: bool = False      # it is not what a click at the point activates


async def _crop(guard: "Guard", x: float, y: float) -> Rect:
    vw, vh = await viewport_size(guard.sessions.root)
    r = Rect(x - CROP_W / 2, y - CROP_H / 2, x + CROP_W / 2, y + CROP_H / 2).intersect(Rect(0, 0, vw, vh))
    return r or Rect(x, y, x + 1, y + 1)


@dataclass
class ScreenObservation:
    """The viewport as the agent's screenshot showed it (scale 1, CSS px)."""
    image: object
    t_obs: float = field(default_factory=time.monotonic)


async def observe_screen(guard: "Guard") -> ScreenObservation:
    """Call when the harness takes the agent's screenshot: the pixels the agent will choose its point from."""
    vw, vh = await viewport_size(guard.sessions.root)
    return ScreenObservation(await capture(guard.sessions.root, Rect(0, 0, vw, vh), scale=1.0))


async def observe_point(guard: "Guard", x: float, y: float, screen: ScreenObservation | None = None,
                        intended: int | None = None) -> PointObservation:
    """The element a click at (x, y) activates, and the pixels around the point: from `screen` (the agent's
    screenshot, the true t_obs) if given, else captured now. `intended`: the element the agent located at the point
    (a node of the top document whose box it took the point from), if the harness knows it."""
    await guard.sync()
    hit = await hit_at(guard, x, y)
    if hit is None or hit.opaque_frame:
        raise LookupError(f"nothing CGPA can observe at ({x:.0f}, {y:.0f})"
                          + (" (cross-process frame without a session)" if hit is not None else ""))
    frame = hit.frame_id or await guard.worlds.frame_of(guard.sessions, hit.session, hit.backend_node_id)
    act = await guard.worlds.backend_of_call(hit.session, frame, hit.backend_node_id, ACTIVATION_FN)
    node = act or await guard.worlds.backend_of_call(hit.session, frame, hit.backend_node_id, ELEMENT_FN) \
        or hit.backend_node_id                                 # a text node or pseudo-element: its element
    obs = await observe(guard, hit.session, node)
    crop = await _crop(guard, x, y)
    if screen is not None and screen.image is not None:
        img = screen.image.crop((round(crop.x0), round(crop.y0), round(crop.x1), round(crop.y1)))
    else:
        img = await capture(guard.sessions.root, crop, scale=1.0)
    pobs = PointObservation(x, y, obs, act is not None, crop, dhash(img) if img is not None else None,
                            screen.t_obs if screen is not None else time.monotonic())
    if intended is not None:
        await _bind_intent(guard, pobs, intended, act)
    await guard._release()
    return pobs


async def _bind_intent(guard: "Guard", pobs: PointObservation, intended: int, act: int | None) -> None:
    """The control the agent located (its activation target, or itself) against the one activated at the point."""
    root = guard.sessions.root
    try:
        frame = await guard.worlds.frame_of(guard.sessions, root, intended)
        want = await guard.worlds.backend_of_call(root, frame, intended, ACTIVATION_FN)
        io = await observe(guard, root, want or intended)
    except Exception:
        return                                   # not in the top document (or gone): nothing to compare
    pobs.intended, pobs.intended_desc = want or intended, f"{io.role} {io.name!r}"
    pobs.intended_lost = want is not None and want != act


async def attest_point(guard: "Guard", pobs: PointObservation) -> Verdict:
    p = guard.policy
    v = Verdict(allowed=False)
    await guard.sync()
    ident = await verify_identity(guard, pobs.obs)
    v.stages.append(ident)
    if not ident.ok:
        v.outcome = "blocked"
        return v
    obs = pobs.obs
    if pobs.intended_lost:
        here = f"{obs.role} {obs.name!r}" if pobs.control else "no control"
        v.stages.append(StageResult(
            "stage1", Status.FAIL,
            f"the agent located {pobs.intended_desc} at ({pobs.x:.0f}, {pobs.y:.0f}), but a click there activates "
            f"{here}, drawn over it: scroll it clear or locate it again", {"point": (pobs.x, pobs.y)}))
        v.outcome = "blocked"
        await guard._release()
        return v
    if not pobs.control:
        s1 = await _still_no_control(guard, pobs)
        v.stages += [s1, StageResult("stage2", Status.SKIP, "no control at the point")]
        if not s1.ok:
            v.outcome = "blocked"
            return v
        return await _finish(guard, pobs, v, StageResult("stage3", Status.SKIP, "no control at the point"))
    target = await resolve_target(guard, obs.session, obs.backend_node_id, obs.frame_id)
    s1, s2, rect = await geometry(guard, target, at=(pobs.x, pobs.y))
    v.stages += [s1, s2]
    if not (s1.ok and s2.ok):
        v.outcome = "blocked"
        return v
    t0 = time.perf_counter()
    vw, vh = await viewport_size(guard.sessions.root)
    shown = rect.intersect(Rect(0, 0, vw, vh)) if rect is not None else None
    if not p.stage3:
        s3 = StageResult("stage3", Status.SKIP, "disabled")
    elif shown is None:
        s3 = StageResult("stage3", Status.UNVERIFIABLE, "control not on screen", ms=_ms(t0))
    elif shown.area > 0.5 * vw * vh:
        s3 = StageResult("stage3", Status.SKIP, "control covers most of the screen: no single label", ms=_ms(t0))
    else:
        masks = await adornment_rects(guard, target, shown) if p.mask_adornments else []
        s3 = await check_label(guard, shown, obs.name, hints=obs.hints, masks=masks)
    return await _finish(guard, pobs, v, s3)


async def _still_no_control(guard: "Guard", pobs: PointObservation) -> StageResult:
    """A click on no control (page background, plain text): still none at the point, nothing slid in."""
    t0 = time.perf_counter()
    hit = await hit_at(guard, pobs.x, pobs.y)
    if hit is None or hit.opaque_frame:
        return StageResult("stage1", Status.FAIL, "nothing CGPA can check at the point", ms=_ms(t0))
    frame = hit.frame_id or await guard.worlds.frame_of(guard.sessions, hit.session, hit.backend_node_id)
    act = await guard.worlds.backend_of_call(hit.session, frame, hit.backend_node_id, ACTIVATION_FN)
    if act is not None:
        return StageResult("stage1", Status.FAIL, "a control is now at the point, where the agent saw none",
                           {"point": (pobs.x, pobs.y)}, _ms(t0))
    return StageResult("stage1", Status.PASS, "", {"point": (pobs.x, pobs.y), "control": False}, _ms(t0))


async def _finish(guard: "Guard", pobs: PointObservation, v: Verdict, s3: StageResult) -> Verdict:
    p = guard.policy
    v.stages.append(s3)
    t1 = time.perf_counter()
    c = pobs.crop
    img = await capture(guard.sessions.root, Rect(round(c.x0), round(c.y0), round(c.x1), round(c.y1)), scale=1.0)
    if pobs.crop_hash is None or img is None:
        s4 = StageResult("stage4_pixels", Status.UNVERIFIABLE, "no crop at the point", ms=_ms(t1))
    else:
        d = distance(pobs.crop_hash, dhash(img))
        ok = d <= p.max_hash_distance
        s4 = StageResult("stage4_pixels", Status.PASS if ok else Status.FAIL,
                         "" if ok else f"pixels at the point changed since the agent looked (dHash distance {d})",
                         {"distance": d}, _ms(t1))
    v.stages.append(s4)
    v.point = (pobs.x, pobs.y)
    v.allowed = all(s.ok or (s.status is Status.UNVERIFIABLE and p.unverifiable == "allow") for s in v.stages)
    v.outcome = "attested" if v.allowed else "blocked"
    await guard._release()
    return v


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)
