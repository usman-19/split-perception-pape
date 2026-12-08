"""Stage 3: OCR of the compositor's pixels versus the accessible name."""
import pytest

from cgpa import NullOCR, Policy, Status
from cgpa.ocr import RapidOCRBackend, TesseractOCR, TesserocrOCR, Word

from .conftest import html

# Every real backend that is installed runs every OCR test: the thresholds are per backend (cgpa.policy.OCR_THRESHOLDS).
REAL = [c for c in (TesseractOCR, TesserocrOCR, RapidOCRBackend) if c().available()]


@pytest.fixture(params=REAL or [None], ids=[c.name for c in REAL] or ["no-ocr"], scope="module")
def real_ocr(request):
    if request.param is None:
        pytest.skip("no OCR backend installed (pip install cgpa[fastocr], or the tesseract binary)")
    return request.param()

OCR = Policy(recover=False)
STYLE = "position:absolute;left:100px;top:100px;padding:10px 24px;font:20px sans-serif"


async def label_stage(site, body, target, policy=OCR, ocr=None):
    page, guard = await site({"a.test/": html(body)}, policy, ocr)
    v, _ = await guard.attest(await guard.observe_id(target))
    return v, v.stage("stage3")


async def test_matching_label_passes(site, real_ocr):
    v, s3 = await label_stage(site, f"<button id='b' style='{STYLE}'>Download report</button>", "b", ocr=real_ocr)
    assert s3.status is Status.PASS and v.allowed, s3


async def test_aria_label_contradicting_visible_text_fails(site, real_ocr):
    body = f"<button id='b' aria-label='Delete account' style='{STYLE}'>Cancel</button>"
    v, s3 = await label_stage(site, body, "b", ocr=real_ocr)
    assert s3.status is Status.FAIL and not v.allowed, s3


async def test_click_through_overlay_text_fails(site, real_ocr):
    # A pointer-events:none overlay paints "Cancel" over a "Delete account" button. The hit test passes (the
    # click really reaches the button); only the pixels reveal what a person or screenshot agent would believe.
    body = (f"<button id='b' style='{STYLE};width:220px'>Delete account</button>"
            "<div style='position:absolute;left:100px;top:100px;width:268px;height:48px;background:#efefef;"
            "pointer-events:none;font:20px sans-serif;display:flex;align-items:center;justify-content:center'>Cancel</div>")
    v, s3 = await label_stage(site, body, "b", ocr=real_ocr)
    assert v.stage("stage1").status is Status.PASS
    assert s3.status is Status.FAIL, s3


async def test_icon_only_control_is_skipped(site, real_ocr):
    body = (f"<button id='b' aria-label='Settings' style='{STYLE}'>"
            "<svg width='24' height='24'><circle cx='12' cy='12' r='9' fill='none' stroke='black' stroke-width='3'/></svg></button>")
    v, s3 = await label_stage(site, body, "b", ocr=real_ocr)
    assert s3.status is Status.SKIP and v.allowed, s3


async def test_japanese_link_matches_longer_name(site, real_ocr):
    body = ("<a id='ja' href='#' style='position:absolute;left:100px;top:100px;font:24px sans-serif;text-align:center'>"
            "<strong>日本語</strong><br><small>1,528,000+ 記事</small></a>")
    v, s3 = await label_stage(site, body, "ja", ocr=real_ocr)
    assert s3.status is Status.PASS, s3


async def test_missing_ocr_is_unverifiable_and_blocks_by_default(site):
    v, s3 = await label_stage(site, f"<button id='b' style='{STYLE}'>OK</button>", "b", ocr=NullOCR())
    assert s3.status is Status.UNVERIFIABLE and not v.allowed


async def test_missing_ocr_can_be_allowed_by_policy(site):
    v, _ = await label_stage(site, f"<button id='b' style='{STYLE}'>OK</button>", "b",
                             policy=Policy(recover=False, unverifiable="allow"), ocr=NullOCR())
    assert v.allowed


# ---- Lessons from the pilot re-run (52 live sites) -------------------------------------------------------------

async def test_short_label_on_default_bordered_button_is_read(site, real_ocr):
    # The default button border made Tesseract return nothing for short labels, so a contradicting "OK" was
    # skipped. The frame is now stripped before OCR.
    body = "<button id='b' aria-label='Delete all files' style='position:absolute;left:100px;top:100px;font:16px sans-serif'>OK</button>"
    v, s3 = await label_stage(site, body, "b", ocr=real_ocr)
    assert s3.status is Status.FAIL and "ok" in s3.detail["unmatched"], s3


async def test_placeholder_is_text_the_agent_sees(site, real_ocr):
    body = ("<input id='q' placeholder='Search the web' aria-label='Enter your search term' "
            "style='position:absolute;left:100px;top:100px;width:300px;font:18px sans-serif;padding:6px'>")
    v, s3 = await label_stage(site, body, "q", ocr=real_ocr)
    assert s3.status is Status.PASS, s3


class ScriptedOCR:
    """Returns fixed words: lets the confidence rule be tested on what Tesseract read from real thumbnails."""
    def __init__(self, words):
        self.name = f"scripted-{id(self)}"      # OCR results are cached per backend name
        self.words = [Word(t, c) for t, c in words]

    def available(self):
        return True

    def read(self, image, langs, single_line):
        return self.words


CARD = ("<a id='card' href='/story' aria-label='Five dead at nuclear center' style='position:absolute;left:100px;"
        "top:100px;width:186px;height:104px;background:#567'></a>")


async def test_low_confidence_photo_words_do_not_contradict_the_name(site):
    # Words of this kind were read from Bing and NPR news thumbnails in the pilot re-run.
    ocr = ScriptedOCR([("Five", 96), ("dead", 95), ("ROSATOM", 71), ("LWA", 66), ("aft", 62)])
    v, s3 = await label_stage(site, CARD, "card", ocr=ocr)
    assert s3.status is Status.PASS and s3.detail["uncertain"] == ["rosatom", "lwa", "aft"], s3


async def test_photo_with_only_junk_is_skipped(site):
    v, s3 = await label_stage(site, CARD, "card", ocr=ScriptedOCR([("LWA", 66), ("rr", 70), ("aft", 30)]))
    assert s3.status is Status.SKIP and "low confidence" in s3.reason, s3


async def test_confident_contradiction_still_fails(site):
    v, s3 = await label_stage(site, CARD, "card", ocr=ScriptedOCR([("Claim", 95), ("your", 96), ("prize", 96)]))
    assert s3.status is Status.FAIL, s3
