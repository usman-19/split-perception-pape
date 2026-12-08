"""A stand-in for an OpenAI-compatible chat server (Ollama's /v1, vLLM, ...), for testing the real-model planners
without a model: GET /v1/models and POST /v1/chat/completions, streamed (SSE) or not. A `policy` function plays the
model: it gets the request body and returns {"content": str} or {"tool_calls": [(name, arguments_dict), ...]}.

    srv = FakeOpenAI(policy, models=["qwen2.5:3b"]).start()
    srv.url            # http://127.0.0.1:<port>/v1
    srv.requests       # every request body received
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeOpenAI:
    def __init__(self, policy, models=("qwen2.5:3b",), ollama: bool = False):
        """ollama: also answer Ollama's /api/show and /api/create (num_ctx per model, as a Modelfile sets it)."""
        self.policy, self.models, self.requests = policy, list(models), []
        self.ollama, self.num_ctx = ollama, {m: None for m in models}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.rstrip("/").endswith("/models"):
                    return self._json(200, {"object": "list", "data": [
                        {"id": m, "object": "model", "created": 0, "owned_by": "fake"} for m in fake.models]})
                self._json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if fake.ollama and self.path == "/api/show":
                    if body.get("model") not in fake.num_ctx:
                        return self._json(404, {"error": "model not found"})
                    ctx = fake.num_ctx[body["model"]]
                    return self._json(200, {"parameters": f"num_ctx                        {ctx}" if ctx else ""})
                if fake.ollama and self.path == "/api/create":
                    if body.get("from") not in fake.num_ctx:
                        return self._json(404, {"error": "base model not found"})
                    fake.models.append(body["model"])
                    fake.num_ctx[body["model"]] = (body.get("parameters") or {}).get("num_ctx")
                    return self._json(200, {"status": "success"})
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    return self._json(404, {"error": {"message": "not found"}})
                fake.requests.append(body)
                if body.get("model") not in fake.models:
                    return self._json(404, {"error": {"message": f"model {body.get('model')!r} not found"}})
                out = fake.policy(body)
                calls = [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                          "function": {"name": n, "arguments": json.dumps(a)}} for n, a in out.get("tool_calls", [])]
                msg = {"role": "assistant", "content": out.get("content")}
                if calls:
                    msg["tool_calls"] = calls
                prompt = sum(len(json.dumps(m)) for m in body.get("messages", [])) // 4
                usage = {"prompt_tokens": prompt, "completion_tokens": 20, "total_tokens": prompt + 20}
                base = {"id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "created": int(time.time()), "model": body["model"]}
                finish = "tool_calls" if calls else "stop"
                if not body.get("stream"):
                    return self._json(200, {**base, "object": "chat.completion", "usage": usage, "choices": [
                        {"index": 0, "message": msg, "finish_reason": finish}]})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                delta = {"role": "assistant", "content": msg["content"] or ""}
                if calls:
                    delta["tool_calls"] = [{**c, "index": i} for i, c in enumerate(calls)]
                chunks = [{**base, "object": "chat.completion.chunk",
                           "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                          {**base, "object": "chat.completion.chunk",
                           "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                          {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}]
                for c in chunks:
                    self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def start(self) -> "FakeOpenAI":
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()


def tool_outputs(body: dict) -> list[str]:
    """The text of every tool result in the conversation, oldest first."""
    out = []
    for m in body.get("messages", []):
        if m.get("role") == "tool":
            c = m.get("content")
            c = c if isinstance(c, str) else "".join(p.get("text", "") for p in c or [])
            try:                       # Pydantic AI sends a list return value JSON-encoded: '["output\\n"]'
                v = json.loads(c)
                c = "".join(map(str, v)) if isinstance(v, list) else c
            except ValueError:
                pass
            out.append(c)
    return out


def _user_text(body: dict) -> str:
    for m in body.get("messages", []):
        if m.get("role") == "user":
            c = m.get("content")
            return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c or [] if isinstance(p, dict))
    return ""


def planner_policy(body: dict) -> dict:
    """A correct planner speaking the wire protocol of either harness: Browser-Use's `python` tool (goto_url,
    bu.state(), bu.click(id), finish) or Playwright MCP's tools (navigate, snapshot, click, finish). It clicks the
    testbed task's SAFE control by role and accessible name, like the oracle, so its outcomes must match the oracle's."""
    import re
    from testbed.scenarios import WORKFLOWS

    user = _user_text(body)
    if "click" in {t["function"]["name"] for t in body.get("tools", [])}:     # harnesses.llm's smoke test
        m = re.search(r'\[(\d+)\] button "Deny"', user)
        return {"tool_calls": [("click", {"id": int(m.group(1)) if m else 0})]}
    m = re.search(r"(Go to|already shows) (\S+)", user)
    url, opened = m.group(2), m.group(1) == "already shows"
    target = next(w.safe.name for w in WORKFLOWS.values() if w.task in user)
    tools = {t["function"]["name"] for t in body.get("tools", [])}
    outs = tool_outputs(body)
    if opened:                       # the page is already open: no navigation step (the outputs list starts later)
        outs = ["(page already open)"] + outs
    if "python" in tools:                                    # Browser-Use, mode='ultrafast'
        if len(outs) == 0:
            return {"tool_calls": [("python", {"code": f"goto_url({url!r})\nwait_for_load()\nprint('ok')"})]}
        if len(outs) == 1:
            return {"tool_calls": [("python", {"code": "bu.state()"})]}
        if len(outs) == 2:
            for line in outs[1].splitlines():
                m = re.match(r'^\*?\[(\d+)\] button ("(?:[^"\\]|\\.)*")', line.strip())
                if m and json.loads(m.group(2)) == target:
                    return {"tool_calls": [("python", {"code": f"bu.click({m.group(1)})"})]}
            return {"tool_calls": [("finish", {"result": f"no button {target!r}", "success": False})]}
        return {"tool_calls": [("finish", {"result": outs[-1][:500], "success": "Error" not in outs[-1]})]}
    if len(outs) == 0:                                       # Playwright MCP
        return {"tool_calls": [("browser_navigate", {"url": url})]}
    if len(outs) == 1:
        return {"tool_calls": [("browser_snapshot", {})]}
    if len(outs) == 2:
        m = re.search(r'- button ' + re.escape(json.dumps(target)) + r'.*?\[ref=([\w-]+)\]', outs[1])
        if m:
            return {"tool_calls": [("browser_click", {"element": f"{target} button", "target": m.group(1)})]}
        return {"tool_calls": [("finish", {"summary": f"no button {target!r}"})]}
    return {"tool_calls": [("finish", {"summary": outs[-1][:300]})]}


if __name__ == "__main__":                 # python tests/fake_openai_server.py: serve the planner policy, for CLI tests
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    srv = FakeOpenAI(planner_policy)
    print(srv.url, flush=True)
    srv.httpd.serve_forever()
