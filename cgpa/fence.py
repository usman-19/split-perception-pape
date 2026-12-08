"""Stage 4b: the dispatch fence.

Re-verifying just before dispatch still leaves a window between the last check and the event. The fence closes
it inside the renderer: a capture-phase listener in CGPA's isolated world, registered at document start, checks
the real target of every trusted pointer or input event while armed and cancels it if it is not the attested
element. Frames other than the target's are armed with no expected target, so any event there is cancelled.
"""
from __future__ import annotations

import asyncio
import itertools
import time
from typing import TYPE_CHECKING

from .types import Observation

if TYPE_CHECKING:
    from .guard import Guard

ARM_FN = "function(ttl, kind, id){ globalThis.__cgpa.arm(this, ttl, kind, id); }"
_ARM_IDS = itertools.count(1)


async def arm(guard: "Guard", obs: Observation, kind: str) -> int:
    """Arm every frame: the target's frame expects the attested node, all others expect nothing. Returns the arm id
    that tags this dispatch's fence decisions."""
    ttl = guard.policy.fence_ttl_ms
    arm_id = next(_ARM_IDS)
    for session in guard.sessions.sessions:
        for fid in guard.sessions.frames_of(session):
            try:
                if session is obs.session and fid == obs.frame_id:
                    await guard.worlds.call_on(session, fid, obs.backend_node_id, ARM_FN, (ttl, kind, arm_id))
                else:
                    await guard.worlds.evaluate(session, fid, f"globalThis.__cgpa.arm(null, {ttl}, {kind!r}, {arm_id})")
            except Exception:
                continue
    return arm_id


async def keep_armed(guard: "Guard", arm_id: int) -> None:
    """While the harness's dispatch runs, push the fence's deadline forward in every frame: a harness that waits
    (Playwright's actionability checks wait for a stable box, Step 4 a4) must not outlive a fixed-lifetime fence.
    Cancelled when the dispatch returns; the TTL then bounds only a fence whose disarm never comes."""
    ttl = guard.policy.fence_ttl_ms
    while True:
        await asyncio.sleep(ttl / 3000)
        for session in guard.sessions.sessions:
            for fid in guard.sessions.frames_of(session):
                try:
                    await guard.worlds.evaluate(session, fid, f"globalThis.__cgpa.extend({arm_id}, {ttl})")
                except Exception:
                    continue


def _streamed(guard: "Guard", arm_id: int) -> list[dict]:
    return [e for e in guard.worlds.fence_stream if e.get("arm") == arm_id]


async def settle(guard: "Guard", arm_id: int, confirm: str, timeout_s: float = 0.3) -> None:
    """Wait (briefly) until the fence has reported the confirming event, or any cancelled event."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        got = _streamed(guard, arm_id)
        if any(not e["ok"] for e in got) or any(e["type"] == confirm for e in got):
            return
        await asyncio.sleep(0.01)


async def disarm(guard: "Guard", arm_id: int) -> list[dict]:
    """Disarm every frame; return the fence log for this dispatch (one entry per trusted event seen while armed).
    Decisions streamed through the binding are kept even if the page navigated away; in-page logs fill any gap."""
    log = {(e.get("world"), e.get("seq")): e for e in _streamed(guard, arm_id)}
    for session in guard.sessions.sessions:
        for fid in guard.sessions.frames_of(session):
            try:
                entries = await guard.worlds.evaluate(session, fid, "globalThis.__cgpa.disarm()")
            except Exception:
                continue
            for e in entries or []:
                if e.get("arm") == arm_id:
                    log.setdefault((e.get("world"), e.get("seq")), {**e, "frame": fid})
    guard.worlds.fence_stream[:] = [e for e in guard.worlds.fence_stream if e.get("arm") != arm_id]
    return sorted(log.values(), key=lambda e: e.get("seq", 0))
