"""CDP plumbing: session routing across out-of-process iframes, and CGPA's isolated worlds.

Every DOM-facing JavaScript call runs in the "cgpa" isolated world, never the page's main world, so a page
cannot lie to CGPA by overriding built-ins (Element.prototype.matches, getComputedStyle, ...).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol

WORLD_NAME = "cgpa"
FENCE_BINDING = "__cgpaFence"
WORLD_JS = (Path(__file__).parent / "js" / "world.js").read_text(encoding="utf-8")
OBJECT_GROUP = "cgpa"


class CDP(Protocol):
    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...


class CDPError(RuntimeError):
    pass


def _frame_ids(tree: dict) -> list[str]:
    out = [tree["frame"]["id"]]
    for child in tree.get("childFrames", []) or []:
        out += _frame_ids(child)
    return out


class FrameSessions:
    """Knows which CDP session owns each frame.

    The root session owns the main frame and every in-process iframe. Each out-of-process iframe (OOPIF, a
    cross-site iframe under site isolation) has its own session, whose coordinates are relative to that frame.
    Subclasses implement `_discover` to find OOPIF sessions.
    """

    def __init__(self, root: CDP):
        self.root = root
        self._sessions: list[CDP] = [root]
        self._by_frame: dict[str, CDP] = {}
        self._parent: dict[int, tuple[CDP, str]] = {}   # id(child session) -> (parent session, child root frame id)

    @property
    def sessions(self) -> list[CDP]:
        return list(self._sessions)

    async def _discover(self) -> list[CDP]:
        return []

    async def refresh(self) -> None:
        for s in await self._discover():
            if all(s is not t for t in self._sessions):
                self._sessions.append(s)
        self._by_frame.clear()
        roots: dict[int, str] = {}
        for s in self._sessions:
            try:
                tree = (await s.send("Page.getFrameTree"))["frameTree"]
            except Exception:
                continue
            roots[id(s)] = tree["frame"]["id"]
            for fid in _frame_ids(tree):
                self._by_frame.setdefault(fid, s)
        # Parent of each OOPIF session: the session in which DOM.getFrameOwner(child root frame) succeeds.
        self._parent.clear()
        for s in self._sessions:
            if s is self.root or id(s) not in roots:
                continue
            for p in self._sessions:
                if p is s:
                    continue
                try:
                    await p.send("DOM.getFrameOwner", {"frameId": roots[id(s)]})
                except Exception:
                    continue
                self._parent[id(s)] = (p, roots[id(s)])
                break

    async def session_for_frame(self, frame_id: str) -> CDP | None:
        if frame_id not in self._by_frame:
            await self.refresh()
        return self._by_frame.get(frame_id)

    def frames_of(self, session: CDP) -> list[str]:
        return [f for f, s in self._by_frame.items() if s is session]

    def parent_of(self, session: CDP) -> tuple[CDP, str] | None:
        return self._parent.get(id(session))


class PlaywrightSessions(FrameSessions):
    """FrameSessions for a Playwright Chromium page."""

    def __init__(self, page: Any, root: CDP):
        super().__init__(root)
        self.page = page
        self._tried: dict[int, CDP | None] = {}

    @classmethod
    async def create(cls, page: Any) -> "PlaywrightSessions":
        return cls(page, await page.context.new_cdp_session(page))

    async def _discover(self) -> list[CDP]:
        found = []
        for f in self.page.frames[1:]:
            key = id(f)
            if key not in self._tried:
                try:
                    self._tried[key] = await self.page.context.new_cdp_session(f)
                except Exception:      # in-process frame: owned by an ancestor's session
                    self._tried[key] = None
            if self._tried[key] is not None:
                found.append(self._tried[key])
        return found


class Worlds:
    """CGPA's isolated world in each frame: created once, script evaluated once, recreated after navigation."""

    def __init__(self) -> None:
        self._ctx: dict[tuple[int, str], int] = {}
        self._bound: set[int] = set()
        self.fence_stream: list[dict] = []

    async def install(self, session: CDP) -> None:
        """Run the world script at the start of every future document in this session's frames."""
        await session.send("Page.enable")
        await session.send("DOM.enable")
        await self._bind(session)
        params = {"source": WORLD_JS, "worldName": WORLD_NAME}
        try:
            await session.send("Page.addScriptToEvaluateOnNewDocument", {**params, "runImmediately": True})
        except Exception:
            await session.send("Page.addScriptToEvaluateOnNewDocument", params)

    async def _bind(self, session: CDP) -> None:
        """Fence decisions stream out through a binding exposed only to CGPA's world (see world.js `report`)."""
        if id(session) in self._bound or not hasattr(session, "on"):
            return
        await session.send("Runtime.enable")
        await session.send("Runtime.addBinding", {"name": FENCE_BINDING, "executionContextName": WORLD_NAME})
        session.on("Runtime.bindingCalled", self._on_binding)
        self._bound.add(id(session))

    def _on_binding(self, ev: dict) -> None:
        if ev.get("name") != FENCE_BINDING:
            return
        try:
            entry = json.loads(ev.get("payload") or "{}")
        except ValueError:
            return
        if isinstance(entry, dict):
            self.fence_stream.append(entry)

    async def context(self, session: CDP, frame_id: str) -> int:
        key = (id(session), frame_id)
        if key not in self._ctx:
            ctx = (await session.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": WORLD_NAME}))[
                "executionContextId"]
            await session.send("Runtime.evaluate", {"expression": WORLD_JS, "contextId": ctx})
            self._ctx[key] = ctx
        return self._ctx[key]

    def forget(self, session: CDP, frame_id: str) -> None:
        self._ctx.pop((id(session), frame_id), None)

    async def _retry(self, session: CDP, frame_id: str, op):
        try:
            return await op(await self.context(session, frame_id))
        except Exception as e:
            if "context" not in str(e).lower() and "Cannot find" not in str(e):
                raise
            self.forget(session, frame_id)
            return await op(await self.context(session, frame_id))

    async def call_on(self, session: CDP, frame_id: str, backend_node_id: int, fn: str,
                      args: tuple = (), by_value: bool = True) -> Any:
        """Call fn with `this` = the node, inside CGPA's world. Returns the value, or a remote object."""
        async def op(ctx: int):
            obj = (await session.send("DOM.resolveNode", {"backendNodeId": backend_node_id,
                                                          "executionContextId": ctx, "objectGroup": OBJECT_GROUP}))
            r = await session.send("Runtime.callFunctionOn", {
                "objectId": obj["object"]["objectId"], "functionDeclaration": fn,
                "arguments": [{"value": a} for a in args], "returnByValue": by_value, "objectGroup": OBJECT_GROUP})
            if "exceptionDetails" in r:
                raise CDPError(r["exceptionDetails"].get("exception", {}).get("description", "JS error"))
            return r["result"].get("value") if by_value else r["result"]
        return await self._retry(session, frame_id, op)

    async def evaluate(self, session: CDP, frame_id: str, expression: str) -> Any:
        async def op(ctx: int):
            r = await session.send("Runtime.evaluate", {"expression": expression, "contextId": ctx,
                                                        "returnByValue": True})
            if "exceptionDetails" in r:
                raise CDPError(r["exceptionDetails"].get("exception", {}).get("description", "JS error"))
            return r["result"].get("value")
        return await self._retry(session, frame_id, op)

    async def backend_of_call(self, session: CDP, frame_id: str, backend_node_id: int, fn: str) -> int | None:
        """Call fn (which returns a node or null) and give back that node's backendNodeId."""
        r = await self.call_on(session, frame_id, backend_node_id, fn, by_value=False)
        if r.get("subtype") == "null" or "objectId" not in r:
            return None
        return (await session.send("DOM.describeNode", {"objectId": r["objectId"]}))["node"]["backendNodeId"]

    async def backend_of_call_args(self, session: CDP, frame_id: str, backend_node_id: int, fn: str,
                                   args: tuple) -> int | None:
        r = await self.call_on(session, frame_id, backend_node_id, fn, args, by_value=False)
        if r.get("subtype") == "null" or "objectId" not in r:
            return None
        return (await session.send("DOM.describeNode", {"objectId": r["objectId"]}))["node"]["backendNodeId"]

    async def frame_of(self, sessions: FrameSessions, session: CDP, backend_node_id: int) -> str:
        """The frame whose document owns the node (checked in each frame's own world)."""
        if not sessions.frames_of(session):
            await sessions.refresh()
        for fid in sessions.frames_of(session):
            try:
                if await self.call_on(session, fid, backend_node_id, "function(){const e = this.nodeType === undefined && this.element ? this.element : this; return e.ownerDocument === document}"):
                    return fid
            except Exception:
                continue
        raise CDPError(f"no frame owns node {backend_node_id}")

    @staticmethod
    async def release(session: CDP) -> None:
        try:
            await session.send("Runtime.releaseObjectGroup", {"objectGroup": OBJECT_GROUP})
        except Exception:
            pass
