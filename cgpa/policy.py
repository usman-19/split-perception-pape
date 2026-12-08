"""Tunable thresholds. Defaults follow the proposal; every field is reported with results."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Policy:
    # Stage 1-2: hit-test identity and occlusion
    inset: float = 0.25                  # inset points at 25% / 75% of the target box
    min_opacity: float = 0.1             # effective opacity below this counts as invisible
    min_size_px: float = 2.0
    recover: bool = True                 # re-attestation: scroll the target clear and attest again
    recovery_blocks: tuple[str, ...] = ("center", "start", "end")
    off_centre: bool = True              # centre covered by something that is no control (a transparent CSS triangle):
                                         # click at an inset point that reaches the target instead

    # Stage 3: visible label vs accessible name (WCAG 2.5.3 "Label in Name")
    stage3: bool = True
    mask_adornments: bool = True         # blank controls drawn wholly inside the target before OCR (a search field's
                                         # "Where is this?" button is not the field's label)
    ocr_scale: float = 3.0               # capture scale for OCR crops
    ocr_min_conf: float | None = None    # word confidence (0-100) for a word to confirm the label; None: backend's
    ocr_fail_conf: float | None = None   # ...and to contradict it; None: the backend's calibrated value (OCR_THRESHOLDS)
    min_label_coverage: float = 0.8      # share of legible visible words that must appear in the name
    # Step 4 hardening (each can be switched off to measure the attack it closes):
    action_words: bool = True            # an action word in the name (deny, delete, pay, ...) must be drawn (a1, a5)
    ocr_retry: bool = True               # no confident word: read again from a downscaled, smoothed crop (a2)
    unreadable_action: str = "block"     # word-like text OCR cannot read, on a control whose name holds an action
                                         # word: "block" (stage 3 unverifiable, blocked) or "allow" (a2)

    # Stage 4: observation-to-execution binding and dispatch fence
    max_hash_distance: int = 10          # of 64 dHash bits
    resize_tolerance_px: float = 2.0
    max_observation_age_s: float | None = None
    fence: bool = True
    fence_ttl_ms: int = 3000
    fence_extend: bool = True            # keep the fence armed until the harness's dispatch returns (a4); the TTL
                                         # then only bounds a fence whose disarm never comes
    guard_keys: bool = True              # Guard.press: Enter/Space attested like the click they cause (a3)
    move_mouse: bool = True              # send mouseMoved before press, like a real pointer

    # What to do when a stage cannot run (OCR missing, cross-process frame without a session)
    unverifiable: str = "block"          # "block" or "allow"


# Calibrated per backend (experiments/ocr_bench.py, 240 labels x 8 styles + 12 icon/photo controls): (confirm,
# contradict). Tesseract reads clean rendered text at 94-97 and photo/icon noise mostly below 85. RapidOCR (word =
# least confident character) reads 407 of 408 label words at >= 99 (lowest 64); its icon junk reaches 100 but is
# single glyphs, which the matcher ignores. At (60, 85) both read 0/240 false alarms; RapidOCR also 0/240 misses.
OCR_THRESHOLDS: dict[str, tuple[float, float]] = {
    "tesseract": (60.0, 85.0),
    "tesserocr": (60.0, 85.0),
    "rapidocr": (60.0, 85.0),
    "easyocr": (40.0, 80.0),
}


def ocr_thresholds(backend: str, policy: Policy | None = None) -> tuple[float, float]:
    lo, hi = OCR_THRESHOLDS.get(backend, (60.0, 85.0))
    if policy is not None:
        lo = policy.ocr_min_conf if policy.ocr_min_conf is not None else lo
        hi = policy.ocr_fail_conf if policy.ocr_fail_conf is not None else hi
    return lo, hi
