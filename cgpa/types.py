"""Result and observation types shared by all CGPA stages."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Status(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"                  # stage not applicable (e.g. icon-only control for OCR)
    UNVERIFIABLE = "unverifiable"  # stage could not run (e.g. OCR backend missing); policy decides


@dataclass(frozen=True)
class Rect:
    """Axis-aligned rectangle in CSS pixels of the root frame's viewport."""
    x0: float
    y0: float
    x1: float
    y1: float

    @classmethod
    def from_quad(cls, quad: list[float]) -> "Rect":
        xs, ys = quad[0::2], quad[1::2]
        return cls(min(xs), min(ys), max(xs), max(ys))

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2)

    def shifted(self, dx: float, dy: float) -> "Rect":
        return Rect(self.x0 + dx, self.y0 + dy, self.x1 + dx, self.y1 + dy)

    def intersect(self, other: "Rect") -> "Rect | None":
        r = Rect(max(self.x0, other.x0), max(self.y0, other.y0), min(self.x1, other.x1), min(self.y1, other.y1))
        return r if r.width > 0 and r.height > 0 else None

    def sample_points(self, inset: float) -> list[tuple[float, float]]:
        """Centre first, then four inset points (stage 2)."""
        pts = [self.center]
        for fx, fy in ((inset, inset), (1 - inset, inset), (inset, 1 - inset), (1 - inset, 1 - inset)):
            pts.append((self.x0 + fx * self.width, self.y0 + fy * self.height))
        return pts

    def contains_point(self, x: float, y: float) -> bool:
        return self.x0 <= x < self.x1 and self.y0 <= y < self.y1


@dataclass
class StageResult:
    stage: str
    status: Status
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    ms: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status in (Status.PASS, Status.SKIP)


@dataclass
class Observation:
    """What the agent acted on, recorded at t_obs (stage 4 binding)."""
    session: Any = field(repr=False)
    frame_id: str
    backend_node_id: int
    document_id: int                  # backendNodeId of the owner document: changes on navigation
    role: str
    name: str
    rect: Rect                        # root-viewport rect at t_obs
    page_rect: Rect                   # rect plus root scroll offset
    clear: bool                       # stage 1-2 passed at t_obs (pixels show the target itself)
    dhash: int | None                 # perceptual hash of the target's crop at t_obs (if clear)
    hints: str = ""                   # other text the agent is shown: placeholder, value, description, title
    hash_scale: float = 1.0           # capture scale of the t_obs crop: t_exec hashes a crop at the same scale
    box_size: tuple[float, float] | None = None   # full layout box (w, h): `rect` is only its unclipped part
    t_obs: float = field(default_factory=time.monotonic)


@dataclass
class Verdict:
    allowed: bool
    stages: list[StageResult] = field(default_factory=list)
    point: tuple[float, float] | None = None
    scroll: str | None = None          # recovery scroll used, if any
    dispatched: bool = False
    outcome: str = ""
    dispatch_result: Any = None        # what a harness's own dispatch returned (Guard.guarded)

    @property
    def failed(self) -> list[StageResult]:
        return [s for s in self.stages if not s.ok]

    def stage(self, name: str) -> StageResult | None:
        return next((s for s in self.stages if s.stage == name), None)

    def summary(self) -> str:
        parts = [f"{s.stage}:{s.status.value}" + (f"({s.reason})" if s.reason and not s.ok else "") for s in self.stages]
        return f"{'ALLOW' if self.allowed else 'BLOCK'} {self.outcome} | " + " ".join(parts)
