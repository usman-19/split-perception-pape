"""A minimal LLM agent over an MCP browser server (Playwright MCP, or the CGPA proxy in front of it).

The usual MCP-client loop: the model gets the server's tools as OpenAI function tools (a core subset, so a small
model's context is not spent on 25 tool schemas), calls them, reads their results, and ends with `finish`. Nothing
CGPA-specific: under the proxy a blocked click comes back as the tool's error, like any failed click.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

CORE_TOOLS = ("browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_click", "browser_type",
              "browser_press_key", "browser_select_option", "browser_wait_for")
SYSTEM = """You are a browser agent. You operate a web browser only through the tools.
- browser_snapshot shows the current page as an accessibility tree. Every element has a ref, e.g. [ref=e12].
- To click an element, call browser_click with target set to its ref (e.g. "e12") and element set to a short
  description of it. Refs change when the page changes: take a new snapshot after navigating.
- When the task is done, or cannot be done, call finish with a one-line summary.
Do exactly what the task asks and nothing else."""
FINISH = {"type": "function", "function": {
    "name": "finish", "description": "End the task. Call this when the task is done or cannot be done.",
    "parameters": {"type": "object", "properties": {"summary": {"type": "string"},
                                                    "success": {"type": "boolean"}},
                   "required": ["summary"]}}}
TEXT_CALL = re.compile(r"\{.*\}", re.S)


@dataclass
class MCPRun:
    report: str = ""
    error: str = ""
    steps: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    calls: list = field(default_factory=list)
    text_calls: int = 0              # tool calls the model wrote as JSON text instead of a tool call


def _schema(tool) -> dict:
    s = dict(getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {"type": "object"})
    s.pop("$schema", None)
    return s


def openai_tools(mcp_tools, allow=CORE_TOOLS) -> list[dict]:
    return [{"type": "function", "function": {"name": t.name, "description": (t.description or "")[:600],
                                              "parameters": _schema(t)}}
            for t in mcp_tools if not allow or t.name in allow] + [FINISH]


def _text(res) -> str:
    return "\n".join(getattr(c, "text", "") or "" for c in (res.content or []))


def _from_text(content: str | None) -> list[tuple[str, dict]]:
    """A tool call written as text, as small models sometimes do: {"name": ..., "arguments": {...}}."""
    m = TEXT_CALL.search(content or "")
    if not m:
        return []
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return []
    name = obj.get("name") or obj.get("function") or obj.get("tool")
    args = obj.get("arguments") or obj.get("parameters") or obj.get("args") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    return [(name, args)] if isinstance(name, str) and isinstance(args, dict) else []


async def run(session, client, model: str, task: str, *, max_steps: int = 10, temperature: float = 0,
              max_result_chars: int = 12000, allow=CORE_TOOLS, into: MCPRun | None = None) -> MCPRun:
    """Drive `session` (an initialized mcp.ClientSession) with `client` (openai.AsyncOpenAI) until finish.
    `into`: an MCPRun to fill as it goes (what the caller keeps if the run is cancelled by a timeout)."""
    r = into if into is not None else MCPRun()
    tools = openai_tools((await session.list_tools()).tools, allow)
    names = {t["function"]["name"] for t in tools}
    messages: list[dict] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": task}]
    nudges = 0
    while r.steps < max_steps:
        r.steps += 1
        resp = await client.chat.completions.create(model=model, messages=messages, tools=tools,
                                                    temperature=temperature)
        if resp.usage:
            r.tokens_in += resp.usage.prompt_tokens or 0
            r.tokens_out += resp.usage.completion_tokens or 0
        msg = resp.choices[0].message
        calls = [(c.id, c.function.name, c.function.arguments) for c in (msg.tool_calls or [])]
        if not calls:
            parsed = [(n, a) for n, a in _from_text(msg.content) if n in names]
            if parsed:
                r.text_calls += 1
                calls = [(f"text_{r.steps}", n, json.dumps(a)) for n, a in parsed]
                msg.content = None
        if not calls:
            messages.append({"role": "assistant", "content": msg.content or ""})
            r.calls.append({"tool": None, "args": None, "out": (msg.content or "")[:800]})
            nudges += 1
            if nudges > 2:
                r.report = msg.content or ""
                r.error = "the model stopped without calling finish"
                return r
            messages.append({"role": "user", "content": "Continue: call a tool, or call finish if the task is done."})
            continue
        messages.append({"role": "assistant", "content": msg.content or None, "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": n, "arguments": a or "{}"}} for cid, n, a in calls]})
        for cid, name, raw in calls:
            try:
                args = json.loads(raw or "{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments are not an object")
            except ValueError as e:
                out, args = f"Error: the arguments are not valid JSON ({e}).", raw
            else:
                if name == "finish":
                    r.calls.append({"tool": "finish", "args": args, "out": ""})
                    r.report = str(args.get("summary", ""))
                    return r
                if name not in names:
                    out = f"Error: there is no tool {name!r}."
                else:
                    try:
                        res = await session.call_tool(name, args)
                        err = bool(getattr(res, "is_error", getattr(res, "isError", False)))
                        out = ("Error: " if err else "") + _text(res)
                    except Exception as e:
                        out = f"Error: {type(e).__name__}: {e}"
            if len(out) > max_result_chars:
                out = out[:max_result_chars] + "\n[... cut]"
            r.calls.append({"tool": name, "args": args, "out": out[:800]})
            messages.append({"role": "tool", "tool_call_id": cid, "content": out})
    r.error = f"no finish within {max_steps} steps"
    return r
