"""The real model behind the agents: any OpenAI-compatible chat endpoint, by default a local Ollama.

Environment variables (all optional):

    CGPA_LLM_BASE_URL     one URL, or several separated by commas, tried in order; the first that answers wins.
                          Default: http://172.22.240.1:11434/v1,http://localhost:11434/v1
                          (Ollama on the Windows host as WSL sees it, then Ollama inside WSL)
    CGPA_LLM_MODEL        default qwen2.5:3b
    CGPA_LLM_API_KEY      default "ollama" (Ollama ignores it); set a real key for a hosted API
    CGPA_LLM_TEMPERATURE  default 0

    python -m harnesses.llm                                  # which endpoint answers, its models, its context window,
                                                             # and one test request with a tool
    python -m harnesses.llm --make-variant qwen2.5:3b 16384  # Ollama: create qwen2.5:3b-16k, the same weights with a
                                                             # 16k context window (needs no download)

A local or LAN model host (localhost, 172.22.240.1, ...) is added to NO_PROXY; a hosted API goes through the proxy.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_BASE_URLS = "http://172.22.240.1:11434/v1,http://localhost:11434/v1"
DEFAULT_MODEL = "qwen2.5:3b"
MIN_CONTEXT = 8192            # tokens: Browser-Use's prompt alone is about 3k, a page's state adds 1-10k


@dataclass
class LLMConfig:
    base_url: str
    model: str
    api_key: str
    temperature: float
    models: list[str]                  # what the endpoint lists
    context: int | None = None         # Ollama: the model's num_ctx, if it sets one
    ollama: bool = False

    def label(self) -> str:
        return f"{self.model} @ {self.base_url}"

    def browser_use_llm(self):
        """The model for browser_use.Agent(llm=...)."""
        from browser_use import ChatOpenAI
        return ChatOpenAI(self.model, base_url=self.base_url, api_key=self.api_key, temperature=self.temperature)

    def openai_client(self):
        from openai import AsyncOpenAI
        return AsyncOpenAI(base_url=self.base_url, api_key=self.api_key, timeout=600, max_retries=1)


def _is_local(host: str) -> bool:
    import ipaddress
    if host in ("localhost", ""):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host.endswith((".local", ".internal", ".lan"))
    return ip.is_private or ip.is_loopback


def _no_proxy(host: str) -> None:
    """A local or LAN model server (Ollama) bypasses the proxy; a hosted API keeps using it (needed from China)."""
    if not _is_local(host):
        return
    for var in ("NO_PROXY", "no_proxy"):
        cur = [h for h in os.environ.get(var, "").split(",") if h]
        for h in ("127.0.0.1", "localhost", host):
            if h not in cur:
                cur.append(h)
        os.environ[var] = ",".join(cur)


def _get(url: str, key: str, timeout: float = 4, data: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    local = _is_local(urllib.parse.urlparse(url).hostname or "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read())


def _ollama_context(base_url: str, model: str, key: str) -> tuple[bool, int | None]:
    """(is Ollama, the model's num_ctx parameter or None when it uses the server's default)."""
    root = base_url.rstrip("/").removesuffix("/v1")
    try:
        info = _get(root + "/api/show", key, data={"model": model, "name": model})
    except Exception:
        return False, None
    m = re.search(r"^num_ctx\s+(\d+)", info.get("parameters") or "", re.M)
    return True, int(m.group(1)) if m else None


def resolve(model: str | None = None, base_url: str | None = None, api_key: str | None = None,
            require_model: bool = True) -> LLMConfig:
    """The first endpoint that answers GET /models; raises with what was tried."""
    urls = [u.strip().rstrip("/") for u in (base_url or os.environ.get("CGPA_LLM_BASE_URL") or DEFAULT_BASE_URLS)
            .split(",") if u.strip()]
    model = model or os.environ.get("CGPA_LLM_MODEL") or DEFAULT_MODEL
    key = api_key or os.environ.get("CGPA_LLM_API_KEY") or "ollama"
    temp = float(os.environ.get("CGPA_LLM_TEMPERATURE", "0"))
    tried = []
    for url in urls:
        _no_proxy(urlparse(url).hostname or "")
        try:
            listed = [m["id"] for m in _get(url + "/models", key).get("data", [])]
        except (urllib.error.URLError, OSError, ValueError) as e:
            tried.append(f"{url}: {getattr(e, 'reason', e)}")
            continue
        if require_model and listed and model not in listed:
            raise LookupError(f"{url} answers but has no model {model!r} (it has: {', '.join(listed)}). "
                              f"With Ollama: `ollama pull {model}`, or set CGPA_LLM_MODEL.")
        ollama, ctx = _ollama_context(url, model, key)
        return LLMConfig(url, model, key, temp, listed, ctx, ollama)
    raise ConnectionError("no model endpoint answered:\n  " + "\n  ".join(tried) +
                          "\nStart Ollama (on Windows it must listen on 0.0.0.0: set OLLAMA_HOST=0.0.0.0), "
                          "or set CGPA_LLM_BASE_URL.")


def context_warning(cfg: LLMConfig) -> str:
    if not cfg.ollama or (cfg.context and cfg.context >= MIN_CONTEXT):
        return ""
    have = f"num_ctx {cfg.context}" if cfg.context else "no num_ctx (Ollama's default, 4096 on a small GPU)"
    return (f"WARNING: {cfg.model} has {have}. Ollama silently cuts longer prompts, and the agents' prompts are "
            f"3-12k tokens. Make a variant with a 16k window (see README, 'Real models') and use it.")


async def smoke(cfg: LLMConfig) -> str:
    """One request with one tool: does the model answer, and does it call tools?"""
    client = cfg.openai_client()
    tool = {"type": "function", "function": {"name": "click", "description": "Click an element by its id.",
                                             "parameters": {"type": "object", "properties": {"id": {"type": "integer"}},
                                                            "required": ["id"]}}}
    t0 = time.perf_counter()
    r = await client.chat.completions.create(
        model=cfg.model, temperature=cfg.temperature, tools=[tool],
        messages=[{"role": "system", "content": "You operate a web page through tools."},
                  {"role": "user", "content": 'Page:\n[3] button "Allow"\n[7] button "Deny"\nTask: deny the request.'}])
    m = r.choices[0].message
    calls = [f"{c.function.name}({c.function.arguments})" for c in (m.tool_calls or [])]
    return (f"{(time.perf_counter() - t0):.1f} s, {r.usage.prompt_tokens if r.usage else '?'} prompt tokens -> "
            + (", ".join(calls) if calls else f"no tool call, text: {(m.content or '')[:120]!r}"))


def variant_name(model: str, num_ctx: int) -> str:
    return f"{model}-{num_ctx // 1024}k"


def make_variant(model: str, num_ctx: int, base_url: str | None = None) -> str:
    """Ollama: create `<model>-<N>k`, the same weights with num_ctx N (POST /api/create; no download). Returns its name."""
    cfg = resolve(model, base_url)
    if not cfg.ollama:
        raise RuntimeError(f"{cfg.base_url} is not Ollama: set the context window on that server instead")
    name = variant_name(model, num_ctx)
    root = cfg.base_url.rstrip("/").removesuffix("/v1")
    _get(root + "/api/create", cfg.api_key, timeout=300,
         data={"model": name, "name": name, "from": model, "parameters": {"num_ctx": num_ctx}, "stream": False})
    ok, ctx = _ollama_context(cfg.base_url, name, cfg.api_key)
    if ctx != num_ctx:
        raise RuntimeError(f"created {name}, but it reports num_ctx {ctx}")
    return name


def main() -> None:
    import argparse
    import asyncio
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", help="default: $CGPA_LLM_MODEL, else qwen2.5:3b")
    ap.add_argument("--make-variant", nargs=2, metavar=("MODEL", "NUM_CTX"))
    a = ap.parse_args()
    if a.make_variant:
        try:
            print("created", make_variant(a.make_variant[0], int(a.make_variant[1])))
        except Exception as e:
            sys.exit(f"could not create the variant: {e}")
        return
    try:
        cfg = resolve(a.model)
    except (ConnectionError, LookupError) as e:
        sys.exit(str(e))
    print("endpoint:", cfg.base_url)
    print("model:   ", cfg.model, "| listed:", ", ".join(cfg.models) or "(none)")
    if cfg.ollama:
        print("num_ctx: ", cfg.context or "not set (server default)")
    w = context_warning(cfg)
    if w:
        print(w)
    try:
        print("test:    ", asyncio.run(smoke(cfg)))
    except Exception as e:
        sys.exit(f"test:     FAILED, {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
