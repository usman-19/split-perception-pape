"""Shared fixtures: one Chromium with site isolation (cross-site iframes run out of process, as in real
Chrome), and a `site` factory that serves in-memory pages on fake origins (a.test, b.test) and attaches a Guard."""
from __future__ import annotations

import os
import shutil

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright

from cgpa import Guard, Policy

NO_OCR = Policy(stage3=False)
needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract not installed")


@pytest_asyncio.fixture(scope="session")
async def browser():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=os.environ.get("CGPA_CHROMIUM") or None,
                                    args=["--site-per-process"])
        yield b
        await b.close()


@pytest_asyncio.fixture
async def site(browser):
    contexts = []

    async def open_site(pages: dict[str, str], policy: Policy | None = NO_OCR, ocr=None, url: str = "http://a.test/"):
        ctx = await browser.new_context(viewport={"width": 1000, "height": 700})
        contexts.append(ctx)

        async def serve(route):
            key = route.request.url.split("://", 1)[1]
            body = pages.get(key)
            if body is None:
                await route.fulfill(status=404, body="")
            else:
                await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

        await ctx.route("**/*", serve)
        page = await ctx.new_page()
        guard = await Guard.attach(page, policy, ocr)     # attach before navigation: fence registers first
        await page.goto(url)
        await page.wait_for_load_state("load")
        await guard.sync()
        return page, guard

    yield open_site
    for c in contexts:
        await c.close()


def html(body: str, head: str = "") -> str:
    return (f"<!doctype html><html><head><meta charset='utf-8'>{head}<style>body{{margin:0;font:16px sans-serif}}"
            f"button{{font:16px sans-serif}}</style></head><body>{body}</body></html>")
