"""OCR backends for stage 3: Tesseract (CLI or in-process via tesserocr), RapidOCR (PP-OCR on ONNX Runtime), EasyOCR."""
from __future__ import annotations

import asyncio
import csv
import io
import shutil
import subprocess
import threading
import unicodedata
from dataclasses import dataclass
from typing import Protocol

from PIL import Image, ImageOps


@dataclass(frozen=True)
class Word:
    text: str
    conf: float     # 0-100


class OCRBackend(Protocol):
    name: str

    def available(self) -> bool: ...

    def read(self, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]: ...


def prepare(image: Image.Image, pad: int = 12) -> Image.Image:
    """Grayscale, dark-on-light, stretched contrast, white margin: what Tesseract reads best."""
    g = image.convert("L")
    hist = g.histogram()
    total = sum(hist)
    median = next(i for i, c in enumerate(_cumsum(hist)) if c >= total / 2)
    if median < 128:
        g = ImageOps.invert(g)
    g = ImageOps.autocontrast(g)
    g = strip_frame(g)
    return ImageOps.expand(g, border=pad, fill=255)


def strip_frame(g: Image.Image, ink: int = 128, line: float = 0.5, limit: float = 0.25) -> Image.Image:
    """Remove a control's border or focus ring: edge rows and columns that are mostly ink, working inward.

    Tesseract reads a framed word as part of a box and often returns nothing (measured: "OK", "No", "Sign in"
    on a default <button> read as empty). Text never fills more than half of an edge row, so it is kept. After
    the frame, the background margin inside it is also dropped. Stops at `limit` of each dimension."""
    w, h = g.size
    px = g.load()

    def dark_row(y, x0, x1):
        return sum(px[x, y] < ink for x in range(x0, x1)) / max(1, x1 - x0)

    def dark_col(x, y0, y1):
        return sum(px[x, y] < ink for y in range(y0, y1)) / max(1, y1 - y0)

    top, bottom, left, right = 0, h, 0, w
    for _ in range(2):          # a second pass catches a double frame (border + focus ring)
        changed = False
        while top < h * limit and dark_row(top, left, right) > line:
            top += 1; changed = True
        while bottom - 1 > h * (1 - limit) and dark_row(bottom - 1, left, right) > line:
            bottom -= 1; changed = True
        while left < w * limit and dark_col(left, top, bottom) > line:
            left += 1; changed = True
        while right - 1 > w * (1 - limit) and dark_col(right - 1, top, bottom) > line:
            right -= 1; changed = True
        if not changed:
            break
    if (top, bottom, left, right) == (0, h, 0, w):
        return g
    g = g.crop((left, top, right, bottom))
    # Antialiased corners of a rounded frame are left as specks at the very edge: whiten a thin margin.
    m = 2
    inner = g.crop((m, m, g.width - m, g.height - m)) if g.width > 4 * m and g.height > 4 * m else g
    return ImageOps.expand(inner, border=m if inner is not g else 0, fill=255)


def _cumsum(xs: list[int]) -> list[int]:
    out, s = [], 0
    for x in xs:
        s += x
        out.append(s)
    return out


class TesseractOCR:
    name = "tesseract"

    def __init__(self, binary: str = "tesseract", timeout_s: float = 10.0):
        self.binary, self.timeout_s = binary, timeout_s

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def read(self, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
        buf = io.BytesIO()
        prepare(image).save(buf, format="PNG")
        cmd = [self.binary, "stdin", "stdout", "--psm", "7" if single_line else "6", "-l", "+".join(langs), "tsv"]
        out = subprocess.run(cmd, input=buf.getvalue(), capture_output=True, timeout=self.timeout_s, check=True).stdout
        words = []
        for row in csv.DictReader(io.StringIO(out.decode("utf-8", "replace")), delimiter="\t", quoting=csv.QUOTE_NONE):
            text = (row.get("text") or "").strip()
            if row.get("level") == "5" and text:
                words.append(Word(text, float(row.get("conf") or 0)))
        return words


class EasyOCRBackend:
    name = "easyocr"
    _LANG = {"eng": "en", "jpn": "ja"}

    def __init__(self, gpu: bool = True):
        self.gpu = gpu
        self._readers: dict[tuple[str, ...], object] = {}

    def available(self) -> bool:
        try:
            import easyocr  # noqa: F401
            return True
        except ImportError:
            return False

    def read(self, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
        import easyocr
        import numpy as np
        key = tuple(self._LANG.get(l, l) for l in langs)
        if key not in self._readers:
            self._readers[key] = easyocr.Reader(list(key), gpu=self.gpu, verbose=False)
        res = self._readers[key].readtext(np.array(prepare(image)), detail=1, paragraph=False)
        return [Word(w, c * 100) for text_box, text, c in res for w in text.split()]


def find_tessdata() -> str | None:
    """Folder holding eng.traineddata: $TESSDATA_PREFIX, then the conda env, then system locations."""
    import glob
    import os
    import sys
    cands = [os.environ.get("TESSDATA_PREFIX", ""),
             os.path.join(sys.prefix, "share", "tessdata"), os.path.join(sys.prefix, "share", "tesseract-ocr", "tessdata")]
    cands += sorted(glob.glob("/usr/share/tesseract-ocr/*/tessdata"), reverse=True)
    cands += ["/usr/share/tessdata", "/usr/local/share/tessdata", "/opt/homebrew/share/tessdata"]
    for c in cands:
        if c and os.path.isfile(os.path.join(c, "eng.traineddata")):
            return c.rstrip("/") + "/"
    return None


class TesserocrOCR:
    """Tesseract through its C API (tesserocr): the engine and language data stay loaded, so a short label costs
    about 10 ms instead of the ~100 ms of starting the CLI. Same reading and confidences as TesseractOCR."""
    name = "tesserocr"

    def __init__(self, tessdata: str | None = None):
        self.tessdata = tessdata
        self._apis: dict[tuple, object] = {}
        self._lock = threading.Lock()

    def available(self) -> bool:
        try:
            import tesserocr  # noqa: F401
        except ImportError:
            return False
        return (self.tessdata or find_tessdata()) is not None

    def _api(self, langs: list[str], single_line: bool):
        import tesserocr
        key = (tuple(langs), single_line)
        if key not in self._apis:
            path = self.tessdata or find_tessdata()
            if path is None:
                raise RuntimeError("Tesseract language data not found: set TESSDATA_PREFIX to the tessdata folder")
            self._apis[key] = tesserocr.PyTessBaseAPI(path=path, lang="+".join(langs),
                                                      psm=tesserocr.PSM.SINGLE_LINE if single_line else tesserocr.PSM.SINGLE_BLOCK)
        return self._apis[key]

    def read(self, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
        import tesserocr
        img = prepare(image)
        with self._lock:
            api = self._api(langs, single_line)
            api.SetImage(img)
            api.Recognize()
            words, it = [], api.GetIterator()
            level = tesserocr.RIL.WORD
            if it is None:
                return []
            for r in tesserocr.iterate_level(it, level):
                try:
                    text = (r.GetUTF8Text(level) or "").strip()
                except RuntimeError:          # "No text returned": an empty word box
                    continue
                if text:
                    words.append(Word(text, float(r.Confidence(level))))
        return words


def split_lines(g: Image.Image, ink: int = 160, min_gap: int = 3, min_height: int = 6) -> list[Image.Image]:
    """Text lines of a prepared (dark-on-light) crop, by horizontal projection of ink rows."""
    w, h = g.size
    px = g.load()
    rows = [any(px[x, y] < ink for x in range(0, w, 2)) for y in range(h)]
    lines, start, gap = [], None, 0
    for y, on in enumerate(rows + [False] * (min_gap + 1)):
        if on:
            if start is None:
                start = y
            gap = 0
        elif start is not None:
            gap += 1
            if gap > min_gap:
                end = y - gap + 1
                if end - start >= min_height:
                    lines.append(g.crop((0, max(0, start - 4), w, min(h, end + 4))))
                start, gap = None, 0
    return lines or [g]


def ink_lines(image: Image.Image, thr: int = 60, pad: float = 0.3, min_gap: int = 3,
              min_height: int = 6) -> list[Image.Image]:
    """Text lines of a control crop, in colour, each cropped tight to its ink with a margin of `pad` x line height.

    Ink is any pixel far (summed RGB distance > `thr`) from the crop's median colour, i.e. its background. A border
    or focus ring (edge rows/columns in the outer quarter that are more than half ink) is not ink. Lines are split
    at runs of more than `min_gap` empty rows; lines shorter than `min_height` px are dropped."""
    import numpy as np
    a = np.asarray(image.convert("RGB")).astype(np.int16)
    h, w = a.shape[:2]
    if h == 0 or w == 0:
        return []
    bg = np.median(a.reshape(-1, 3), axis=0)
    m = np.abs(a - bg).sum(2) > thr
    rows, cols = m.mean(1), m.mean(0)
    edge_r = np.r_[np.arange(int(h * .25)), np.arange(h - int(h * .25), h)]
    edge_c = np.r_[np.arange(int(w * .25)), np.arange(w - int(w * .25), w)]
    m[edge_r[rows[edge_r] > .5], :] = False
    m[:, edge_c[cols[edge_c] > .5]] = False
    on = m.any(1)
    spans, start, gap = [], None, 0
    for y, v in enumerate(list(on) + [False] * (min_gap + 1)):
        if v:
            start = y if start is None else start
            gap = 0
        elif start is not None:
            gap += 1
            if gap > min_gap:
                end = y - gap + 1
                if end - start >= min_height:
                    spans.append((start, end))
                start, gap = None, 0
    rgb = image.convert("RGB")
    out = []
    mid = slice(int(w * .25), w - int(w * .25))
    for y0, y1 in spans:
        cols_on = m[y0:y1].any(0)
        # Rounded corners (page background, or a border's anti-aliased corners) are a short run of ink near the
        # crop's top or bottom, at both sides and not in the middle: not text, and reading them would cost a run.
        q = max(1, int(w * .25))
        if ((y1 <= h * .3 or y0 >= h * .7) and not cols_on[mid].any()
                and cols_on[:q].any() and cols_on[-q:].any()):
            continue
        xs = np.where(cols_on)[0]
        p = max(2, int((y1 - y0) * pad))
        out.append(rgb.crop((max(0, int(xs[0]) - p), max(0, y0 - p), min(w, int(xs[-1]) + 1 + p), min(h, y1 + p))))
    return out


class RapidOCRBackend:
    """PP-OCR text recognition through ONNX Runtime (RapidOCR), recognition only: the crop is already the control,
    so no detector runs: ~9 ms per line with ONNX Runtime on 4 CPU threads, ~23 ms on one. The model reads Latin
    and Chinese (and Japanese kanji) with one network.

    Input: each text line of the crop in colour (not Tesseract's binarised `prepare`), tight to its ink, stretched
    `stretch` x horizontally. The stretch gives the CTC decoder more time steps per character; without it the model
    drops or merges doubled letters ("cokies", "aditional"). Measured on 240 rendered button labels
    (experiments/ocr_bench.py): exact reads 234/240 untouched, 240/240 tight and stretched 1.25x.

    Confidence: a word's confidence is its least confident character's probability x 100, so one doubtful glyph
    makes the word doubtful rather than being averaged away over the line."""
    name = "rapidocr"

    def __init__(self, stretch: float = 1.25, **params):
        self.stretch = stretch
        self.params = params
        self._engine = None
        self._lock = threading.Lock()

    def available(self) -> bool:
        try:
            import rapidocr  # noqa: F401
            import onnxruntime  # noqa: F401
            return True
        except ImportError:
            return False

    def _get(self):
        if self._engine is None:
            import logging
            logging.getLogger("RapidOCR").setLevel(logging.WARNING)
            from rapidocr import RapidOCR
            logging.getLogger("RapidOCR").setLevel(logging.WARNING)
            self._engine = RapidOCR(params={"Global.log_level": "warning",
                                            "EngineConfig.onnxruntime.enable_cpu_mem_arena": True, **self.params})
        return self._engine

    def warm(self) -> None:
        """Load the model and run it once (the first run of ONNX Runtime is ~10x slower than later ones)."""
        import numpy as np
        with self._lock:
            eng = self._get()
            eng(np.full((48, 160, 3), 255, np.uint8), use_det=False, use_cls=False, use_rec=True)

    def read(self, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
        import numpy as np
        lines = ink_lines(image)
        words: list[Word] = []
        with self._lock:
            eng = self._get()
            for line in lines:
                if self.stretch != 1:
                    line = line.resize((max(1, round(line.width * self.stretch)), line.height), Image.BICUBIC)
                r = eng(np.asarray(line), use_det=False, use_cls=False, use_rec=True, return_word_box=True)
                infos = getattr(r, "word_results", None) or ()
                for k, (text, score) in enumerate(zip(r.txts or (), r.scores or ())):
                    confs = list(getattr(infos[k], "confs", None) or []) if k < len(infos) else []
                    words += _split_scored(text, confs if len(confs) == len(text) else [score] * len(text))
        return words


def _split_scored(text: str, confs: list[float]) -> list[Word]:
    """Words of a recognised line, each scored by its least confident character."""
    out, cur, low = [], [], 1.0

    def flush():
        nonlocal cur, low
        if cur:
            out.append(Word("".join(cur), round(low * 100, 1)))
        cur, low = [], 1.0

    for ch, c in zip(text + " ", list(confs) + [1.0]):
        if ch.isspace():
            flush()
        elif unicodedata.category(ch) == "So":   # an icon glyph (star, arrow, emoji) is a word of its own
            flush()
            out.append(Word(ch, round(float(c) * 100, 1)))
        else:
            cur.append(ch)
            low = min(low, float(c))
    return out


class NullOCR:
    """No OCR: stage 3 reports UNVERIFIABLE and the policy decides."""
    name = "none"

    def available(self) -> bool:
        return False

    def read(self, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
        return []


def default_backend() -> OCRBackend:
    """The fastest installed backend that reads labels reliably: RapidOCR (pip install cgpa[fastocr]), then Tesseract
    in-process (tesserocr), then the Tesseract CLI. With none installed, stage 3 reports UNVERIFIABLE.
    CGPA_OCR=<name> (rapidocr, tesserocr, tesseract, easyocr, none) picks one explicitly."""
    import os
    backends = {"rapidocr": RapidOCRBackend, "tesserocr": TesserocrOCR, "tesseract": TesseractOCR,
                "easyocr": EasyOCRBackend, "none": NullOCR}
    want = os.environ.get("CGPA_OCR", "").strip().lower()
    if want:
        if want not in backends:
            raise ValueError(f"CGPA_OCR={want!r}: choose one of {', '.join(backends)}")
        b = backends[want]()
        if want != "none" and not b.available():
            raise RuntimeError(f"CGPA_OCR={want} but that backend is not installed")
        return b
    for cls in (RapidOCRBackend, TesserocrOCR, TesseractOCR):
        if cls.name not in _SHARED:
            b = cls()
            if not b.available():
                continue
            _SHARED[cls.name] = b      # one loaded model per process, shared by every Guard (reads are locked)
        return _SHARED[cls.name]
    return NullOCR()


_SHARED: dict[str, OCRBackend] = {}


async def read_async(backend: OCRBackend, image: Image.Image, langs: list[str], single_line: bool) -> list[Word]:
    return await asyncio.to_thread(backend.read, image, langs, single_line)
