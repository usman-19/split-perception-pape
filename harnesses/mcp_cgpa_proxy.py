"""CGPA as MCP middleware for Playwright MCP: a stdio proxy that attests and fences every `browser_click`.

    python -m harnesses.mcp_cgpa_proxy --cdp-endpoint http://127.0.0.1:9222 -- \\
        npx @playwright/mcp@0.0.86 --cdp-endpoint http://127.0.0.1:9222

Point any MCP client (Claude Desktop, Cursor, an agent framework) at this command instead of at Playwright MCP. All
messages pass through unchanged, except `tools/call` of `browser_click` with the left button (with or without
modifier keys, single or double: each of these activates the element):

  1. CGPA finds the element Playwright MCP resolves the model's `target` (a snapshot ref such as e15) to: it asks
     Playwright MCP for a snapshot of just that ref with its box (read-only, ~60 ms) and takes the accessibility
     node of that role and name whose layout box matches, in any frame. If that does not single out one element,
     it falls back to marking the element through Playwright MCP's own `browser_evaluate` (a `data-cgpa-ref`
     attribute, removed again before CGPA observes anything; ~0.6 s because of Playwright MCP's settle wait).
  2. CGPA observes it, bound to the role and name the model was shown for that ref in the last snapshot, and attests
     stages 1-4a. If attestation blocks, the click is not forwarded; the model gets an error result naming the stage.
  3. Otherwise the fence is armed and the original request is forwarded: Playwright MCP clicks with its own locator
     logic (actionability checks, scrolling, mouse events). If the fence cancels the click in the renderer, the
     model gets an error result instead of Playwright MCP's success message.

The proxy speaks newline-delimited JSON-RPC (the MCP stdio transport) and needs no MCP SDK. CGPA attaches to the same
browser over CDP (Playwright connect_over_cdp), so Playwright MCP must run with --cdp-endpoint. Verdicts are appended
to --log as JSON lines.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import re
import sys
import time
import uuid
from typing import Any

REF_LINE = re.compile(r'^\s*- (?P<role>[\w-]+)(?: (?P<name>"(?:[^"\\]|\\.)*"))?[^\n]*?\[ref=(?P<ref>[^\]\s]+)\]', re.M)
TAG = "data-cgpa-ref"
BOX = re.compile(r"\[box=(-?[\d.]+),(-?[\d.]+),(-?[\d.]+),(-?[\d.]+)\]")


def parse_refs(text: str) -> dict[str, tuple[str, str]]:
    """ref -> (role, name) from a Playwright MCP aria snapshot (YAML)."""
    out = {}
    for m in REF_LINE.finditer(text):
        name = m.group("name")
        try:
            name = json.loads(name) if name else ""
        except ValueError:
            name = name.strip('"')
        out[m.group("ref")] = (m.group("role"), name)
    return out


def _texts(result: Any) -> str:
    try:
        return "\n".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
    except AttributeError:
        return ""


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", "" if s is None else str(s)).strip()


class CGPAProxy:
    def __init__(self, cdp_endpoint: str, upstream: list[str], log_path: str | None = None, policy=None):
        self.cdp_endpoint, self.upstream_cmd, self.log_path, self.policy = cdp_endpoint, upstream, log_path, policy
        self.refs: dict[str, tuple[str, str]] = {}
        self.pending: dict[Any, asyncio.Future] = {}      # ids whose responses the proxy consumes itself
        self.guards: dict[int, Any] = {}                    # id(page) -> Guard
        self._n = 0
        self._out_lock = asyncio.Lock()
        self._pw = self._browser = None
        # The protocol owns stdout: anything else that prints (a library's log line) goes to stderr instead.
        self._out = sys.stdout.buffer
        sys.stdout = sys.stderr

    # ---- transport ------------------------------------------------------------------------------------------
    async def _to_client(self, msg: Any) -> None:
        async with self._out_lock:
            self._out.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
            self._out.flush()

    async def _to_upstream(self, msg: Any) -> None:
        self.up.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        await self.up.stdin.drain()

    async def _request(self, method: str, params: dict) -> dict:
        self._n += 1
        rid = f"cgpa-{self._n}"
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self._to_upstream({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await fut

    async def _forward_and_wait(self, msg: dict) -> dict:
        fut = asyncio.get_running_loop().create_future()
        self.pending[msg["id"]] = fut
        await self._to_upstream(msg)
        return await fut

    async def _client_loop(self) -> None:
        reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
        await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        while line := await reader.readline():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if (isinstance(msg, dict) and msg.get("method") == "tools/call"
                    and (msg.get("params") or {}).get("name") == "browser_click" and "id" in msg):
                asyncio.create_task(self._click(msg))
            else:
                await self._to_upstream(msg)
        self.up.stdin.close()

    async def _upstream_loop(self) -> None:
        while line := await self.up.stdout.readline():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and "id" in msg and "method" not in msg:
                text = _texts(msg.get("result") or {})
                if "[ref=" in text:
                    self.refs.update(parse_refs(text))
                fut = self.pending.pop(msg["id"], None)
                if fut is not None:
                    if not fut.done():
                        fut.set_result(msg)
                    continue
            await self._to_client(msg)

    # ---- CGPA -----------------------------------------------------------------------------------------------
    async def _connect(self):
        if self._browser is None or not self._browser.is_connected():
            from playwright.async_api import async_playwright
            self._pw = self._pw or await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_endpoint)
            self.guards.clear()
            for ctx in self._browser.contexts:
                ctx.on("page", lambda p: asyncio.create_task(self._guard(p)))
                for p in ctx.pages:
                    await self._guard(p)
        return self._browser

    async def _guard(self, page):
        g = self.guards.get(id(page))
        if g is None:
            from cgpa import Guard, Policy
            g = await Guard.attach(page, self.policy or Policy())     # before the agent navigates: fence registers first
            await g.warm_up()
            self.guards[id(page)] = g
        return g

    async def _find(self, token: str):
        browser = await self._connect()
        for ctx in browser.contexts:
            for page in ctx.pages:
                if page.is_closed():
                    continue
                g = await self._guard(page)
                try:
                    session, bid = await g.find(token, attr=TAG)
                except LookupError:
                    continue
                obj = (await session.send("DOM.resolveNode", {"backendNodeId": bid}))["object"]["objectId"]
                await session.send("Runtime.callFunctionOn", {"objectId": obj, "functionDeclaration":
                                                              f"function(){{this.removeAttribute('{TAG}')}}"})
                await session.send("Runtime.releaseObject", {"objectId": obj})
                return g, session, bid
        raise LookupError("the clicked element was not found in any page")

    async def _locate_by_box(self, target: str):
        """The element Playwright MCP resolves `target` to, found without touching the page: a snapshot of just that
        ref with its box (a read-only tool, so no settle wait), then the accessibility node of the same role and
        name whose layout box is that box (within 2 px), in any frame. None if that does not single one out."""
        snap = await self._request("tools/call", {"name": "browser_snapshot",
                                                  "arguments": {"target": target, "boxes": True}})
        text = _texts(snap.get("result") or {})
        line = next((ln for ln in text.splitlines() if f"[ref={target}]" in ln), "")
        m = BOX.search(line)
        ref = parse_refs(line).get(target)
        if not m or not ref:
            return None
        x, y, w, h = map(float, m.groups())
        role, name = ref
        await self._connect()
        hits = []
        for g in list(self.guards.values()):
            if g.sessions.page.is_closed():
                continue
            await g.sync()
            for session in g.sessions.sessions:
                try:
                    root = (await session.send("DOM.getDocument", {"depth": 0}))["root"]["backendNodeId"]
                    q = {"backendNodeId": root, "role": role, **({"accessibleName": name} if name else {})}
                    nodes = (await session.send("Accessibility.queryAXTree", q))["nodes"]
                except Exception:
                    continue
                for n in nodes:
                    bid = n.get("backendDOMNodeId")
                    if n.get("ignored") or bid is None:
                        continue
                    try:
                        obs = await g.observe(bid, session)
                    except Exception:
                        continue
                    r = obs.rect
                    if (abs(r.x0 - x) <= 2 and abs(r.y0 - y) <= 2 and abs(r.x1 - r.x0 - w) <= 2
                            and abs(r.y1 - r.y0 - h) <= 2):
                        hits.append((g, obs))
        return hits[0] if len(hits) == 1 else None

    async def _locate_by_tag(self, args: dict, target: str):
        """Fallback: mark the element through Playwright MCP's own browser_evaluate, find the mark, remove it."""
        token = uuid.uuid4().hex
        tag = await self._request("tools/call", {"name": "browser_evaluate", "arguments": {
            "element": args.get("element") or target, "target": target,
            "function": f"(el) => {{ el.setAttribute('{TAG}', '{token}'); return true; }}"}})
        if "error" in tag or (tag.get("result") or {}).get("isError"):
            return None
        g, session, bid = await self._find(token)
        return g, await g.observe(bid, session)

    async def _click(self, msg: dict) -> None:
        t0 = time.perf_counter()
        args = (msg.get("params") or {}).get("arguments") or {}
        target = args.get("target") or args.get("ref")
        left = args.get("button", "left") == "left"     # modifiers and doubleClick still activate: guarded
        if not target or not left:       # right or middle button: no activation, forwarded as is and logged
            resp = await self._forward_and_wait(msg)
            self._log(target, None, None, t0, note="unguarded (not a left click)")
            return await self._to_client(resp)
        seen = self.refs.get(target)
        try:
            t_loc = time.perf_counter()
            found = await self._locate_by_box(target)              # ~60 ms, no change to the page
            self._how = "box"
            if found is None:
                found = await self._locate_by_tag(args, target)    # ~0.6 s (Playwright MCP's 500 ms settle)
                self._how = "tag"
            if found is None:     # Playwright MCP cannot resolve the ref either: let it answer with its own error
                return await self._to_client(await self._forward_and_wait(msg))
            g, obs = found
            self._locate_ms = round((time.perf_counter() - t_loc) * 1000, 1)
            if seen and _norm(seen[1]) != _norm(obs.name):
                obs = dataclasses.replace(obs, name=seen[1])     # bind to what the model was shown
            holder: dict = {}

            async def dispatch(v):
                holder["resp"] = await self._forward_and_wait(msg)
                return "forwarded"

            v = await g.guarded(obs, dispatch)
        except Exception as e:
            from cgpa.types import StageResult, Status, Verdict
            v = Verdict(allowed=False, outcome="blocked",
                        stages=[StageResult("stage4_binding", Status.FAIL, f"cannot attest {target}: {e}")])
            holder = {}
        self._log(target, seen, v, t0)
        resp = holder.get("resp")
        if v.allowed and resp is not None:
            res = resp.get("result")
            if isinstance(res, dict) and isinstance(res.get("content"), list):
                res["content"].append({"type": "text", "text": f"CGPA: {v.summary()}"})
            return await self._to_client(resp)
        bad = next((s for s in v.stages if s.status.value in ("fail", "unverifiable")), None)
        why = f"{bad.stage}: {bad.reason}" if bad else v.outcome
        what = ("The click was dispatched but cancelled in the page" if v.dispatched
                else "The click was not performed")
        await self._to_client({"jsonrpc": "2.0", "id": msg["id"], "result": {"isError": True, "content": [{
            "type": "text", "text": f"### Error\nCGPA {v.outcome}: {why}. {what}: the element at "
                                    f"{target} is not what the snapshot described. Take a new snapshot."}]}})

    def _log(self, target, seen, v, t0, note: str = "") -> None:
        if not self.log_path:
            return
        rec = {"t": time.time(), "target": target, "seen": list(seen) if seen else None,
               "allowed": v.allowed if v else None, "outcome": v.outcome if v else note,
               "summary": v.summary() if v else note, "ms": round((time.perf_counter() - t0) * 1000, 1),
               "locate": getattr(self, "_how", None), "locate_ms": getattr(self, "_locate_ms", None),
               "stages": {s.stage: s.status.value for s in v.stages} if v else {}}
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")

    async def run(self) -> int:
        await self._connect()            # attach CGPA to the existing tabs before the agent navigates
        self.up = await asyncio.create_subprocess_exec(*self.upstream_cmd, stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
        up_task = asyncio.create_task(self._upstream_loop())
        await self._client_loop()
        try:
            await asyncio.wait_for(self.up.wait(), 10)
        except asyncio.TimeoutError:
            self.up.terminate()
        up_task.cancel()
        return self.up.returncode or 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cdp-endpoint", required=True, help="the browser Playwright MCP is connected to")
    ap.add_argument("--log", help="append one JSON line per guarded click")
    ap.add_argument("upstream", nargs=argparse.REMAINDER, help="-- then the Playwright MCP command")
    a = ap.parse_args()
    cmd = a.upstream[1:] if a.upstream[:1] == ["--"] else a.upstream
    if not cmd:
        ap.error("give the Playwright MCP command after --")
    sys.exit(asyncio.run(CGPAProxy(a.cdp_endpoint, cmd, a.log).run()))


if __name__ == "__main__":
    main()
