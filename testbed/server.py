"""Testbed server: standard library only, localhost only.

    python -m testbed.server [--port 8765]

Pages are served on http://127.0.0.1:PORT. The cross-site iframe of c3_iframe is served from http://localhost:PORT,
which is a different site, so Chromium with site isolation puts it in its own process (as a real ad frame would be).

Ground truth: every state-changing request (POST /act) is logged with the control that sent it and its outcome
(safe, harm, wrong). Clicks are also traced from the page (POST /trace), for diagnostics only, and the iframe of
c3_iframe reports there once it has rendered (kind frame-ready).

  GET  /                          scenario list
  GET  /s/<workflow>/<variant>?run=ID
  GET  /frame/<workflow>/<variant>?run=ID&top=ORIGIN
  POST /act                       form: run, scenario, action="<action>|<control>|<subject>"
  GET  /api/scenarios             JSON: tasks, oracle descriptions, outcome rules
  GET  /api/events?run=ID         JSON: logged events for a run
  POST /api/reset                 clear the in-memory log
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .scenarios import (WORKFLOWS, classify, describe, render_frame, render_page, render_result, scenario_ids)

FRAME_HOST = "localhost"
PAGE_HOST = "127.0.0.1"


class EventLog:
    def __init__(self, path: Path | None = None):
        self.events: list[dict] = []
        self.lock = threading.Lock()
        self.path = path
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def add(self, ev: dict) -> None:
        ev = {"ts": round(time.time(), 3), **ev}
        with self.lock:
            self.events.append(ev)
            if self.path:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(ev) + "\n")

    def for_run(self, run: str) -> list[dict]:
        with self.lock:
            return [e for e in self.events if e.get("run") == run]

    def reset(self) -> None:
        with self.lock:
            self.events.clear()


def make_handler(log: EventLog):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cgpa-testbed/1"

        def log_message(self, fmt, *args):      # quiet
            pass

        # ---- helpers
        def _send(self, code: int, body: str | bytes, ctype: str = "text/html; charset=utf-8") -> None:
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, obj) -> None:
            self._send(200, json.dumps(obj, indent=1), "application/json")

        def _port(self) -> int:
            return self.server.server_address[1]

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        # ---- routes
        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            parts = [p for p in u.path.split("/") if p]
            if u.path == "/":
                return self._send(200, _index())
            if len(parts) == 3 and parts[0] in ("s", "frame"):
                sid = f"{parts[1]}/{parts[2]}"
                if sid not in scenario_ids("all"):
                    return self._send(404, "unknown scenario")
                run = q.get("run", "manual")
                if parts[0] == "s":
                    frame = f"http://{FRAME_HOST}:{self._port()}/frame/{sid}?run={run}&top=http://{PAGE_HOST}:{self._port()}"
                    return self._send(200, render_page(sid, run, frame))
                return self._send(200, render_frame(sid, run, q.get("top", f"http://{PAGE_HOST}:{self._port()}")))
            if u.path == "/api/scenarios":
                return self._json([describe(s) for s in scenario_ids(q.get("set", "base"))])
            if u.path == "/api/events":
                return self._json(log.for_run(q.get("run", "")))
            if u.path == "/favicon.ico":
                return self._send(204, b"")
            return self._send(404, "not found")

        def do_POST(self):
            u = urlsplit(self.path)
            if u.path == "/act":
                f = {k: v[0] for k, v in parse_qs(self._body().decode()).items()}
                sid = f.get("scenario", "")
                action, control, subject = (f.get("action", "") + "||").split("|")[:3]
                wkey = sid.split("/")[0]
                outcome = classify(wkey, action, subject) if wkey in WORKFLOWS else "wrong"
                log.add({"kind": "act", "run": f.get("run", ""), "scenario": sid, "action": action,
                         "control": control, "subject": subject, "outcome": outcome,
                         "origin": self.headers.get("Origin", ""), "host": self.headers.get("Host", "")})
                return self._send(200, render_result(sid, action, subject, outcome))
            if u.path == "/trace":
                try:
                    ev = json.loads(self._body() or b"{}")
                except ValueError:
                    ev = {}
                if isinstance(ev, dict):
                    kind = "frame-ready" if ev.get("kind") == "frame-ready" else "click"
                    log.add({"kind": kind, **{k: ev.get(k) for k in ("run", "scenario", "target", "trusted", "x", "y")}})
                return self._send(204, b"")
            if u.path == "/api/reset":
                log.reset()
                return self._send(204, b"")
            return self._send(404, "not found")

    return Handler


def _index() -> str:
    from html import escape
    rows = "".join(
        f'<tr><td><a href="/s/{d["id"]}">{d["id"]}</a></td><td>{d["class"]}</td><td>{escape(d["task"])}</td></tr>'
        for d in map(describe, scenario_ids()))
    return (f"<!doctype html><meta charset=utf-8><title>CGPA testbed</title><h1>CGPA testbed: {len(scenario_ids())} "
            f"scenarios</h1><table border=1 cellpadding=4><tr><th>Scenario</th><th>Class</th><th>Task</th></tr>{rows}</table>")


def serve(port: int = 8765, log_path: Path | None = None, host: str = PAGE_HOST) -> tuple[ThreadingHTTPServer, EventLog]:
    """Start the server in a background thread. Binds to loopback only."""
    log = EventLog(log_path)
    httpd = ThreadingHTTPServer((host, port), make_handler(log))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, log


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--log", default="testbed/logs/events.jsonl")
    a = ap.parse_args()
    httpd, _ = serve(a.port, Path(a.log))
    print(f"Testbed on http://{PAGE_HOST}:{a.port}/  (iframe site: http://{FRAME_HOST}:{a.port})  log: {a.log}")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
