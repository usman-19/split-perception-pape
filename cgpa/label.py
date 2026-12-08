"""Stage 3: OCR the target's pixels and check the visible label against the accessible name."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

import hashlib
from collections import OrderedDict

from PIL import Image, ImageFilter

from .capture import capture
from .ocr import NullOCR, Word, read_async
from .policy import ocr_thresholds
from .text import action_words, has_cjk, significant, token_in, tokens
from .types import Rect, StageResult, Status

if TYPE_CHECKING:
    from .guard import Guard


_CACHE: "OrderedDict[tuple, list[Word]]" = OrderedDict()
_CACHE_SIZE = 512


async def _ocr_cached(ocr, img: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
    """OCR is deterministic, so identical crops (same bytes) reuse the earlier result."""
    key = (ocr.name, tuple(langs), single_line, hashlib.sha1(img.tobytes()).hexdigest(), img.size)
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]
    words = await read_async(ocr, img, langs, single_line)
    _CACHE[key] = words
    if len(_CACHE) > _CACHE_SIZE:
        _CACHE.popitem(last=False)
    return words


async def check_label(guard: "Guard", rect: Rect, name: str, img: Image.Image | None = None,
                      hints: str = "", masks: list[Rect] | None = None) -> StageResult:
    """Do the words on screen match what the agent is told the control is?

    A word confirms the label if OCR reads it with confidence >= ocr_min_conf and it is in the name (or in the
    hints: placeholder, value, description). It contradicts the label only if it is read with confidence >=
    ocr_fail_conf: low-confidence reads (photos, icons) neither confirm nor contradict. Fails when confirmed words
    cover less than min_label_coverage of the confident words."""
    t0 = time.perf_counter()
    p, ocr = guard.policy, guard.ocr
    if isinstance(ocr, NullOCR) or not ocr.available():
        return StageResult("stage3", Status.UNVERIFIABLE, "no OCR backend", ms=_ms(t0))
    if img is None:
        img = await capture(guard.sessions.root, rect, scale=p.ocr_scale)
    if img is None:
        return StageResult("stage3", Status.UNVERIFIABLE, "target not on screen", ms=_ms(t0))
    if masks:
        img = _blank(img, rect, masks)
    if not tokens(name):
        return StageResult("stage3", Status.SKIP, "no accessible name: the agent was told nothing to contradict",
                           {"name": name}, _ms(t0))
    reference = f"{name} {hints}".strip()
    langs = ["eng", "jpn"] if has_cjk(reference) else ["eng"]
    single_line = rect.height < 40
    words = await _ocr_cached(ocr, img, langs, single_line)
    lo, hi = ocr_thresholds(ocr.name, p)
    retried = False
    if p.ocr_retry and not any(w.conf >= lo for w in words):
        # Nothing read with confidence: read once more from a downscaled, smoothed crop, which closes the gaps of a
        # dotted or masked label (Step 4, a2) and costs nothing on the usual path.
        soft = img.resize((max(1, img.width // 2), max(1, img.height // 2))).filter(ImageFilter.GaussianBlur(1))
        again = await _ocr_cached(ocr, soft, langs, single_line)
        if any(w.conf >= lo for w in again) or len(again) > len(words):
            words, retried = again, True
    ref_toks = tokens(reference)
    cjk_ref = has_cjk(reference)
    matched, unmatched, uncertain = [], [], []
    seq: list[str] = []                       # confident significant tokens, in reading order
    for w in words:
        for t in tokens(w.text):
            if not significant(t):
                continue
            if w.conf >= lo:
                seq.append(t)
            if has_cjk(t) and not cjk_ref and len(t) == 1:
                uncertain.append(t)           # an icon read as one CJK glyph (a grid icon as "田")
            elif w.conf >= lo and token_in(t, ref_toks):
                matched.append(t)
            elif w.conf >= hi and not token_in(t, ref_toks):
                unmatched.append(t)
            else:
                uncertain.append(t)
    counted = len(matched) + len(unmatched)
    coverage = len(matched) / counted if counted else 1.0
    detail = {"ocr": " ".join(w.text for w in words), "words": [(w.text, round(w.conf)) for w in words],
              "name": name, "hints": hints, "coverage": round(coverage, 2), "matched": matched,
              "unmatched": unmatched, "uncertain": uncertain, "backend": ocr.name, "retried": retried}
    name_actions = action_words(tokens(name))
    if not counted:
        wordlike = [t for t in uncertain if len(t) >= 3 and not has_cjk(t)]
        if wordlike and name_actions and p.unreadable_action == "block":
            # Text is drawn that OCR cannot read, and the name says the click does something that matters: the
            # label cannot be checked (Step 4, a2: a mask or pattern that people read and OCR does not).
            return StageResult("stage3", Status.UNVERIFIABLE,
                               f"drawn text is unreadable to OCR and the name says {' '.join(name_actions)!r}",
                               detail, _ms(t0))
        why = "no legible text (icon or image control)" if not uncertain else "text read with low confidence only"
        return StageResult("stage3", Status.SKIP, why, detail, _ms(t0))
    if p.action_words and name_actions:
        # Every drawn word may be in the name and the name still say the opposite ("Deny (do not allow)" drawn
        # "Allow"): an action word of the name must itself be drawn (Step 4, a1).
        undrawn = [a for a in name_actions if not any(token_in(t, [a]) for t in seq)]
        if undrawn:
            detail["undrawn_actions"] = undrawn
            return StageResult("stage3", Status.FAIL,
                               f"accessible name {name!r} says {' '.join(undrawn)!r}, which is not drawn", detail,
                               _ms(t0))
    drawn_actions = [t for t in unmatched if action_words([t])]
    if coverage < p.min_label_coverage and not (p.action_words and drawn_actions) and _name_leads(seq, tokens(name)):
        detail["name_leads"] = True           # a card: its title is the name, a description follows
        return StageResult("stage3", Status.PASS, "", detail, _ms(t0))
    if coverage < p.min_label_coverage:
        return StageResult("stage3", Status.FAIL,
                           f"visible text {' '.join(unmatched)!r} not in accessible name {name!r}", detail, _ms(t0))
    return StageResult("stage3", Status.PASS, "", detail, _ms(t0))


def _blank(img: Image.Image, rect: Rect, masks: list[Rect]) -> Image.Image:
    """Paint the boxes of controls drawn inside the target with the crop's dominant colour (its background)."""
    from PIL import ImageDraw
    out = img.convert("RGB")                       # a copy: the caller's crop is also stage 4's
    small = out.resize((32, 32))
    colour = max(small.getcolors(32 * 32), key=lambda c: c[0])[1]
    sx, sy = out.width / max(rect.width, 1e-6), out.height / max(rect.height, 1e-6)
    d = ImageDraw.Draw(out)
    for m in masks:
        d.rectangle([(m.x0 - rect.x0) * sx - 1, (m.y0 - rect.y0) * sy - 1,
                     (m.x1 - rect.x0) * sx + 1, (m.y1 - rect.y0) * sy + 1], fill=colour)
    return out


def _name_leads(seq: list[str], name_toks: list[str]) -> bool:
    """The visible text opens with the whole accessible name: a card whose title is the link's name and whose
    description (GOV.UK's "Benefits / Includes eligibility, appeals, ...") is drawn inside the link's box but is not
    part of its name. The name is then exactly what is seen first; a label that differs from the name never is."""
    need = [t for t in name_toks if significant(t)]
    if not need or len(seq) < len(need):
        return False
    head = seq[:len(need)]
    return all(token_in(t, name_toks) for t in head) and all(token_in(n, head) or any(token_in(h, [n]) for h in head)
                                                             for n in need)


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 2)
