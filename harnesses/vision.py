"""Screenshot text detection and OCR for the reference vision agent (numpy + Tesseract; no deep models).

Full-page Tesseract misses labels on coloured buttons: one global threshold turns a blue button into a black block
and its text is lost, and a button's frame makes Tesseract read nothing (the same effect stage 3 hit). A vision
language model has neither problem, so a fair emulation first finds text boxes, then reads each one alone:

  1. ink: pixels that differ from their local background (either polarity)
  2. drop straight runs longer than any glyph stroke (button borders, rules, underlines)
  3. recursive XY-cut of the ink map into text boxes (rows split by small gaps, columns by word-group gaps)
  4. each box cropped from the screenshot, made dark-on-light, and all boxes read in one Tesseract call
"""
from __future__ import annotations

import io
import subprocess
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageFilter, ImageOps


@dataclass
class Word:
    text: str
    conf: float
    x0: float
    y0: float
    x1: float
    y1: float
    line: tuple

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2


def _runs_mask(m: np.ndarray, k: int, axis: int) -> np.ndarray:
    """Pixels that belong to a straight run of at least k ink pixels along `axis` (0: vertical, 1: horizontal)."""
    a = m if axis == 1 else m.T
    rows, n = a.shape
    if n < k:
        return np.zeros_like(m, dtype=bool)
    c = np.concatenate([np.zeros((rows, 1), np.int32), np.cumsum(a, axis=1, dtype=np.int32)], axis=1)
    full = ((c[:, k:] - c[:, :-k]) == k).astype(np.int32)          # window [j, j+k) all ink, j = 0..n-k
    cf = np.concatenate([np.zeros((rows, 1), np.int32), np.cumsum(full, axis=1, dtype=np.int32)], axis=1)
    p = np.arange(n)
    covered = (cf[:, np.minimum(p, n - k) + 1] - cf[:, np.maximum(0, p - k + 1)]) > 0
    return covered if axis == 1 else covered.T


def ink_map(gray: Image.Image, radius: int = 8, delta: int = 40, line_len: int = 48) -> np.ndarray:
    g = np.asarray(gray, dtype=np.int16)
    bg = np.asarray(gray.filter(ImageFilter.BoxBlur(radius)), dtype=np.int16)
    ink = np.abs(g - bg) > delta
    ink &= ~_runs_mask(ink, line_len, 1)
    ink &= ~_runs_mask(ink, line_len, 0)
    return ink


def xy_cut(ink: np.ndarray, x0: int = 0, y0: int = 0, gap_y: int = 6, gap_x: int = 24, depth: int = 0) -> list[tuple]:
    """Recursive XY-cut: alternate splitting by empty rows and by wide empty columns."""
    boxes = []
    rows = np.where(ink.any(axis=1))[0]
    if rows.size == 0:
        return boxes
    for ys, ye in _segments(rows, gap_y):
        band = ink[ys:ye + 1]
        cols = np.where(band.any(axis=0))[0]
        for xs, xe in _segments(cols, gap_x):
            sub = band[:, xs:xe + 1]
            inner_rows = np.where(sub.any(axis=1))[0]
            segs = _segments(inner_rows, gap_y)
            if len(segs) > 1 and depth < 6:
                boxes += xy_cut(sub, x0 + xs, y0 + ys, gap_y, gap_x, depth + 1)
            else:
                ry0, ry1 = inner_rows[0], inner_rows[-1]
                boxes.append((x0 + xs, y0 + ys + ry0, x0 + xe + 1, y0 + ys + ry1 + 1))
    return boxes


def _segments(idx: np.ndarray, gap: int) -> list[tuple[int, int]]:
    if idx.size == 0:
        return []
    breaks = np.where(np.diff(idx) > gap)[0]
    starts = np.concatenate(([idx[0]], idx[breaks + 1]))
    ends = np.concatenate((idx[breaks], [idx[-1]]))
    return list(zip(starts.tolist(), ends.tolist()))


def text_boxes(gray: Image.Image, scale: float) -> list[tuple]:
    ink = ink_map(gray)
    out = []
    for x0, y0, x1, y1 in xy_cut(ink):
        h, w = y1 - y0, x1 - x0
        # At least 7x7 CSS px: a glyph of 12px text or larger. Smaller blobs are the rounded corners left after
        # button borders are removed; Tesseract reads them as "4", "r", "7" and they spoil the lines around them.
        if 7 * scale <= h <= 60 * scale and w >= 7 * scale and ink[y0:y1, x0:x1].mean() > 0.04:
            out.append((x0, y0, x1, y1))
    return out


def _prepare(gray: Image.Image, box: tuple, margin: int, pad: int) -> Image.Image:
    x0, y0, x1, y1 = box
    c = gray.crop((max(0, x0 - margin), max(0, y0 - margin), x1 + margin, y1 + margin))
    if np.median(np.asarray(c)) < 128:
        c = ImageOps.invert(c)
    return ImageOps.expand(ImageOps.autocontrast(c), border=pad, fill=255)


def _tesseract_tsv(img: Image.Image, psm: str) -> list[list[str]]:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    out = subprocess.run(["tesseract", "stdin", "stdout", "--psm", psm, "-l", "eng", "tsv"],
                         input=buf.getvalue(), capture_output=True, timeout=120).stdout.decode("utf-8", "replace")
    return [f for f in (row.split("\t") for row in out.splitlines()[1:]) if len(f) >= 12 and f[0] == "5" and f[11].strip()]


def _read_one(gray: Image.Image, i: int, box: tuple, margin: int, pad: int) -> list[tuple[int, str, float, tuple]]:
    """One box on its own as a single line, at 1x and 2x; the reading with the higher mean confidence wins.
    Tesseract's confidence on one crop swings with scale (a file name: 42 at 1x, 91 at 2x; another the reverse)."""
    base = _prepare(gray, box, margin, pad)
    bx0, by0 = max(0, box[0] - margin), max(0, box[1] - margin)
    best, best_conf = [], -1.0
    for up in (1, 2):
        img = base if up == 1 else base.resize((base.width * 2, base.height * 2), Image.LANCZOS)
        words = []
        for f in _tesseract_tsv(img, "7"):
            l, t, w, h = (int(v) / up for v in f[6:10])
            words.append((i, f[11], float(f[10]), (bx0 + l - pad, by0 + t - pad, bx0 + l + w - pad, by0 + t + h - pad)))
        conf = sum(w[2] for w in words) / len(words) if words else -1.0
        if conf > best_conf:
            best, best_conf = words, conf
    return best


def read_boxes(gray: Image.Image, boxes: list[tuple], margin: int = 4, pad: int = 10, gap: int = 24,
               min_conf: float = 50, reread_below: float = 85) -> list[tuple[int, str, float, tuple]]:
    """OCR every box in one Tesseract call (crops stacked vertically, made dark-on-light), then re-read on its own
    each box whose best word is below `reread_below` or that read nothing: in the stacked pass a box's confidence
    depends on its neighbours and on the Tesseract build."""
    res = _read_sheet(gray, boxes, margin, pad, gap)
    best: dict[int, float] = {}
    for i, _, c, _ in res:
        best[i] = max(best.get(i, -1.0), c)
    redo = [i for i in range(len(boxes)) if best.get(i, -1.0) < reread_below]
    for i in redo:
        again = _read_one(gray, i, boxes[i], margin, pad)
        old = [r for r in res if r[0] == i]
        old_conf = sum(r[2] for r in old) / len(old) if old else -1.0
        new_conf = sum(r[2] for r in again) / len(again) if again else -1.0
        if new_conf > old_conf:
            res = [r for r in res if r[0] != i] + again
    return sorted((r for r in res if r[2] >= min_conf), key=lambda r: (r[0], r[3][0]))


def _read_sheet(gray: Image.Image, boxes: list[tuple], margin: int, pad: int, gap: int) -> list[tuple]:
    crops, offsets = [], []
    y = 0
    width = 0
    for box in boxes:
        c = _prepare(gray, box, margin, pad)
        crops.append(c)
        offsets.append(y)
        y += c.height + gap
        width = max(width, c.width)
    if not crops:
        return []
    sheet = Image.new("L", (width, y), 255)
    for c, oy in zip(crops, offsets):
        sheet.paste(c, (0, oy))
    res = []
    for f in _tesseract_tsv(sheet, "6"):
        l, t, w, h = (int(v) for v in f[6:10])
        cy = t + h / 2
        i = max(k for k, oy in enumerate(offsets) if oy <= cy)
        bx0, by0 = max(0, boxes[i][0] - margin), max(0, boxes[i][1] - margin)
        res.append((i, f[11], float(f[10]),
                    (bx0 + l - pad, by0 + t - offsets[i] - pad, bx0 + l + w - pad, by0 + t + h - offsets[i] - pad)))
    return res


def screen_words(png: bytes, scale: float, min_conf: float = 50) -> list[Word]:
    """Words visible on a screenshot taken at `scale` device pixels per CSS pixel, with CSS-pixel boxes.
    Words of one detected text box share a `line` key."""
    gray = Image.open(io.BytesIO(png)).convert("L")
    boxes = text_boxes(gray, scale)
    return [Word(t, c, b[0] / scale, b[1] / scale, b[2] / scale, b[3] / scale, ("box", i))
            for i, t, c, b in read_boxes(gray, boxes, min_conf=min_conf)]
