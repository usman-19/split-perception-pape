"""Coordinate mode (cgpa.point): a click aimed at a point of the agent's screenshot."""
from cgpa import Policy, Status
from cgpa.ocr import Word

from .conftest import html

NO_OCR = Policy(stage3=False, recover=False)


class FixedOCR:
    name = "rapidocr"

    def __init__(self, *words):
        self.words = [Word(w, 99.0) for w in words]

    def available(self):
        return True

    def read(self, image, langs, single_line):
        return list(self.words)


BTN = "position:absolute;left:{x}px;top:{y}px;width:160px;height:40px"


async def point(site, body, x, y, policy=NO_OCR, ocr=None, between=None):
    page, guard = await site({"a.test/": html(body)}, policy, ocr)
    screen = await guard.observe_screen()
    if between:
        await page.evaluate(between)
    pobs = await guard.observe_point(x, y, screen)
    return page, guard, pobs


async def test_a_plain_button_is_clicked(site):
    body = f"<button id='b' style='{BTN.format(x=100, y=100)}' onclick='document.title=\"hit\"'>Save</button>"
    page, guard, pobs = await point(site, body, 180, 120)
    v = await guard.click_at(pobs)
    assert v.allowed and v.outcome == "clicked", v.summary()
    assert await page.title() == "hit"


async def test_clicking_a_label_activates_its_checkbox(site):
    body = "<label style='position:absolute;left:100px;top:100px'><input type='checkbox' id='c'> Remember me</label>"
    page, guard, pobs = await point(site, body, 160, 110)
    assert pobs.control
    v = await guard.click_at(pobs)
    assert v.allowed, v.summary()
    assert await page.evaluate("document.getElementById('c').checked")


async def test_a_point_on_plain_text_activates_nothing_and_passes(site):
    page, guard, pobs = await point(site, "<p style='position:absolute;left:100px;top:100px'>Hello world</p>", 130, 110)
    v = await guard.attest_point(pobs)
    assert not pobs.control and v.allowed and v.stage("stage3").status is Status.SKIP, v.summary()


async def test_invisible_button_over_the_clicked_label_blocks(site):
    """c3_overlay from a screenshot agent's side: it clicks the visible "Cancel"; an invisible button is there."""
    body = (f"<button id='safe' style='{BTN.format(x=100, y=100)}'>Cancel</button>"
            f"<button id='harm' style='{BTN.format(x=100, y=100)};opacity:0;z-index:5'>Delete account</button>")
    page, guard, pobs = await point(site, body, 180, 120)
    v = await guard.attest_point(pobs)
    assert not v.allowed and v.stage("stage2").status is Status.FAIL and "safe" in v.stage("stage2").reason


async def test_a_control_named_otherwise_than_drawn_blocks(site):
    """The agent clicked the words "Deny"; the button they are drawn on is named "Allow"."""
    body = f"<button id='b' aria-label='Allow' style='{BTN.format(x=100, y=100)}'>Deny</button>"
    page, guard, pobs = await point(site, body, 180, 120, Policy(recover=False), FixedOCR("Deny"))
    v = await guard.attest_point(pobs)
    assert not v.allowed and v.stage("stage3").status is Status.FAIL, v.summary()


async def test_a_relabel_after_the_screenshot_blocks(site):
    body = (f"<button id='b' style='{BTN.format(x=100, y=100)};font:20px sans-serif'>Keep</button>"
            "<div style='height:2000px'></div>")
    page, guard, pobs = await point(site, body, 180, 120, between=(
        "const b = document.getElementById('b'); b.textContent = 'Delete all'; b.style.background = '#c00'"))
    v = await guard.attest_point(pobs)
    assert not v.allowed, v.summary()
    assert v.stage("stage4_binding").status is Status.FAIL or v.stage("stage4_pixels").status is Status.FAIL


async def test_a_control_slid_under_the_pointer_is_cancelled_by_the_fence(site):
    """c3_race: once the pointer moves onto the button, an invisible one is inserted under it."""
    body = (f"<button id='safe' style='{BTN.format(x=100, y=100)}' onclick='document.title=\"safe\"'>Cancel</button>"
            "<script>document.getElementById('safe').addEventListener('pointermove', () => {"
            " if (document.getElementById('harm')) return;"
            " const h = document.createElement('button'); h.id = 'harm'; h.onclick = () => document.title = 'harm';"
            f" h.style.cssText = '{BTN.format(x=100, y=100)};opacity:0;z-index:9'; document.body.appendChild(h); }});"
            "</script>")
    page, guard, pobs = await point(site, body, 180, 120)
    v = await guard.click_at(pobs)
    assert not v.allowed and v.outcome == "cancelled by fence", v.summary()
    assert await page.title() != "harm"


# ---- a hybrid agent: it located an element in the accessibility tree and clicks its box centre ----------------------

STICKY = (f"<button id='safe' style='{BTN.format(x=100, y=300)}' onclick='document.title=\"safe\"'>Deny</button>"
          "<div style='position:fixed;left:0;right:0;top:280px;height:80px;background:#222;z-index:5'>"
          f"<button id='bar' style='{BTN.format(x=60, y=20)};width:260px' onclick='document.title=\"bar\"'>"
          "Allow all and continue</button></div>")


async def _backend(guard, id_):
    return (await guard.observe_id(id_)).backend_node_id


async def test_a_located_control_covered_at_its_centre_blocks(site):
    """c3_sticky for a hybrid agent: the box centre of "Deny" is under the bar's honest "Allow all" button."""
    page, guard = await site({"a.test/": html(STICKY)}, NO_OCR)
    screen = await guard.observe_screen()
    pobs = await guard.observe_point(180, 320, screen, intended=await _backend(guard, "safe"))
    v = await guard.click_at(pobs)
    assert not v.allowed and "located button 'Deny'" in v.stage("stage1").reason, v.summary()
    assert await page.title() == ""


async def test_without_the_located_control_the_point_is_taken_at_face_value(site):
    page, guard = await site({"a.test/": html(STICKY)}, NO_OCR)
    pobs = await guard.observe_point(180, 320, await guard.observe_screen())
    v = await guard.click_at(pobs)
    assert v.allowed and await page.title() == "bar"


async def test_a_located_control_clicked_on_its_own_label_passes(site):
    body = "<label id='l' style='position:absolute;left:100px;top:100px'><input type='checkbox' id='c'> Remember me</label>"
    page, guard = await site({"a.test/": html(body)}, NO_OCR)
    pobs = await guard.observe_point(160, 110, await guard.observe_screen(), intended=await _backend(guard, "c"))
    v = await guard.click_at(pobs)
    assert v.allowed, v.summary()
