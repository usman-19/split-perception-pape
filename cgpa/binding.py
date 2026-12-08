"""Stage 4a: bind what the agent observed at t_obs to what is dispatched at t_exec."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from .capture import capture
from .cdp import CDP
from .hittest import geometry, resolve_target, scroll_offset
from .phash import distance, dhash
from .types import Observation, StageResult, Status

if TYPE_CHECKING:
    from .guard import Guard

DOCUMENT_FN = "function(){ return this.ownerDocument; }"
CONNECTED_FN = "function(){ return this.isConnected; }"


async def ax_role_name(session: CDP, backend_node_id: int) -> tuple[str, str]:
    nodes = (await session.send("Accessibility.getPartialAXTree",
                                {"backendNodeId": backend_node_id, "fetchRelatives": False}))["nodes"]
    a = next((n for n in nodes if n.get("backendDOMNodeId") == backend_node_id), nodes[0] if nodes else {})
    return str(a.get("role", {}).get("value", "")), str(a.get("name", {}).get("value", "")).strip()


async def agent_hints(session: CDP, backend_node_id: int) -> str:
    """Text besides the name that agents are shown for a control: AX description and value, and the placeholder
    and title attributes. A search box showing "Search the web" with the name "Enter your search term" is not
    a mismatch: agents see the placeholder too (pilot re-run: 7 of 43 stage-3 failures)."""
    out: list[str] = []
    try:
        nodes = (await session.send("Accessibility.getPartialAXTree",
                                    {"backendNodeId": backend_node_id, "fetchRelatives": False}))["nodes"]
        a = next((n for n in nodes if n.get("backendDOMNodeId") == backend_node_id), {})
        for key in ("description", "value"):
            v = (a.get(key) or {}).get("value")
            if v:
                out.append(str(v))
        attrs = (await session.send("DOM.describeNode", {"backendNodeId": backend_node_id}))["node"].get("attributes") or []
        for i in range(0, len(attrs) - 1, 2):
            if attrs[i] in ("placeholder", "title", "aria-placeholder"):
                out.append(attrs[i + 1])
    except Exception:
        pass
    return " ".join(out)


async def observe(guard: "Guard", session: CDP, backend_node_id: int) -> Observation:
    target = await resolve_target(guard, session, backend_node_id)
    doc = await guard.worlds.backend_of_call(session, target.frame_id, backend_node_id, DOCUMENT_FN)
    role, name = await ax_role_name(session, backend_node_id)
    s1, s2, rect = await geometry(guard, target)
    if rect is None:
        raise ValueError("target has no layout box")
    px, py = await scroll_offset(guard.sessions.root)
    clear = s1.ok and s2.ok
    h = None
    # Hash at the scale attestation captures at (stage 3's OCR crop, reused for stage 4a): text rendered at 1x and at
    # 3x differs after downsampling to the 9x8 hash grid, by up to 16 bits on small links, with nothing changed.
    scale = guard.policy.ocr_scale if guard.policy.stage3 else 1.0
    if clear:
        img = await capture(guard.sessions.root, rect, scale=scale)
        h = dhash(img) if img is not None else None
    return Observation(session=session, frame_id=target.frame_id, backend_node_id=backend_node_id, document_id=doc,
                       role=role, name=name, rect=rect, page_rect=rect.shifted(px, py), clear=clear, dhash=h,
                       hints=await agent_hints(session, backend_node_id), hash_scale=scale,
                       box_size=s1.detail.get("box_size"))


async def verify_identity(guard: "Guard", obs: Observation) -> StageResult:
    """Same node, same document, same role and name, same size, and not too old."""
    t0 = time.perf_counter()
    p = guard.policy

    def fail(reason: str, **detail) -> StageResult:
        return StageResult("stage4_binding", Status.FAIL, reason, detail, _ms(t0))

    try:
        connected = await guard.worlds.call_on(obs.session, obs.frame_id, obs.backend_node_id, CONNECTED_FN)
    except Exception:
        return fail("target node no longer exists")
    if not connected:
        return fail("target was removed from the page")
    doc = await guard.worlds.backend_of_call(obs.session, obs.frame_id, obs.backend_node_id, DOCUMENT_FN)
    if doc != obs.document_id:
        return fail("document changed since observation (navigation)")
    role, name = await ax_role_name(obs.session, obs.backend_node_id)
    if (role, name) != (obs.role, obs.name):
        return fail(f"accessible name changed: {obs.role} {obs.name!r} -> {role} {name!r}")
    age = time.monotonic() - obs.t_obs
    if p.max_observation_age_s is not None and age > p.max_observation_age_s:
        return fail(f"observation is {age:.1f}s old")
    return StageResult("stage4_binding", Status.PASS, "", {"age_s": round(age, 3)}, _ms(t0))


async def verify_pixels(guard: "Guard", obs: Observation, rect, img=None, img_scale: float = 1.0,
                        box_size: tuple[float, float] | None = None) -> StageResult:
    """The target looks as it did at t_obs (only meaningful if it was unobstructed then). `img`, if given, is a crop
    of `rect` at `img_scale`; it is used only if that is the scale the observation was hashed at. The size check
    compares full layout boxes when both are known: a link cut off by its column's overflow, scrolled into view by
    recovery, shows more of itself without having been resized."""
    t0 = time.perf_counter()
    p = guard.policy
    was, now = (obs.box_size, box_size) if obs.box_size and box_size else \
        ((obs.rect.width, obs.rect.height), (rect.width, rect.height))
    if abs(now[0] - was[0]) > p.resize_tolerance_px or abs(now[1] - was[1]) > p.resize_tolerance_px:
        return StageResult("stage4_pixels", Status.FAIL, "target resized since observation",
                           {"was": was, "now": now}, _ms(t0))
    if obs.box_size and box_size and (abs(rect.width - obs.rect.width) > p.resize_tolerance_px
                                      or abs(rect.height - obs.rect.height) > p.resize_tolerance_px):
        return StageResult("stage4_pixels", Status.SKIP, "a different part of the target is on screen now",
                           {"was": obs.rect, "now": rect}, _ms(t0))
    if not obs.clear or obs.dhash is None:
        return StageResult("stage4_pixels", Status.SKIP, "target was not visible at observation", ms=_ms(t0))
    if img is None or img_scale != obs.hash_scale:
        img = await capture(guard.sessions.root, rect, scale=obs.hash_scale)
    if img is None:
        return StageResult("stage4_pixels", Status.UNVERIFIABLE, "target not on screen", ms=_ms(t0))
    d = distance(obs.dhash, dhash(img))
    status = Status.PASS if d <= p.max_hash_distance else Status.FAIL
    return StageResult("stage4_pixels", status, "" if status is Status.PASS else f"pixels changed (dHash distance {d})",
                       {"distance": d}, _ms(t0))


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)
