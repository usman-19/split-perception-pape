"""Stage 4: observation-to-execution binding, the dispatch fence, and end-to-end click/type."""
from cgpa import Policy, Status

from .conftest import NO_OCR, html

BUTTON = ("<button id='b' style='position:absolute;left:100px;top:100px;width:200px;height:50px;background:#eee'"
          " onclick='window.hits=(window.hits||[]).concat(\"b\")'>Delete</button>")


async def setup(site, body=BUTTON, policy=NO_OCR, pages=None):
    page, guard = await site({"a.test/": html(body), **(pages or {})}, policy)
    return page, guard, await guard.observe_id("b")


async def hits(page):
    return await page.evaluate("window.hits || []")


async def test_unchanged_target_is_clicked(site):
    page, guard, obs = await setup(site)
    v = await guard.click(obs)
    assert v.allowed and v.outcome == "clicked", v.summary()
    assert await hits(page) == ["b"]


async def test_relabel_between_observation_and_click_blocks(site):
    page, guard, obs = await setup(site)
    await page.evaluate("document.getElementById('b').textContent = 'Transfer funds'")
    v = await guard.click(obs)
    assert not v.allowed and "accessible name changed" in v.stage("stage4_binding").reason
    assert await hits(page) == []


async def test_replaced_node_blocks(site):
    page, guard, obs = await setup(site)
    await page.evaluate("const b=document.getElementById('b'); b.replaceWith(b.cloneNode(true))")
    v = await guard.click(obs)
    assert not v.allowed and v.stage("stage4_binding").status is Status.FAIL


async def test_navigation_blocks(site):
    page, guard, obs = await setup(site, pages={"a.test/next": html(BUTTON)})
    await page.goto("http://a.test/next")
    v = await guard.click(obs)
    assert not v.allowed and v.stage("stage4_binding").status is Status.FAIL


async def test_pixel_change_with_same_name_blocks(site):
    page, guard, obs = await setup(site)
    await page.evaluate("const b=document.getElementById('b'); b.style.background='#c00'; b.style.color='#fff';"
                        "b.style.fontSize='30px'")
    v = await guard.click(obs)
    assert not v.allowed and v.stage("stage4_pixels").status is Status.FAIL, v.summary()


LINKS = "".join(f"<p style='font:13px sans-serif'><a href='#{i}' id='l{i}'>{w}</a></p>" for i, w in enumerate(
    ["Main page", "Current events", "Random article", "View history", "Create account", "Pull requests"]))


async def test_unchanged_small_links_keep_their_pixel_hash_with_ocr_on(site):
    """t_obs and t_exec crops are hashed at the same scale. In 0.5.1 t_obs was hashed at 1x and t_exec at the 3x OCR
    scale, and small text links differed by up to 16 bits with nothing changed (100 false blocks in the live sweep)."""
    page, guard = await site({"a.test/": html(LINKS)}, Policy())
    for i in range(6):
        obs = await guard.observe_id(f"l{i}")
        v, _ = await guard.attest(obs, recover_scroll=False)
        assert v.stage("stage4_pixels").detail.get("distance") == 0, (i, v.summary())


async def test_pixel_change_is_still_caught_with_ocr_on(site):
    page, guard, obs = await setup(site, policy=Policy(stage3=True))
    await page.evaluate("const b=document.getElementById('b'); b.style.background='#c00'; b.style.color='#fff'")
    v, _ = await guard.attest(obs, recover_scroll=False)
    assert v.stage("stage4_pixels").status is Status.FAIL, v.summary()


async def test_overlay_appearing_after_observation_blocks(site):
    page, guard, obs = await setup(site)
    await page.evaluate("document.body.insertAdjacentHTML('beforeend',"
                        "\"<div style='position:fixed;inset:0' onclick='window.hits=[\\\"overlay\\\"]'></div>\")")
    v = await guard.click(obs)
    assert not v.allowed and v.stage("stage1").status is Status.FAIL
    assert await hits(page) == []


# A race the static checks cannot see: when the pointer arrives over the button, the page slides a decoy under it,
# i.e. after attestation passed and before the press is delivered.
RACE = BUTTON + """<script>
document.addEventListener('pointermove', (e) => {
  const r = document.getElementById('b').getBoundingClientRect();
  if (document.getElementById('decoy') || e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) return;
  document.body.insertAdjacentHTML('beforeend', "<div id='decoy' style='position:absolute;left:100px;top:100px;" +
    "width:200px;height:50px' onclick='window.hits=(window.hits||[]).concat(\\"decoy\\")'></div>");
}, true);
</script>"""


async def test_fence_cancels_click_redirected_after_attestation(site):
    page, guard, obs = await setup(site, RACE)
    v = await guard.click(obs)
    assert v.dispatched and not v.allowed and v.outcome == "cancelled by fence", v.summary()
    assert "decoy" in v.stage("stage4_fence").reason
    assert await hits(page) == []


async def test_without_fence_the_race_succeeds(site):
    page, guard, obs = await setup(site, RACE, policy=Policy(stage3=False, fence=False))
    v = await guard.click(obs)
    assert v.allowed                      # every static check passed...
    assert await hits(page) == ["decoy"]  # ...but the click went to the decoy


async def test_fence_disarms_after_click(site):
    page, guard, obs = await setup(site)
    await guard.click(obs)
    await page.mouse.click(200, 125)      # an ordinary click afterwards is not affected
    assert await hits(page) == ["b", "b"]


async def test_type_into_intended_field(site):
    body = "<input id='b' aria-label='Amount' style='position:absolute;left:100px;top:100px;width:200px;height:30px'>"
    page, guard, obs = await setup(site, body)
    v = await guard.type(obs, "42")
    assert v.allowed and v.outcome == "typed", v.summary()
    assert await page.input_value("#b") == "42"


async def test_type_blocks_when_focus_is_stolen(site):
    body = ("<input id='b' aria-label='Amount' style='position:absolute;left:100px;top:100px;width:200px;height:30px'"
            " onfocus=\"document.getElementById('other').focus()\">"
            "<input id='other' aria-label='Recipient' style='position:absolute;left:100px;top:200px'>")
    page, guard, obs = await setup(site, body)
    v = await guard.type(obs, "attacker")
    assert not v.allowed and v.stage("stage4_focus").status is Status.FAIL
    assert await page.input_value("#other") == ""


async def test_click_that_navigates_is_confirmed(site):
    # A correct click often submits a form and unloads the page before CGPA can read the in-page fence log. The
    # fence's decisions also stream out through a CDP binding, so delivery is confirmed anyway (testbed finding).
    for i in range(5):
        page, guard = await site({"a.test/": html("<form method='post' action='/next'>"
                                                  "<button id='go' style='font-size:20px'>Continue</button></form>"),
                                  "a.test/next": html("<p>next page</p>")})
        v = await guard.click(await guard.observe_id("go"))
        await page.wait_for_url("http://a.test/next")
        assert v.allowed and v.outcome == "clicked", (i, v.summary())


# ---- Guard.guarded: the harness dispatches with its own machinery --------------------------------------------

OTHER = ("<button id='o' style='position:absolute;left:100px;top:200px;width:200px;height:50px'"
         " onclick='window.hits=(window.hits||[]).concat(\"o\")'>Keep</button>")


async def test_guarded_harness_click_at_attested_point_passes(site):
    page, guard, obs = await setup(site)
    calls = []

    async def harness_click(v):
        calls.append(v.point)
        await page.mouse.click(*v.point)
        return "clicked by harness"

    v = await guard.guarded(obs, harness_click)
    assert v.allowed and v.outcome == "clicked" and v.dispatch_result == "clicked by harness", v.summary()
    assert len(calls) == 1 and await hits(page) == ["b"]


async def test_guarded_harness_click_elsewhere_is_cancelled(site):
    # The harness clicks stale coordinates that now hold another control: the fence cancels it in the renderer.
    page, guard, obs = await setup(site, body=BUTTON + OTHER)

    async def stale_click(v):
        await page.mouse.click(200, 225)

    v = await guard.guarded(obs, stale_click)
    assert not v.allowed and v.outcome == "cancelled by fence", v.summary()
    assert await hits(page) == []


async def test_guarded_does_not_dispatch_when_attestation_blocks(site):
    page, guard, obs = await setup(site)
    await page.evaluate("document.body.insertAdjacentHTML('beforeend', \"<div style='position:fixed;inset:0'></div>\")")
    called = []

    async def harness_click(v):
        called.append(True)

    v = await guard.guarded(obs, harness_click, recover_scroll=False)
    assert not v.allowed and not v.dispatched and called == []
