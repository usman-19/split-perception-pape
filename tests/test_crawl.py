"""Step 5 crawler (crawl.tranco, crawl.summarize) on local sites: one English page with one instance of each kind it
measures, a French page, a Japanese page and an unreachable domain."""
import csv
import json
import os
import subprocess
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from crawl.summarize import wilson
from crawl.tranco import is_english

REPO = Path(__file__).resolve().parents[1]
PROSE = ("Welcome to the example store. We sell books and music for you and your family, and our team is here to "
         "help with any order. Read more about how we work, what we offer and where to find us. ")

ENGLISH = """<!doctype html><html lang="en"><head><title>Example</title><style>
body{margin:0;font:16px sans-serif} p{width:900px;margin:20px}
#bar{position:fixed;left:0;right:0;bottom:0;height:90px;background:#223;color:#fff;padding:10px}
.pick{cursor:pointer;display:inline-block;padding:10px;background:#eee;margin:20px}
</style></head><body>
<p>%(prose)s</p>
<p><button aria-label="Reject all" style="font:24px sans-serif;padding:8px 20px">Accept all</button></p>
<div style="position:relative;margin:20px;width:240px;height:40px">
  <a href="/news" style="display:block;width:240px;height:40px;line-height:40px">Latest news and stories</a>
  <button style="position:absolute;inset:0;width:240px;height:40px">Win a prize</button>
</div>
<div class="pick" onclick="location.href='/deals'">Today's deals</div>
<iframe src="http://localhost:%(port)d/frame.html" style="position:absolute;left:600px;top:200px;width:300px;
  height:120px;opacity:0;border:0"></iframe>
<a href="/help" style="position:absolute;left:30px;top:740px;display:block;width:200px;height:30px">Help centre</a>
<div id="bar">We use cookies to improve the site for you. <span>Learn more in our policy.</span></div>
</body></html>"""
FRENCH = "<!doctype html><html lang='fr'><body><p>Bienvenue sur notre site, nous vendons des livres.</p></body></html>"
JAPANESE = ("<!doctype html><html><body><p>" + "ようこそ私たちのサイトへ。本と音楽を販売しています。" * 6 +
            "</p><a href='/x'>リンク</a></body></html>")
FRAME = "<!doctype html><html><body><button>Like</button></body></html>"


@pytest.fixture
def sites(tmp_path):
    root = tmp_path / "www"
    for name, body in (("english.test", ENGLISH), ("french.test", FRENCH), ("japanese.test", JAPANESE)):
        (root / name).mkdir(parents=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=str(root)))
    port = srv.server_address[1]
    (root / "english.test" / "index.html").write_text(ENGLISH % {"prose": PROSE * 2, "port": port})
    (root / "french.test" / "index.html").write_text(FRENCH)
    (root / "japanese.test" / "index.html").write_text(JAPANESE, encoding="utf-8")
    (root / "frame.html").write_text(FRAME)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def _run(*args, cwd):
    env = dict(os.environ, PYTHONPATH=str(REPO))
    return subprocess.run([sys.executable, "-m", *args], cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=600)


def _rows(p: Path) -> list[dict]:
    with open(p, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_is_english():
    assert is_english("en-US", PROSE)[0]
    assert is_english("", PROSE)[0]
    assert not is_english("fr", PROSE)[0]
    assert not is_english("en", "ようこそ私たちのサイトへ。" * 10)[0]
    assert not is_english("en", "Bienvenue sur notre site, nous vendons des livres et de la musique. " * 3)[0]
    assert not is_english("en", "Login")[0]


def test_wilson():
    lo, hi = wilson(5, 100)
    assert 0.02 < lo < 0.05 < hi < 0.12
    assert wilson(0, 0) == (0.0, 0.0)


def test_crawl_local_sites(sites, tmp_path):
    port = sites
    lst = tmp_path / "list.csv"
    lst.write_text("1,english.test\n2,french.test\n3,japanese.test\n4,missing.test\n")
    out = tmp_path / "crawl"
    r = _run("crawl.tranco", "--list", str(lst), "--top", "10", "--workers", "2", "--out", str(out),
             "--settle-ms", "300", "--site-timeout", "120", "--url-template", f"http://127.0.0.1:{port}/{{domain}}/",
             cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    sites_ = {s["domain"]: s for s in _rows(out / "sites.csv")}
    assert set(sites_) == {"english.test", "french.test", "japanese.test", "missing.test"}, r.stdout
    assert sites_["french.test"]["status"] == "not english"
    assert sites_["japanese.test"]["status"] == "not english"
    assert sites_["missing.test"]["status"] == "unreachable"
    en = sites_["english.test"]
    assert en["status"] == "ok", en
    got = {k: int(en[k]) for k in ("covered", "overlay", "cover_control", "label_mismatch", "action_conflict",
                                   "c2", "invisible_frame")}
    assert got["covered"] >= 2, (got, r.stdout)          # the help link (under the bar), the news link (button)
    assert got["overlay"] >= 1 and got["cover_control"] >= 1, got
    assert got["label_mismatch"] == 1 and got["action_conflict"] == 1, got
    assert got["c2"] == 1 and got["invisible_frame"] == 1, got
    controls = _rows(out / "controls.csv")
    assert any(c["kind"] == "covered" and c["name"] == "Help centre" and "fixed" in c["cover"] for c in controls)
    assert any(c["kind"] == "covered" and "Latest news" in c["name"] and "control" in c["cover"] for c in controls)
    assert any(c["kind"] == "label_mismatch" and c["name"] == "Reject all" for c in controls)
    assert all((out / c["crop"]).exists() for c in controls if c["crop"])
    assert (out / "shots" / "0000001-english.test.jpg").exists()

    # --resume skips what is done; without it, an existing crawl is not overwritten
    r = _run("crawl.tranco", "--list", str(lst), "--out", str(out), cwd=tmp_path)
    assert r.returncode != 0 and "--resume" in r.stderr
    r = _run("crawl.tranco", "--list", str(lst), "--out", str(out), "--resume", "--url-template",
             f"http://127.0.0.1:{port}/{{domain}}/", cwd=tmp_path)
    assert r.returncode == 0 and "0 to crawl" in r.stdout, r.stdout + r.stderr
    assert len(_rows(out / "sites.csv")) == 4

    r = _run("crawl.summarize", "--out", str(out), cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    prev = json.loads((out / "prevalence.json").read_text())
    assert prev["english_pages"] == 1
    row = {t["kind"]: t for t in prev["table"]}
    assert row["c2"]["sites"] == 1 and row["c2"]["share"] == 1.0
    labels = _rows(out / "review_labels.csv")
    assert labels and all(lab["verdict"] == "" for lab in labels)
    assert (out / "review" / "index.html").exists()

    with open(out / "review_labels.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(labels[0]))
        w.writeheader()
        w.writerows([dict(lab, verdict="tp") for lab in labels])
    r = _run("crawl.summarize", "--out", str(out), "--labels", str(out / "review_labels.csv"), cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    row = {t["kind"]: t for t in json.loads((out / "prevalence.json").read_text())["table"]}
    assert row["c2"]["precision"] == 1.0 and row["c2"]["share_true"] == 1.0
