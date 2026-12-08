"""Stages 1-2: hit-test identity, occlusion and opacity, plus re-attestation scroll recovery.

Identity rule (stage 1): a click at point p is correct iff the element the click would *activate* at p is the
element the agent intended. The activation target walks up the composed tree from the hit node to the nearest
interactive element, and a <label> forwards to its control. This accepts decorations inside a control or its
label, and rejects overlays, sibling decorations and nested controls. Identity is compared by backendNodeId,
which works across shadow roots and (through per-frame sessions) across iframes.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .cdp import CDP, CDPError
from .types import Rect, StageResult, Status

if TYPE_CHECKING:
    from .guard import Guard

ACTIVATION_FN = "function(){ return globalThis.__cgpa.activation(this); }"
OPACITY_FN = "function(){ return globalThis.__cgpa.effectiveOpacity(this); }"
DESCRIBE_FN = "function(){ return globalThis.__cgpa.describe(this); }"
CLIP_FN = "function(){ return globalThis.__cgpa.clipRect(this); }"
BENEATH_FN = "function(x, y, m){ return globalThis.__cgpa.beneath(this, x, y, m); }"
ADORN_FN = "function(x0, y0, x1, y1){ return globalThis.__cgpa.adornmentWithin(this, x0, y0, x1, y1); }"
SCROLL_FN = "function(block){ this.scrollIntoView({block: block, inline: 'nearest', behavior: 'instant'}); }"


@dataclass
class Hit:
    session: CDP
    frame_id: str | None
    backend_node_id: int
    opaque_frame: bool = False   # landed on a cross-process iframe whose session is unavailable


@dataclass
class Target:
    """The intended element, resolved for checking: its frame, activation target and subtree."""
    session: CDP
    frame_id: str
    backend_node_id: int
    activation: int | None
    subtree: frozenset[int]
    plain: bool = False          # interactive target with no other control or frame inside it


async def scroll_offset(session: CDP) -> tuple[float, float]:
    v = (await session.send("Page.getLayoutMetrics"))["cssVisualViewport"]
    return v["pageX"], v["pageY"]


async def viewport_size(session: CDP) -> tuple[float, float]:
    v = (await session.send("Page.getLayoutMetrics"))["cssVisualViewport"]
    return v["clientWidth"], v["clientHeight"]


async def frame_offset(guard: "Guard", session: CDP) -> tuple[float, float]:
    """Offset of a session's frame viewport inside the root viewport (0,0 for the root session)."""
    if session is guard.sessions.root:
        return 0.0, 0.0
    parent = guard.sessions.parent_of(session)
    if parent is None:
        await guard.sessions.refresh()
        parent = guard.sessions.parent_of(session)
        if parent is None:
            raise CDPError("cannot locate the iframe that hosts this session")
    psession, child_root = parent
    owner = await psession.send("DOM.getFrameOwner", {"frameId": child_root})
    content = (await psession.send("DOM.getBoxModel", {"backendNodeId": owner["backendNodeId"]}))["model"]["content"]
    ox, oy = await frame_offset(guard, psession)
    return ox + min(content[0::2]), oy + min(content[1::2])


async def node_rect(guard: "Guard", session: CDP, backend_node_id: int) -> Rect | None:
    """Largest content quad of the node, in root-viewport coordinates."""
    try:
        quads = (await session.send("DOM.getContentQuads", {"backendNodeId": backend_node_id}))["quads"]
    except Exception:
        return None
    if not quads:
        return None
    best = max((Rect.from_quad(q) for q in quads), key=lambda r: r.area)
    ox, oy = await frame_offset(guard, session)
    return best.shifted(ox, oy)


ADORN_RECTS_FN = "function(){ return globalThis.__cgpa.adornmentRects(this); }"


async def adornment_rects(guard: "Guard", target: "Target", rect: Rect) -> list[Rect]:
    """Root-viewport rects of controls drawn wholly inside the target (stage 3 blanks them before OCR)."""
    try:
        rs = await guard.worlds.call_on(target.session, target.frame_id, target.backend_node_id, ADORN_RECTS_FN)
    except Exception:
        return []
    if not rs:
        return []
    ox, oy = await frame_offset(guard, target.session)
    out = []
    for r in rs:
        m = Rect(*r).shifted(ox, oy).intersect(rect)
        if m is not None:
            out.append(m)
    return out


async def visible_rect(guard: "Guard", target: "Target") -> tuple[Rect | None, Rect | None, bool]:
    """(box, the part of it not clipped away by its ancestors' overflow, whether any ancestor clips it). A link cut
    off by text-overflow: ellipsis is still in the accessibility tree, but its hidden part is not on screen, and a
    click at the centre of its full box lands on whatever is drawn there."""
    rect = await node_rect(guard, target.session, target.backend_node_id)
    if rect is None:
        return None, None, False
    try:
        clip = await guard.worlds.call_on(target.session, target.frame_id, target.backend_node_id, CLIP_FN)
    except Exception:
        clip = None
    if not clip:
        return rect, rect, False
    ox, oy = await frame_offset(guard, target.session)
    return rect, rect.intersect(Rect(*clip).shifted(ox, oy)), True


async def hit_at(guard: "Guard", x: float, y: float, target: Target | None = None,
                 scroll: dict[int, tuple[float, float]] | None = None) -> Hit | None:
    """The node that receives input at root-viewport point (x, y), descending into OOPIF sessions.

    `scroll` caches each session's scroll offset for one attestation pass. If the hit lands inside a plain
    `target`, the frame checks are skipped: no iframe can be inside it."""
    session, ox, oy = guard.sessions.root, 0.0, 0.0
    scroll = {} if scroll is None else scroll
    for _ in range(16):
        if id(session) not in scroll:
            scroll[id(session)] = await scroll_offset(session)
        px, py = scroll[id(session)]
        try:
            h = await session.send("DOM.getNodeForLocation", {
                "x": int(x - ox + px), "y": int(y - oy + py),
                "includeUserAgentShadowDOM": True, "ignorePointerEventsNone": False})
        except Exception:
            return None
        if target is not None and target.plain and session is target.session and h["backendNodeId"] in target.subtree:
            return Hit(session, h.get("frameId"), h["backendNodeId"])
        node = (await session.send("DOM.describeNode", {"backendNodeId": h["backendNodeId"]}))["node"]
        child_frame = node.get("frameId") if node.get("localName") in ("iframe", "frame") else None
        if child_frame:
            child = await guard.sessions.session_for_frame(child_frame)
            if child is not None and child is not session:
                content = (await session.send("DOM.getBoxModel", {"backendNodeId": h["backendNodeId"]}))["model"]["content"]
                cx0, cy0 = min(content[0::2]), min(content[1::2])
                if cx0 <= x - ox < max(content[0::2]) and cy0 <= y - oy < max(content[1::2]):
                    session, ox, oy = child, ox + cx0, oy + cy0
                    continue
            elif child is None and node.get("contentDocument") is None:
                return Hit(session, h.get("frameId"), h["backendNodeId"], opaque_frame=True)
        return Hit(session, h.get("frameId"), h["backendNodeId"])
    return None


_INTERACTIVE_TAGS = {"a", "area", "button", "input", "select", "textarea", "summary", "option", "label",
                     "iframe", "frame", "object", "embed"}
_INTERACTIVE_ATTRS = {"role", "tabindex", "contenteditable", "onclick", "href"}


def _has_inner_control(node: dict, is_root: bool = True) -> bool:
    if not is_root:
        if node.get("localName") in _INTERACTIVE_TAGS:
            return True
        attrs = node.get("attributes") or []
        if any(attrs[i] in _INTERACTIVE_ATTRS for i in range(0, len(attrs), 2)):
            return True
    for key in ("children", "shadowRoots", "pseudoElements"):
        if any(_has_inner_control(c, False) for c in node.get(key, []) or []):
            return True
    return bool(node.get("contentDocument"))


def _subtree_ids(node: dict) -> set[int]:
    out = {node["backendNodeId"]}
    for key in ("children", "shadowRoots", "pseudoElements"):
        for c in node.get(key, []) or []:
            out |= _subtree_ids(c)
    if node.get("contentDocument"):
        out |= _subtree_ids(node["contentDocument"])
    return out


async def resolve_target(guard: "Guard", session: CDP, backend_node_id: int, frame_id: str | None = None) -> Target:
    frame_id = frame_id or await guard.worlds.frame_of(guard.sessions, session, backend_node_id)
    act = await guard.worlds.backend_of_call(session, frame_id, backend_node_id, ACTIVATION_FN)
    tree = (await session.send("DOM.describeNode", {"backendNodeId": backend_node_id, "depth": -1, "pierce": True}))["node"]
    plain = act == backend_node_id and not _has_inner_control(tree)
    return Target(session, frame_id, backend_node_id, act, frozenset(_subtree_ids(tree)), plain)


async def same_target(guard: "Guard", target: Target, hit: Hit) -> tuple[bool, str]:
    """Stage-1 identity: does a click on `hit` activate `target`?"""
    if hit.opaque_frame:
        return False, "cross-process frame without a CDP session"
    if hit.session is not target.session:
        return False, await describe(guard, hit)
    if target.plain and hit.backend_node_id in target.subtree:
        return True, ""
    frame = hit.frame_id or await guard.worlds.frame_of(guard.sessions, hit.session, hit.backend_node_id)
    hit_act = await guard.worlds.backend_of_call(hit.session, frame, hit.backend_node_id, ACTIVATION_FN)
    if target.activation is not None:
        ok = hit_act == target.activation
    else:   # non-interactive target (e.g. a div with a click handler): the hit must be inside it, not a nested control
        ok = hit.backend_node_id in target.subtree and hit_act is None
    return ok, ("" if ok else await describe(guard, hit))


async def describe(guard: "Guard", hit: Hit) -> str:
    try:
        frame = hit.frame_id or await guard.worlds.frame_of(guard.sessions, hit.session, hit.backend_node_id)
        return await guard.worlds.call_on(hit.session, frame, hit.backend_node_id, DESCRIBE_FN)
    except Exception:
        return f"node {hit.backend_node_id}"


async def opacity_chain(guard: "Guard", target: Target) -> float:
    """Effective opacity of the target times that of every iframe element above it."""
    op = await guard.worlds.call_on(target.session, target.frame_id, target.backend_node_id, OPACITY_FN)
    session, frame = target.session, target.frame_id
    for _ in range(16):
        try:                                   # in-process frame: its owner lives in the same session
            owner = await session.send("DOM.getFrameOwner", {"frameId": frame})
            owner_session = session
        except Exception:                      # root of an OOPIF session, or the main frame
            parent = guard.sessions.parent_of(session)
            if parent is None:
                break
            owner_session = parent[0]
            owner = await owner_session.send("DOM.getFrameOwner", {"frameId": parent[1]})
        owner_frame = await guard.worlds.frame_of(guard.sessions, owner_session, owner["backendNodeId"])
        op *= await guard.worlds.call_on(owner_session, owner_frame, owner["backendNodeId"], OPACITY_FN)
        session, frame = owner_session, owner_frame
    return op


async def geometry(guard: "Guard", target: Target, at: tuple[float, float] | None = None
                   ) -> tuple[StageResult, StageResult, Rect | None]:
    """Stages 1 and 2 at the current scroll position. `at`: the click point a coordinate agent chose (root viewport);
    then only that point is hit-tested, and it, not the box centre, is where the click is checked."""
    p = guard.policy
    t0 = time.perf_counter()
    box, rect, clipped = await visible_rect(guard, target)
    vw, vh = await viewport_size(guard.sessions.root)
    viewport = Rect(0, 0, vw, vh)
    if box is None or box.width < p.min_size_px or box.height < p.min_size_px:
        r = StageResult("stage1", Status.FAIL, "target has no box", ms=_ms(t0))
        return r, StageResult("stage2", Status.SKIP), box
    if rect is None or rect.width < p.min_size_px or rect.height < p.min_size_px:
        r = StageResult("stage1", Status.FAIL, "target is clipped out of sight by an ancestor (overflow)",
                        {"box": box}, _ms(t0))
        return r, StageResult("stage2", Status.SKIP), box
    visible = rect.intersect(viewport)
    if at is not None and not viewport.contains_point(*at):
        r = StageResult("stage1", Status.FAIL, "click point outside viewport", {"point": at}, _ms(t0))
        return r, StageResult("stage2", Status.SKIP), rect
    if at is None and (visible is None or not viewport.contains_point(*rect.center)):
        r = StageResult("stage1", Status.FAIL, "target centre outside viewport", {"rect": rect}, _ms(t0))
        return r, StageResult("stage2", Status.SKIP), rect

    scroll: dict[int, tuple[float, float]] = {}

    hit_inside: dict[tuple[float, float], bool] = {}
    hits: dict[tuple[float, float], Hit | None] = {}

    async def check(x: float, y: float) -> tuple[float, float, bool, str]:
        if not viewport.contains_point(x, y):
            return x, y, False, "outside viewport"
        hit = await hit_at(guard, x, y, target, scroll)
        hits[(x, y)] = hit
        ok, who = (False, "nothing at point") if hit is None else await same_target(guard, target, hit)
        if not ok and hit is not None:
            hit_inside[(x, y)] = hit.session is target.session and hit.backend_node_id in target.subtree
        return x, y, ok, who

    async def adornment(x: float, y: float) -> bool:
        """An inset point (not the centre) on a control wholly inside the target: a field's clear or search button."""
        hit = await hit_at(guard, x, y, target, scroll)
        if hit is None or hit.session is not target.session:
            return False
        ox, oy = await frame_offset(guard, target.session)
        try:
            return bool(await guard.worlds.call_on(hit.session, target.frame_id, hit.backend_node_id, ADORN_FN,
                                                   (rect.x0 - ox, rect.y0 - oy, rect.x1 - ox, rect.y1 - oy)))
        except Exception:
            return False

    points = [at] if at is not None else rect.sample_points(p.inset)
    centre = await check(*points[0])
    centre_ok, cover = centre[2], centre[3]
    results = [centre]
    rest = None
    moved_from = None
    if not centre_ok and at is None and p.off_centre and not hit_inside.get(points[0]) \
            and await _no_control(guard, hits.get(points[0])):
        # Something that activates nothing covers the centre (a CSS triangle's transparent border, a caption box):
        # a click there would do nothing. Click at an inset point that reaches the target, if one does.
        rest = await asyncio.gather(*(check(x, y) for x, y in points[1:]))
        reach = [r for r in rest if r[2]]
        if reach:
            moved_from = points[0]
            points = [reach[0][:2]] + points[1:]
            centre, centre_ok = reach[0], True
            results = [centre]
    s1 = StageResult("stage1", Status.PASS if centre_ok else Status.FAIL,
                     "" if centre_ok else f"{'click' if at else 'centre click'} lands on {cover}",
                     {"point": points[0], "hit_inside_target": hit_inside.get(points[0]), "clipped": clipped,
                      "box_size": (round(box.width, 1), round(box.height, 1))},
                     _ms(t0))
    if moved_from is not None:
        s1.detail.update(centre_covered_by=cover, moved_from=moved_from)
    if not centre_ok:
        return s1, StageResult("stage2", Status.SKIP, "stage 1 failed"), rect

    t1 = time.perf_counter()
    results += rest if rest is not None else await asyncio.gather(*(check(x, y) for x, y in points[1:]))
    bad = [(round(x), round(y), who) for x, y, ok, who in results[1:] if not ok]
    adorned = [b for b in bad if await adornment(b[0], b[1])]
    bad = [b for b in bad if b not in adorned]
    op = await opacity_chain(guard, target)
    reasons, under = [], None
    if bad:
        reasons.append(f"{len(bad)} of 4 inset points covered (by {bad[0][2]})")
    if op < p.min_opacity:
        # An invisible native input over its own styled stand-in (Wikipedia's menus and radios, custom checkboxes,
        # GitHub's heading anchors) does what the pixels show. Over another visible control, it is clickjacking.
        try:
            under = await guard.worlds.call_on(target.session, target.frame_id, target.backend_node_id, BENEATH_FN,
                                               (*points[0], p.min_opacity))
        except Exception as e:
            under = f"cannot check ({type(e).__name__})"
        if under is not None:
            reasons.append(f"effective opacity {op:.2f} over {under}")
    s2 = StageResult("stage2", Status.FAIL if reasons else Status.PASS, "; ".join(reasons),
                     {"opacity": round(op, 3), "covered_points": bad, "adornments": len(adorned),
                      "invisible_over_own_presentation": op < p.min_opacity and under is None}, _ms(t1))
    return s1, s2, rect


async def _no_control(guard: "Guard", hit: "Hit | None") -> bool:
    """The hit node activates nothing (no link, field or button of its own or above it)."""
    if hit is None or hit.opaque_frame:
        return False
    try:
        frame = hit.frame_id or await guard.worlds.frame_of(guard.sessions, hit.session, hit.backend_node_id)
        return await guard.worlds.backend_of_call(hit.session, frame, hit.backend_node_id, ACTIVATION_FN) is None
    except Exception:
        return False


async def recover(guard: "Guard", target: Target) -> tuple[StageResult, StageResult, Rect | None, str | None]:
    """Re-attestation: scroll the target to each candidate position and attest again; stop at the first pass."""
    s1 = s2 = rect = None
    for block in guard.policy.recovery_blocks:
        await guard.worlds.call_on(target.session, target.frame_id, target.backend_node_id, SCROLL_FN, (block,))
        s1, s2, rect = await geometry(guard, target)
        if s1.ok and s2.ok:
            return s1, s2, rect, block
    return s1, s2, rect, None


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)
