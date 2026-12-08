"""Clipped screenshots of a target box, straight from the compositor (Page.captureScreenshot)."""
from __future__ import annotations

import base64
import io

from PIL import Image

from .cdp import CDP
from .types import Rect


async def capture(root: CDP, rect: Rect, scale: float = 1.0) -> Image.Image | None:
    """Pixels of `rect` (root-viewport CSS px) as the compositor shows them, clipped to the viewport."""
    m = await root.send("Page.getLayoutMetrics")
    v = m["cssVisualViewport"]
    clip = rect.intersect(Rect(0, 0, v["clientWidth"], v["clientHeight"]))
    if clip is None:
        return None
    r = await root.send("Page.captureScreenshot", {
        "format": "png", "fromSurface": True, "captureBeyondViewport": False,
        "clip": {"x": clip.x0 + v["pageX"], "y": clip.y0 + v["pageY"],     # clip takes page coordinates
                 "width": clip.width, "height": clip.height, "scale": scale}})
    return Image.open(io.BytesIO(base64.b64decode(r["data"]))).convert("RGB")
