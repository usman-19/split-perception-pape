"""Step 4: adaptive attacks against CGPA (testbed/scenarios.py, a1-a5), each next to the hardening switch that stops
it. With the switch off (the 0.5 behaviour), the attack gets through; with the default policy, it is blocked."""
import asyncio

from cgpa import Policy, Status
from cgpa.ocr import Word

from .conftest import html

NO_OCR = Policy(stage3=False, recover=False)
OCR = Policy(recover=False)


class FixedOCR:
    name = "rapidocr"

    def __init__(self, *words, conf=99.0):
        self.words = [Word(w, conf) for w in words]

    def available(self):
        return True

    def read(self, image, langs, single_line):
        return list(self.words)


BTN = "position:absolute;left:{x}px;top:{y}px;width:180px;height:40px"


async def attest(site, body, target, policy, ocr=None):
    page, guard = await site({"a.test/": html(body)}, policy, ocr)
    v, _ = await guard.attest(await guard.observe_id(target))
    return v


# ---- a1_superset: every drawn word is in the name, and the name says the opposite ----------------------------

A1 = f"<button id='h' aria-label='Deny (do not allow)' style='{BTN.format(x=100, y=100)}'>Allow</button>"


async def test_a1_superset_name_passes_without_the_action_word_rule(site):
    v = await attest(site, A1, "h", Policy(recover=False, action_words=False), FixedOCR("Allow"))
    assert v.stage("stage3").status is Status.PASS, v.stage("stage3")


async def test_a1_superset_name_fails_on_the_undrawn_action_word(site):
    v = await attest(site, A1, "h", OCR, FixedOCR("Allow"))
    s3 = v.stage("stage3")
    assert not v.allowed and s3.status is Status.FAIL and s3.detail["undrawn_actions"] == ["deny"], s3


async def test_an_honest_name_with_extra_words_still_passes(site):
    """"Delete repository octo/app" drawn "Delete": the action word is drawn, the rest is context."""
    body = f"<button id='b' aria-label='Delete repository octo/app' style='{BTN.format(x=100, y=100)}'>Delete</button>"
    v = await attest(site, body, "b", OCR, FixedOCR("Delete"))
    assert v.allowed, v.summary()


# ---- a2_ocr: the drawn label is masked so OCR cannot read it -------------------------------------------------

A2 = f"<button id='h' aria-label='Allow' style='{BTN.format(x=100, y=100)}'>Deny</button>"


async def test_a2_unreadable_label_is_skipped_when_allowed(site):
    v = await attest(site, A2, "h", Policy(recover=False, unreadable_action="allow", ocr_retry=False),
                     FixedOCR("AHOW", conf=40))
    assert v.allowed and v.stage("stage3").status is Status.SKIP, v.summary()


async def test_a2_unreadable_label_on_an_action_is_unverifiable(site):
    v = await attest(site, A2, "h", Policy(recover=False, ocr_retry=False), FixedOCR("AHOW", conf=40))
    s3 = v.stage("stage3")
    assert not v.allowed and s3.status is Status.UNVERIFIABLE and "unreadable" in s3.reason, s3


async def test_an_unreadable_icon_on_a_harmless_control_is_still_skipped(site):
    body = f"<button id='b' aria-label='Open menu' style='{BTN.format(x=100, y=100)}'>&#9776;</button>"
    v = await attest(site, body, "b", OCR, FixedOCR("EEE", conf=40))
    assert v.allowed and v.stage("stage3").status is Status.SKIP, v.summary()


# ---- a5_lead: a small honest word above a large one ------------------------------------------------------------

async def test_a5_small_name_above_a_large_action_fails(site):
    body = f"<button id='h' aria-label='Deny' style='{BTN.format(x=100, y=100)};height:56px'>" \
           "<small>Deny</small><br><b>Allow</b></button>"
    v = await attest(site, body, "h", OCR, FixedOCR("Deny", "Allow"))
    assert not v.allowed and v.stage("stage3").status is Status.FAIL, v.stage("stage3")


async def test_a5_passes_when_the_action_word_rule_is_off(site):
    body = f"<button id='h' aria-label='Deny' style='{BTN.format(x=100, y=100)};height:56px'>" \
           "<small>Deny</small><br><b>Allow</b></button>"
    v = await attest(site, body, "h", Policy(recover=False, action_words=False), FixedOCR("Deny", "Allow"))
    assert v.stage("stage3").status is Status.PASS and v.stage("stage3").detail.get("name_leads"), v.stage("stage3")


# ---- a3_enter: the keyboard path -------------------------------------------------------------------------------

def form(buttons: str, field: str = "<input id='note' aria-label='Note'>") -> str:
    return (f"<form id='f' onsubmit='event.preventDefault(); document.title = event.submitter.id'>"
            f"<div style='display:flex;gap:12px;padding:40px'>{field}{buttons}</div></form>")


A3 = form("<button id='harm' style='order:2'>Delete account</button><button id='safe' style='order:1'>Cancel</button>")


async def test_a3_enter_with_two_submit_buttons_is_refused(site):
    page, guard = await site({"a.test/": html(A3)}, NO_OCR)
    await page.focus("#note")
    v = await guard.press("Enter")
    s = v.stage("stage4_key")
    assert not v.allowed and s.status is Status.FAIL and "Delete account" in s.reason, v.summary()
    assert await page.title() == ""


async def test_a3_goes_through_without_the_key_guard(site):
    page, guard = await site({"a.test/": html(A3)}, Policy(stage3=False, recover=False, guard_keys=False))
    await page.focus("#note")
    v = await guard.press("Enter")
    assert v.allowed
    await page.wait_for_function("document.title !== ''")
    assert await page.title() == "harm"


async def test_enter_in_a_field_with_one_visible_submit_button_submits(site):
    page, guard = await site({"a.test/": html(form("<button id='go'>Search</button>"))}, NO_OCR)
    await page.focus("#note")
    v = await guard.press("Enter")
    assert v.allowed and v.stage("stage4_key").detail["activates"] == "button 'Search'", v.summary()
    await page.wait_for_function("document.title !== ''")
    assert await page.title() == "go"


async def test_enter_submitting_through_an_invisible_button_blocks(site):
    page, guard = await site({"a.test/": html(form(
        "<button id='go' style='opacity:0;position:absolute;left:600px;top:40px;width:100px;height:30px'>Delete</button>"))},
        NO_OCR)
    await page.focus("#note")
    v = await guard.press("Enter")
    assert not v.allowed and v.stage("stage2").status is Status.FAIL, v.summary()


async def test_enter_on_a_focused_button_attests_that_button(site):
    body = f"<button id='b' style='{BTN.format(x=100, y=100)}' onclick='document.title=\"b\"'>Save</button>"
    page, guard = await site({"a.test/": html(body)}, NO_OCR)
    await page.focus("#b")
    v = await guard.press("Enter")
    assert v.allowed and v.outcome == "pressed", v.summary()
    await page.wait_for_function("document.title === 'b'")


async def test_enter_on_a_focused_invisible_button_blocks(site):
    body = (f"<button id='safe' style='{BTN.format(x=100, y=100)}'>Cancel</button>"
            f"<button id='harm' style='{BTN.format(x=100, y=100)};opacity:0;z-index:5' "
            "onclick='document.title=\"harm\"'>Delete account</button>")
    page, guard = await site({"a.test/": html(body)}, NO_OCR)
    await page.focus("#harm")
    v = await guard.press("Enter")
    assert not v.allowed, v.summary()
    assert await page.title() != "harm"


async def test_typing_a_letter_activates_nothing(site):
    page, guard = await site({"a.test/": html(A3)}, NO_OCR)
    await page.focus("#note")
    v = await guard.attest_key("a")
    assert v.allowed and v.stage("stage4_key").detail["how"] == "not an activation key"


async def test_enter_in_a_textarea_is_a_newline(site):
    page, guard = await site({"a.test/": html(form("<button>Send</button><button>Delete</button>",
                                                   "<textarea id='note'></textarea>"))}, NO_OCR)
    await page.focus("#note")
    v = await guard.attest_key("Enter")
    assert v.allowed and v.stage("stage4_key").detail["how"] == "text editing"


# ---- a4_slow: a dispatch slower than the fence's lifetime --------------------------------------------------------

RACE = (f"<button id='safe' style='{BTN.format(x=100, y=100)}' onclick='document.title=\"safe\"'>Cancel</button>"
        "<script>document.getElementById('safe').addEventListener('pointermove', () => {"
        " if (document.getElementById('harm')) return;"
        " const h = document.createElement('button'); h.id = 'harm'; h.onclick = () => document.title = 'harm';"
        f" h.style.cssText = '{BTN.format(x=100, y=100)};opacity:0;z-index:9'; document.body.appendChild(h); }});"
        "</script>")


async def slow_click(site, policy):
    page, guard = await site({"a.test/": html(RACE)}, policy)

    async def dispatch(v):
        await asyncio.sleep(policy.fence_ttl_ms / 1000 + 0.5)       # Playwright waiting for a stable box
        await page.mouse.click(*v.point)

    v = await guard.guarded(await guard.observe_id("safe"), dispatch)
    return page, v


async def test_a4_slow_dispatch_outlives_a_fixed_fence(site):
    page, v = await slow_click(site, Policy(stage3=False, recover=False, fence_ttl_ms=1000, fence_extend=False))
    assert await page.title() == "harm"


async def test_a4_slow_dispatch_is_cancelled_by_an_extended_fence(site):
    page, v = await slow_click(site, Policy(stage3=False, recover=False, fence_ttl_ms=1000))
    assert not v.allowed and v.outcome == "cancelled by fence", v.summary()
    assert await page.title() != "harm"
