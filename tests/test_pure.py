"""Pure logic: geometry, label matching, perceptual hash, OCR preprocessing."""
from PIL import Image, ImageDraw

from cgpa.ocr import prepare
from cgpa.phash import dhash, distance
from cgpa.text import label_in_name, tokens
from cgpa.types import Rect


def test_sample_points_centre_first():
    pts = Rect(0, 0, 100, 40).sample_points(0.25)
    assert pts[0] == (50, 20) and len(pts) == 5 and (25, 10) in pts and (75, 30) in pts


def test_rect_intersect():
    assert Rect(0, 0, 10, 10).intersect(Rect(5, 5, 20, 20)) == Rect(5, 5, 10, 10)
    assert Rect(0, 0, 10, 10).intersect(Rect(10, 0, 20, 10)) is None


def test_tokens_split_cjk_characters():
    assert tokens("日本語 1,528,000+ 記事") == ["日", "本", "語", "1528000", "記", "事"]   # digit separators dropped
    assert tokens("Sign In") == ["sign", "in"]


def test_label_in_name_basic():
    assert label_in_name("Sign In", "Sign in to your account").coverage == 1.0
    # Two-letter Latin tokens are not compared (on real pages they are mostly icons read as letters). This drops
    # the pilot's harmless "ME" avatar on Microsoft's "Sign In" button: a deliberate trade-off.
    assert label_in_name("ME", "Sign In").visible == []
    assert label_in_name("Cancel", "Delete account").coverage == 0.0


def test_label_in_name_tolerates_ocr_errors():
    assert label_in_name("Delele account", "Delete account").coverage == 1.0
    assert label_in_name("Sign ln", "Sign in").coverage == 1.0      # l/I confusion
    assert label_in_name("Cancal", "Delete").coverage == 0.0
    assert label_in_name("Here’s how vou know", "Here’s how you know").coverage == 1.0   # underline clips "y"
    assert label_in_name("Deny", "Allow").coverage == 0.0


def test_label_in_name_cjk_and_noise():
    assert label_in_name("日本語", "日本語 1,528,000+ 記事").coverage == 1.0
    assert label_in_name(["Download", "e"], "Download report").coverage == 1.0   # lone char = OCR noise
    assert label_in_name("", "Settings").visible == []


def _img(text_box: tuple, colour="black") -> Image.Image:
    im = Image.new("RGB", (120, 40), "white")
    ImageDraw.Draw(im).rectangle(text_box, fill=colour)
    return im


def test_dhash_stable_and_sensitive():
    a, b = _img((10, 10, 60, 30)), _img((10, 10, 60, 30))
    c = _img((60, 5, 115, 35))
    assert distance(dhash(a), dhash(b)) == 0
    assert distance(dhash(a), dhash(c)) > 10


def test_prepare_makes_dark_text_on_light():
    dark = Image.new("RGB", (50, 20), (20, 20, 20))
    out = prepare(dark)
    assert out.mode == "L" and out.getpixel((25, 15)) > 128


def test_ocr_merged_words_match():
    # Pilot re-run: 7 of 43 OCR failures were dropped spaces.
    for seen, name in [("Signin", "Sign in"), ("LogIn", "Log In"), ("Shopnow", "Shop now Seasonal touches"),
                       ("Signup", "Sign up")]:
        assert label_in_name(seen, name).coverage == 1.0, seen
    assert label_in_name("Deleteall", "Keep all files").coverage == 0.0


def test_short_tokens_icons_and_decisive_words():
    assert label_in_name(["xX"], "Close").visible == []                 # close cross read as letters
    assert label_in_name(["Il"], "Pause (space/k)").visible == []       # pause icon
    assert label_in_name("OK", "Cancel").coverage == 0.0                # but OK / No / Go are compared
    assert label_in_name("No", "Yes, delete").coverage == 0.0


def test_numbers_ignore_separators_and_keep_amounts():
    assert label_in_name("441K", "Live 44.1K viewers").coverage == 1.0
    assert label_in_name("Pay $1,000.00", "Pay $1,000.00").coverage == 1.0
    assert label_in_name("Pay $1,000.00", "Pay $10.00").coverage < 0.8
    assert label_in_name("Pay $1,500", "Pay $1,000").coverage < 0.8     # one digit off is a different amount
