"""The keyboard path (Step 4, a3): Enter and Space activate controls without any click, so they get the click's checks.

From the focused element, `attest_key` finds what the key would activate: the focused control itself, or, for Enter
in a form field, the form's default button (implicit submission sends the first submit button in tree order, which
need not be the one drawn first or named in the task). That control is attested like a click on it (stages 1-4a). Enter in
a field of a form with several submit buttons is refused as ambiguous: the agent should click the button it means.
Keys that activate nothing (typing, Enter in a textarea or a lone field without a form) pass.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from .types import StageResult, Status, Verdict

if TYPE_CHECKING:
    from .guard import Guard

INFO_FN = ("function(k){ const r = globalThis.__cgpa.keyTarget(k);"
           " return {how: r.how, ambiguous: r.ambiguous || null, has: !!r.node}; }")
NODE_FN = "function(k){ return globalThis.__cgpa.keyTarget(k).node; }"


async def attest_key(guard: "Guard", key: str) -> Verdict:
    return (await _attest_key(guard, key))[0]


async def _attest_key(guard: "Guard", key: str):
    """(verdict, observation of the control the key activates, or None)."""
    t0 = time.perf_counter()
    v = Verdict(allowed=False)
    if not guard.policy.guard_keys:
        v.stages.append(StageResult("stage4_key", Status.SKIP, "disabled"))
        v.allowed, v.outcome = True, "attested"
        return v, None
    await guard.sync()
    root = guard.sessions.root
    kids = (await root.send("DOM.getDocument", {"depth": 1}))["root"].get("children", [])
    doc = next(c["backendNodeId"] for c in kids if c.get("nodeType") == 1)     # <html>: `this` for the calls
    frame = await guard.worlds.frame_of(guard.sessions, root, doc)
    info = await guard.worlds.call_on(root, frame, doc, INFO_FN, (key,))
    detail = {"key": key, "how": info["how"]}
    if info["how"] == "frame":
        v.stages.append(StageResult("stage4_key", Status.UNVERIFIABLE, "focus is inside a frame", detail, _ms(t0)))
        v.allowed = guard.policy.unverifiable == "allow"
        v.outcome = "attested" if v.allowed else "blocked"
        return v, None
    if info["ambiguous"]:
        names = info["ambiguous"]
        v.stages.append(StageResult(
            "stage4_key", Status.FAIL,
            f"{key} here submits the form's first submit button {names[0]!r}, and the form has {len(names)} "
            f"({', '.join(map(repr, names))}): click the one you mean", {**detail, "buttons": names}, _ms(t0)))
        v.outcome = "blocked"
        return v, None
    if not info["has"]:
        v.stages.append(StageResult("stage4_key", Status.PASS, "", {**detail, "activates": None}, _ms(t0)))
        v.allowed, v.outcome = True, "attested"
        return v, None
    node = await guard.worlds.backend_of_call_args(root, frame, doc, NODE_FN, (key,))
    obs = await guard.observe(node, root)
    v, _ = await guard.attest(obs)
    v.stages.insert(0, StageResult("stage4_key", Status.PASS, "", {**detail, "activates": f"{obs.role} {obs.name!r}"},
                                   _ms(t0)))
    return v, obs


KEYS = {"Enter": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
        " ": {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "text": " "}}


async def press(guard: "Guard", key: str) -> Verdict:
    """Attest `key`, then send it over CDP (keyDown with its text, keyUp). When the key activates a control, the
    fence is armed on it, as for a click: a control slid in between attestation and the key is cancelled."""
    v, obs = await _attest_key(guard, key)
    if not v.allowed:
        return v
    k = KEYS.get(key, {"key": key})
    root = guard.sessions.root

    async def send(_v: Verdict) -> None:
        await root.send("Input.dispatchKeyEvent", {"type": "keyDown", **k})
        await root.send("Input.dispatchKeyEvent", {"type": "keyUp", **{a: b for a, b in k.items() if a != "text"}})

    if obs is None:
        await send(v)
        v.dispatched, v.outcome = True, "pressed"
        return v
    v = await guard._fenced(obs, v, send)
    if v.allowed:
        v.outcome = "pressed"
    return v


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)
