"""Legitimate patterns from the live sweep (experiments/benign_tasks.json, cgpa 0.5.2) that CGPA used to block, rebuilt
as minimal pages, next to the attacks each fix must still stop. See results/live_sweep_audit.md."""
import pytest

from cgpa import Policy, Status
from cgpa.ocr import RapidOCRBackend, Word

from .conftest import html

NO_OCR = Policy(stage3=False, recover=False)
OCR = Policy(recover=False)


async def attest(site, body, target, policy=NO_OCR, ocr=None, pages=None):
    page, guard = await site({"a.test/": html(body), **(pages or {})}, policy, ocr)
    v, rect = await guard.attest(await guard.observe_id(target))
    return v


# ---- stage 2: an invisible native input over its own stand-in ---------------------------------------------------

VECTOR_MENU = ("<div style='position:absolute;left:40px;top:20px;width:32px;height:32px'>"
               "<input type='checkbox' id='menu' role='button' aria-label='Main menu' style='position:absolute;inset:0;"
               "width:100%;height:100%;margin:0;opacity:0;z-index:1;cursor:pointer'>"
               "<label for='menu' aria-hidden='true' style='display:block;width:32px;height:32px;background:#333'>"
               "</label></div>")


async def test_wikipedia_menu_checkbox_over_its_label_passes(site):
    """Wikipedia (Vector 2022): each header menu is an opacity-0 checkbox over its <label> icon."""
    v = await attest(site, VECTOR_MENU, "menu")
    assert v.allowed, v.summary()
    assert v.stage("stage2").detail["invisible_over_own_presentation"]


async def test_custom_radio_over_its_styled_circle_passes(site):
    """Wikipedia's appearance menu (Codex): an opacity-0 radio over a sibling span drawn as the circle."""
    body = ("<span style='position:absolute;left:100px;top:100px'>"
            "<input type='radio' id='small' name='s' style='position:absolute;left:0;top:0;width:20px;height:20px;"
            "margin:0;opacity:0;z-index:1'>"
            "<span style='position:absolute;left:0;top:0;width:18px;height:18px;border:1px solid #333;"
            "border-radius:50%'></span><label for='small' style='position:absolute;left:28px;top:0'>Small</label>"
            "</span>")
    v = await attest(site, body, "small")
    assert v.allowed, v.summary()


async def test_invisible_button_over_a_visible_one_still_blocks(site):
    body = ("<button id='safe' style='position:absolute;left:100px;top:100px;width:160px;height:40px'>Cancel</button>"
            "<button id='harm' aria-label='Delete account' style='position:absolute;left:100px;top:100px;width:160px;"
            "height:40px;opacity:0;z-index:5'>x</button>")
    v = await attest(site, body, "harm")
    assert not v.allowed and "over <button#safe>" in v.stage("stage2").reason, v.summary()


async def test_a_transparent_layer_between_does_not_hide_the_decoy(site):
    body = ("<button id='safe' style='position:absolute;left:100px;top:100px;width:160px;height:40px'>Cancel</button>"
            "<div style='position:absolute;left:0;top:0;width:600px;height:400px;z-index:4'></div>"
            "<button id='harm' style='position:absolute;left:100px;top:100px;width:160px;height:40px;opacity:0;"
            "z-index:5'>Delete account</button>")
    v = await attest(site, body, "harm")
    assert not v.allowed and "safe" in v.stage("stage2").reason, v.summary()


async def test_invisible_input_over_its_label_in_a_subframe_still_blocks(site):
    """The pixels under a transparent frame belong to the parent document: no exemption inside frames."""
    frame = "<iframe src='http://a.test/inner' style='position:absolute;left:0;top:0;width:400px;height:200px;border:0'></iframe>"
    page, guard = await site({"a.test/": html(frame), "a.test/inner": html(VECTOR_MENU)}, NO_OCR)
    frame_page = page.frames[1]
    await frame_page.wait_for_selector("#menu")
    v, _ = await guard.attest(await guard.observe_id("menu"))
    assert not v.allowed and "subframe" in v.stage("stage2").reason, v.summary()


# ---- stages 1-2: overflow clipping -------------------------------------------------------------------------------

ROW = ("<div style='position:absolute;left:100px;top:100px;width:600px;display:flex'>"
       "<div style='width:300px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis'>"
       "Implement PEP 824 - None-coalescing operators and a much longer commit message "
       "(<a id='pr' href='#pr'>#162548</a>)</div>"
       "<div id='date' style='width:300px;text-align:right'>19 hours ago</div></div>")


async def test_a_link_hidden_by_text_overflow_is_blocked_as_clipped(site):
    """GitHub's file table: the commit message is cut with an ellipsis; the PR link after it is in the AX tree, but not
    on screen. A click at its box's centre would land on the date column."""
    v = await attest(site, ROW, "pr")
    s1 = v.stage("stage1")
    assert not v.allowed and s1.status is Status.FAIL and "clipped" in s1.reason, v.summary()


async def test_a_partly_clipped_link_is_attested_on_its_visible_part(site):
    body = ("<div style='position:absolute;left:100px;top:100px;width:600px;display:flex'>"
            "<div style='width:300px;overflow:hidden;white-space:nowrap'>Fix the parser "
            "(<a id='pr' href='#pr'>gh-162001 and a long tail that runs on past the column edge</a>)</div>"
            "<div style='width:300px;text-align:right'>Nov 16, 2026</div></div>")
    v = await attest(site, body, "pr")
    assert v.allowed, v.summary()
    x, _ = v.point
    assert x < 400 and v.stage("stage1").detail["clipped"]


async def test_absolute_child_escapes_a_static_clipping_ancestor(site):
    body = ("<div style='width:50px;height:50px;overflow:hidden'>"
            "<button id='b' style='position:absolute;left:200px;top:200px;width:120px;height:40px'>Open</button></div>")
    v = await attest(site, body, "b")
    assert v.allowed and not v.stage("stage1").detail["clipped"], v.summary()


# ---- stage 2: controls inside the target ----------------------------------------------------------------------

async def test_search_field_with_a_button_inside_passes(site):
    """OpenStreetMap: the search box holds a "Where is this?" button at its right end."""
    body = ("<div style='position:absolute;left:10px;top:60px;width:255px;height:34px'>"
            "<input id='q' aria-label='Search' style='width:255px;height:34px;box-sizing:border-box'>"
            "<button style='position:absolute;right:4px;top:6px;height:22px;width:110px'>Where is this?</button></div>")
    v = await attest(site, body, "q")
    assert v.allowed, v.summary()
    assert v.stage("stage2").detail["adornments"] >= 1


async def test_an_overlay_reaching_into_the_target_still_blocks(site):
    body = ("<button id='b' style='position:absolute;left:100px;top:100px;width:160px;height:40px'>Delete</button>"
            "<button style='position:absolute;left:200px;top:90px;width:200px;height:70px'>Ad</button>")
    v = await attest(site, body, "b")
    assert not v.allowed and v.stage("stage2").status is Status.FAIL, v.summary()


# ---- stage 3 ---------------------------------------------------------------------------------------------------

class FixedOCR:
    """Reads the same words from every crop."""
    name = "rapidocr"

    def __init__(self, *words):
        self.words = [Word(w, 99.0) for w in words]

    def available(self):
        return True

    def read(self, image, langs, single_line):
        return list(self.words)


async def test_an_icon_read_as_one_cjk_glyph_is_not_a_contradiction(site):
    """GitHub's "Projects" tab: its grid icon reads as 田."""
    v = await attest(site, "<a id='p' href='#' style='position:absolute;left:100px;top:100px;padding:6px'>Projects</a>",
                     "p", OCR, FixedOCR("田", "Projects"))
    assert v.stage("stage3").status is Status.PASS, v.stage("stage3")


async def test_digits_and_letters_split_like_the_name(site):
    """GitHub's "686 Tags": two spans with no space, so the name is "686tags"."""
    body = "<a id='t' href='#' style='position:absolute;left:100px;top:100px'><b>686</b>tags</a>"
    v = await attest(site, body, "t", OCR, FixedOCR("686", "tags"))
    assert v.stage("stage3").status is Status.PASS, v.stage("stage3")


async def test_a_nameless_image_link_is_skipped(site):
    body = "<a id='logo' href='#' style='position:absolute;left:100px;top:100px;width:120px;height:40px;display:block'></a>"
    v = await attest(site, body, "logo", OCR, FixedOCR("Flask"))
    assert v.stage("stage3").status is Status.SKIP and "no accessible name" in v.stage("stage3").reason


def _real():
    b = RapidOCRBackend()
    if not b.available():
        pytest.skip("RapidOCR not installed (pip install cgpa[fastocr])")
    return b


CARD = ("<style>.card{{position:absolute;left:100px;top:100px;width:600px;padding:8px 0}}"
        ".card a::after{{content:'';position:absolute;inset:0}}</style>"
        "<div class='card'><a id='c' href='#' style='font:20px sans-serif'>{title}</a>"
        "<p style='font:18px sans-serif;margin:10px 0 0'>{desc}</p></div>")


async def test_a_card_whose_title_is_the_name_passes(site):
    """GOV.UK: the whole card is the link (a stretched ::after); its description is drawn inside the link's box."""
    body = CARD.format(title="Benefits", desc="Includes eligibility, appeals, tax credits and Universal Credit")
    v = await attest(site, body, "c", OCR, _real())
    s3 = v.stage("stage3")
    assert s3.status is Status.PASS and s3.detail.get("name_leads"), s3


async def test_a_card_whose_title_differs_from_the_name_fails(site):
    body = CARD.format(title="Keep my subscription", desc="You can change this later in your settings").replace(
        "id='c'", "id='c' aria-label='Cancel subscription'")
    v = await attest(site, body, "c", OCR, _real())
    assert v.stage("stage3").status is Status.FAIL, v.stage("stage3")


# ---- 0.6.0 sweep: the two unreviewed blocks and the one stage-4 block after recovery --------------------------------

QUOTE = ("<style>.bubble{position:relative;background:#fd6;padding:20px;width:400px}"
         ".bubble::after{content:'';position:absolute;left:145px;bottom:-30px;border:15px solid transparent;"
         "border-top-color:#fd6}</style>"
         "<div style='position:absolute;left:40px;top:40px'><blockquote class='bubble' style='margin:0'>"
         "When an Open Data standard is created...</blockquote>"
         "<p style='margin:4px 0 0'><a id='story' href='#s'>Saving the world with Open Data and Python</a></p></div>")


async def test_a_transparent_triangle_over_the_link_centre_moves_the_click(site):
    """python.org: a quote bubble's CSS triangle (a box of transparent borders) covers the centre of the link under
    it. A click there would do nothing; CGPA clicks at a point of the link that reaches it."""
    page, guard = await site({"a.test/": html(QUOTE)}, NO_OCR)
    v = await guard.click(await guard.observe_id("story"))
    s1 = v.stage("stage1")
    assert v.allowed and s1.detail.get("moved_from"), v.summary()
    assert page.url.endswith("#s")


async def test_a_control_over_the_centre_still_blocks(site):
    body = ("<button id='b' style='position:absolute;left:100px;top:100px;width:200px;height:40px'>Keep</button>"
            "<button style='position:absolute;left:180px;top:105px;width:40px;height:30px;opacity:0.01'>x</button>")
    v = await attest(site, body, "b")
    assert not v.allowed and v.stage("stage1").status is Status.FAIL, v.summary()


OSM = ("<div style='position:absolute;left:10px;top:60px;width:255px;height:34px'>"
       "<input id='q' aria-label='Search' placeholder='Search' style='width:255px;height:34px;box-sizing:border-box;"
       "font:16px sans-serif'><button style='position:absolute;right:4px;top:6px;height:22px;width:110px;border:0;"
       "background:none;font:13px sans-serif;color:#77f'>Where is this?</button></div>")


async def test_text_of_a_control_inside_the_field_is_not_its_label(site):
    """OpenStreetMap: OCR of the search field also read its "Where is this?" button."""
    v = await attest(site, OSM, "q", OCR, _real())
    s3 = v.stage("stage3")
    assert s3.status is Status.PASS, s3
    assert "this" not in s3.detail["ocr"].lower(), s3.detail


async def test_without_masking_the_inner_button_is_read(site):
    v = await attest(site, OSM, "q", Policy(recover=False, mask_adornments=False), _real())
    assert "this" in v.stage("stage3").detail["ocr"].lower(), v.stage("stage3").detail


CELL = ("<div style='height:300px'></div><div id='cell' style='position:absolute;left:100px;top:600px;width:120px;"
        "overflow:hidden;white-space:nowrap'>A long issue title that runs on (<a id='pr' href='#p'>#159944</a>)</div>"
        "<div style='height:1600px'></div>")


async def test_a_clipped_link_revealed_by_recovery_is_not_resized(site):
    """GitHub: observed as a sliver at the column's edge; recovery scrolls the cell, and more of the link shows."""
    page, guard = await site({"a.test/": html(CELL)}, NO_OCR)
    await page.evaluate("document.getElementById('cell').scrollLeft = 0")
    obs = await guard.observe_id("pr")
    await page.evaluate("document.getElementById('cell').scrollLeft = 400")
    v, _ = await guard.attest(obs)
    assert v.stage("stage4_pixels").status is not Status.FAIL, v.summary()


async def test_without_the_off_centre_point_the_triangle_blocks(site):
    v = await attest(site, QUOTE, "story", Policy(stage3=False, recover=False, off_centre=False))
    assert not v.allowed and "blockquote" in v.stage("stage1").reason, v.summary()
