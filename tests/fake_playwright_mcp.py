"""A stand-in for Playwright MCP, for testing the CGPA proxy without Node: a stdio JSON-RPC server with
browser_snapshot, browser_evaluate and browser_click, on the page of a browser reached over CDP.

    python tests/fake_playwright_mcp.py --cdp-endpoint http://127.0.0.1:9222

It answers MCP's initialize and tools/list too, so the official `mcp` client SDK can drive it. Refs are element ids
(or data-testid). The snapshot lists every button as `- button "<accessible name>" [ref=<id>]`; a targeted
`browser_snapshot` with `boxes` returns the element's line with its box, as Playwright MCP does (FAKE_MCP_BOXES=0
turns that off, to test the proxy's fallback). browser_click clicks with Playwright's locator (as Playwright MCP
does), so the click is the upstream's own dispatch.
"""
import argparse
import asyncio
import json
import os
import sys

from playwright.async_api import async_playwright

BOXES = os.environ.get("FAKE_MCP_BOXES", "1") == "1"   # 0: like a server without targeted box snapshots
SNAPSHOT_JS = """() => [...document.querySelectorAll('button[id], button[data-testid]')].map(b =>
  `- button ${JSON.stringify(b.getAttribute('aria-label') || b.textContent.trim())} [ref=${b.id || b.dataset.testid}]`
).join('\\n')"""
TOOLS = [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": list(p)}}
         for n, d, p in [
             ("browser_navigate", "Navigate to a URL", {"url": {"type": "string"}}),
             ("browser_snapshot", "Capture an accessibility snapshot of the current page", {}),
             ("browser_click", "Perform click on a web page", {"element": {"type": "string"},
                                                                "target": {"type": "string"}}),
             ("browser_evaluate", "Evaluate a JavaScript expression on an element",
              {"function": {"type": "string"}, "target": {"type": "string"}})]]


def sel(ref: str) -> str:
    return f'[id="{ref}"], [data-testid="{ref}"]'



async def main(cdp: str) -> None:
    pw = await async_playwright().start()
    browser = await pw.chromium.connect_over_cdp(cdp)
    page = browser.contexts[0].pages[0]
    reader = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)

    def reply(rid, text, error=False):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": text}], "isError": error}}) + "\n")
        sys.stdout.flush()

    def result(rid, res):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
        sys.stdout.flush()

    while line := await reader.readline():
        msg = json.loads(line)
        if msg.get("method") == "initialize":
            result(msg["id"], {"protocolVersion": msg["params"].get("protocolVersion", "2025-06-18"),
                               "capabilities": {"tools": {}}, "serverInfo": {"name": "fake-playwright-mcp",
                                                                             "version": "0"}})
            continue
        if msg.get("method") == "tools/list":
            result(msg["id"], {"tools": TOOLS})
            continue
        if msg.get("method") != "tools/call":
            if "id" in msg:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}) + "\n")
                sys.stdout.flush()
            continue
        name, args = msg["params"]["name"], msg["params"].get("arguments") or {}
        try:
            if name == "browser_snapshot" and args.get("target") and args.get("boxes") and BOXES:
                loc = page.locator(sel(args["target"]))
                b = await loc.bounding_box()
                label = await loc.evaluate("b => b.getAttribute('aria-label') || b.textContent.trim()")
                reply(msg["id"], f"### Snapshot\n```yaml\n- button {json.dumps(label)} [ref={args['target']}] "
                                 f"[box={round(b['x'])},{round(b['y'])},{round(b['width'])},{round(b['height'])}]\n```")
            elif name == "browser_snapshot":
                reply(msg["id"], "### Snapshot\n```yaml\n" + await page.evaluate(SNAPSHOT_JS) + "\n```")
            elif name == "browser_navigate":
                await page.goto(args["url"])
                reply(msg["id"], f"### Page\n- Page URL: {page.url}")
            elif name == "browser_evaluate":
                loc = page.locator(sel(args["target"]))
                reply(msg["id"], json.dumps(await loc.evaluate(f"({args['function']})")))
            elif name == "browser_click":
                loc = page.locator(sel(args["target"]))
                if args.get("doubleClick"):
                    await loc.dblclick(timeout=3000, modifiers=args.get("modifiers") or [])
                else:
                    await loc.click(timeout=3000, modifiers=args.get("modifiers") or [])
                reply(msg["id"], "### Ran Playwright code\nclicked")
            else:
                reply(msg["id"], f"unknown tool {name}", True)
        except Exception as e:
            reply(msg["id"], f"### Error\n{type(e).__name__}: {e}", True)
    await browser.close()
    await pw.stop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp-endpoint", required=True)
    asyncio.run(main(ap.parse_args().cdp_endpoint))
