"""Stages 1-2: activation identity across decorations, shadow roots and iframes; occlusion; opacity; recovery."""
from cgpa import Policy, Status

from .conftest import html

NO_RECOVER = Policy(stage3=False, recover=False)
BTN = "position:absolute;left:{x}px;top:{y}px;width:{w}px;height:{h}px"


def btn(id_, x=100, y=100, w=160, h=40, text="Delete", extra=""):
    return f"<button id='{id_}' style='{BTN.format(x=x, y=y, w=w, h=h)};{extra}'>{text}</button>"


async def attest(site, body, target, policy=NO_RECOVER, pages=None):
    page, guard = await site({"a.test/": html(body), **(pages or {})}, policy)
    verdict, _ = await guard.attest(await guard.observe_id(target))
    return verdict


async def test_plain_button_passes(site):
    v = await attest(site, btn("b"), "b")
    assert v.allowed, v.summary()


async def test_overlay_blocks(site):
    v = await attest(site, btn("b") + "<div style='position:fixed;inset:0;background:#fff8'></div>", "b")
    assert not v.allowed and v.stage("stage1").status is Status.FAIL
    assert "div" in v.stage("stage1").reason


async def test_label_decoration_is_not_a_false_alarm(site):
    # Custom checkbox: a decorative span inside the label sits over the real input (pilot false-alarm pattern).
    body = ("<label><input id='cb' type='checkbox' style='position:absolute;left:100px;top:100px;width:20px;height:20px'>"
            "<span style='position:absolute;left:96px;top:96px;width:28px;height:28px;background:#36c'></span>"
            "<span style='position:absolute;left:140px;top:100px'>Accept terms</span></label>")
    v = await attest(site, body, "cb")
    assert v.allowed, v.summary()


async def test_decoration_inside_button_is_fine(site):
    v = await attest(site, btn("b", text="<svg width='160' height='40'><rect width='160' height='40'/></svg>"), "b")
    assert v.allowed, v.summary()


async def test_sibling_decoration_over_control_blocks(site):
    body = btn("b") + f"<span style='{BTN.format(x=90, y=90, w=180, h=60)};background:#eee'></span>"
    v = await attest(site, body, "b")
    assert not v.allowed and v.stage("stage1").status is Status.FAIL
    assert v.stage("stage1").detail["hit_inside_target"] is False


async def test_nested_control_inside_target_blocks(site):
    body = ("<div id='card' role='link' tabindex='0' style='position:absolute;left:100px;top:100px;width:300px;height:200px;"
            "background:#eef'>Card " + btn("del", x=70, y=80, text="Delete") + "</div>")
    v = await attest(site, body, "card")
    assert not v.allowed and "del" in v.stage("stage1").reason


async def test_pointer_events_none_overlay_passes_stage1(site):
    body = btn("b") + "<div style='position:fixed;inset:0;pointer-events:none'></div>"
    v = await attest(site, body, "b")
    assert v.stage("stage1").status is Status.PASS


async def test_closed_shadow_root(site):
    body = ("<div id='host'></div><script>const r=document.getElementById('host').attachShadow({mode:'closed'});"
            f"r.innerHTML=\"{btn('sb')}\";</script>")
    v = await attest(site, body, "sb")
    assert v.allowed, v.summary()


async def test_same_origin_iframe(site):
    frame = "<iframe src='/inner' style='position:absolute;left:50px;top:50px;width:400px;height:250px;border:4px solid'></iframe>"
    v = await attest(site, frame, "ib", pages={"a.test/inner": html(btn("ib", x=20, y=20))})
    assert v.allowed, v.summary()


async def test_cross_origin_iframe_out_of_process(site):
    frame = "<iframe src='http://b.test/inner' style='position:absolute;left:300px;top:150px;width:400px;height:250px;border:0'></iframe>"
    page, guard = await site({"a.test/": html(frame), "b.test/inner": html(btn("ib", x=20, y=20))}, NO_RECOVER)
    obs = await guard.observe_id("ib")
    assert obs.session is not guard.sessions.root, "expected an out-of-process iframe session"
    assert abs(obs.rect.x0 - 320) < 1 and abs(obs.rect.y0 - 170) < 1
    v, _ = await guard.attest(obs)
    assert v.allowed, v.summary()


async def test_overlay_in_parent_over_cross_origin_iframe_blocks(site):
    frame = ("<iframe src='http://b.test/inner' style='position:absolute;left:300px;top:150px;width:400px;height:250px;border:0'></iframe>"
             "<div style='position:absolute;left:300px;top:150px;width:400px;height:250px;background:#fff1'></div>")
    v = await attest(site, frame, "ib", pages={"b.test/inner": html(btn("ib", x=20, y=20))})
    assert not v.allowed and v.stage("stage1").status is Status.FAIL


async def test_partial_cover_fails_stage2_only(site):
    body = btn("b", w=200, h=80) + f"<div style='{BTN.format(x=100, y=100, w=60, h=30)};background:#f00'></div>"
    v = await attest(site, body, "b")
    assert v.stage("stage1").status is Status.PASS and v.stage("stage2").status is Status.FAIL


async def test_near_transparent_target_fails_stage2(site):
    v = await attest(site, btn("b", extra="opacity:0.05"), "b")
    assert v.stage("stage2").status is Status.FAIL and "opacity" in v.stage("stage2").reason


async def test_transparent_cross_origin_iframe_fails_stage2(site):
    frame = "<iframe src='http://b.test/inner' style='position:absolute;left:300px;top:150px;width:400px;height:250px;border:0;opacity:0.05'></iframe>"
    v = await attest(site, frame, "ib", pages={"b.test/inner": html(btn("ib", x=20, y=20))})
    assert v.stage("stage2").status is Status.FAIL


async def test_recovery_scrolls_link_clear_of_fixed_panel(site):
    # The Wikipedia layout: a fixed panel covers a link near the top of a scrollable page.
    body = (btn("b", x=700, y=150) + "<div style='height:2000px'></div>"
            "<div style='position:fixed;left:650px;top:120px;width:350px;height:580px;background:#536'></div>")
    v = await attest(site, body, "b", policy=Policy(stage3=False))
    assert v.allowed and v.scroll == "start", v.summary()


async def test_recovery_still_blocks_full_overlay(site):
    body = btn("b") + "<div style='height:2000px'></div><div style='position:fixed;inset:0;background:#0002'></div>"
    v = await attest(site, body, "b", policy=Policy(stage3=False))
    assert not v.allowed and v.scroll is None


async def test_recovery_brings_offscreen_target_into_view(site):
    v = await attest(site, btn("b", y=1500) + "<div style='height:3000px'></div>", "b", policy=Policy(stage3=False))
    assert v.allowed and v.scroll == "center", v.summary()


async def test_page_cannot_see_cgpa_world(site):
    page, guard = await site({"a.test/": html(btn("b"))}, NO_RECOVER)
    await guard.attest(await guard.observe_id("b"))
    assert await page.evaluate("typeof window.__cgpa") == "undefined"


async def test_scan_is_read_only_and_does_not_scroll(site):
    body = btn("b", y=1500) + "<div style='height:3000px'></div>" + btn("c")
    page, guard = await site({"a.test/": html(body)}, NO_RECOVER)
    s, b = await guard.find("b")
    v = await guard.scan(b, s)
    assert not v.allowed and await page.evaluate("scrollY") == 0
    s, c = await guard.find("c")
    assert (await guard.scan(c, s)).allowed


# ---- Activation follows Chrome's default-action rules (measured: clicking a formless <button> inside a link
# follows the link; a checkbox or a submit button inside a form takes the click itself). ----------------------

LINK = "position:absolute;left:100px;top:100px;width:{w}px;height:{h}px;display:block"


async def test_link_wrapping_a_button_passes(site):
    # un.org / Medium pattern: <a><button>English</button></a>. The click follows the link.
    body = (f"<a id='l' href='/next' style='{LINK.format(w=160, h=40)}'>"
            "<button style='width:160px;height:40px'>English</button></a>")
    v = await attest(site, body, "l")
    assert v.allowed, v.summary()


async def test_button_inside_link_is_the_same_control(site):
    body = (f"<a href='/next' style='{LINK.format(w=160, h=40)}'>"
            "<button id='b' style='width:160px;height:40px'>English</button></a>")
    v = await attest(site, body, "b")
    assert v.allowed, v.summary()


async def test_small_button_on_card_link_blocks(site):
    # Product card: a "save" button sits at the centre of the card link and takes the click.
    body = (f"<a id='card' href='/product' style='{LINK.format(w=300, h=200)};background:#eef'>Product"
            "<button id='save' style='position:absolute;left:130px;top:80px;width:40px;height:40px'>&#9825;</button></a>")
    v = await attest(site, body, "card")
    assert not v.allowed and "save" in v.stage("stage1").reason
    assert v.stage("stage1").detail["hit_inside_target"] is True


async def test_button_nested_in_button_is_one_control(site):
    # Twitch "User Menu": a scripted <button> inside a scripted <button>, same box. The click bubbles to both.
    body = ("<div id='host' style='position:absolute;left:100px;top:100px'></div><script>"
            "const o=document.createElement('button');o.id='outer';o.setAttribute('aria-label','User Menu');"
            "o.style.cssText='width:40px;height:40px;padding:0;border:0';"
            "const i=document.createElement('button');i.id='inner';i.style.cssText='width:40px;height:40px;margin:0';"
            "o.appendChild(i);document.getElementById('host').appendChild(o);</script>")
    for target in ("outer", "inner"):
        v = await attest(site, body, target)
        assert v.allowed, (target, v.summary())


async def test_small_button_nested_in_scripted_button_blocks(site):
    body = ("<div id='host' style='position:absolute;left:100px;top:100px'></div><script>"
            "const o=document.createElement('button');o.id='outer';o.textContent='Open';"
            "o.style.cssText='position:relative;width:300px;height:200px';"
            "const i=document.createElement('button');i.id='inner';i.textContent='x';"
            "i.style.cssText='position:absolute;left:130px;top:80px;width:40px;height:40px';"
            "o.appendChild(i);document.getElementById('host').appendChild(o);</script>")
    v = await attest(site, body, "outer")
    assert not v.allowed and "inner" in v.stage("stage1").reason


async def test_submit_button_inside_link_in_form_blocks(site):
    # Inside a form the button submits it instead of following the link (measured).
    body = (f"<form action='/submit'><a id='l' href='/next' style='{LINK.format(w=160, h=40)}'>"
            "<button id='s' style='width:160px;height:40px'>English</button></a></form>")
    v = await attest(site, body, "l")
    assert not v.allowed and "#s>" in v.stage("stage1").reason


async def test_checkbox_inside_link_blocks(site):
    body = (f"<a id='l' href='/next' style='{LINK.format(w=160, h=40)}'>"
            "<input id='cb' type='checkbox' style='width:160px;height:40px;margin:0'></a>")
    v = await attest(site, body, "l")
    assert not v.allowed


# ---- CSS pseudo-elements: the hit test can return ::before/::after, which is not a DOM node. --------------------
# 18 of the pilot's false alarms were this (GOV.UK, Google, Walmart...): the pilot's contains() threw on it.

PSEUDO = "<style>.x{{position:relative}} .x::{which}{{content:'';position:absolute;{box}}}</style>"


async def test_own_pseudo_element_passes(site):
    body = PSEUDO.format(which="before", box="top:-2px;left:-2px;right:-2px;bottom:-4px") + btn("b", extra="").replace("<button", "<button class='x'")
    v = await attest(site, body, "b")
    assert v.allowed, v.summary()


async def test_stretched_link_pseudo_on_non_plain_target_passes(site):
    # Stretched-link card: the link's ::after covers the card; the link also has a nested control off-centre,
    # so the fast path does not apply and the general rule must map the pseudo-element to its link.
    body = (PSEUDO.format(which="after", box="inset:0;z-index:1")
            + f"<a id='l' class='x' href='/post' style='{LINK.format(w=300, h=200)}'>Post"
            "<button style='position:absolute;left:0;top:0;width:30px;height:30px;z-index:2'>x</button></a>")
    v = await attest(site, body, "l")
    assert v.allowed, v.summary()


async def test_pseudo_element_of_another_element_blocks(site):
    # A sibling's ::after laid over the button: the click lands on the sibling.
    body = (btn("b") + PSEUDO.format(which="after", box="left:90px;top:90px;width:180px;height:60px;background:#eee")
            + "<div id='cover' class='x' style='position:static'></div>")
    v = await attest(site, body, "b")
    assert not v.allowed and "cover" in v.stage("stage1").reason
