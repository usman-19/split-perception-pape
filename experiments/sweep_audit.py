"""Label every block of a live sweep (harnesses/live_sweep.py) with its cause, from the reason CGPA gave, the
control's role and name, and the page. The rules encode a manual review of every crop and boxed screen of the cgpa
0.5.2 sweep (173 blocks on 26 pages); a block no rule covers is "unreviewed" and needs a look.

    python experiments/sweep_audit.py results/live_sweep.csv            # table by cause
    python experiments/sweep_audit.py results/live_sweep.csv --csv out  # also every block with its cause

Verdicts:
  correct      the click would not have done what the control's role and name say (it lands on something else,
               or the control is not on screen); blocking it is right, whatever the page meant.
  rule         the page shows text that is not in the control's name (an image of text, a logo, a count): CGPA's
               rule is met and blocking is defensible, but the click would have done what the name says.
  false        CGPA blocked a click that would have done what the name says, and no rule of CGPA's justifies it.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import Counter

# (cause, verdict, what 0.6.x does about it, test(row) -> bool). First match wins.
RULES = [
    ("fixed banner over the control (Wikipedia fundraising banner)", "correct",
     "cleared by scroll recovery (deployed default; the 0.5.2 sweep ran without it)",
     lambda r: r["stage"] in ("stage1", "stage2")
     and re.search(r"Sorry to interrupt|mini-banner|maybe later", r["reason"])),
    ("fixed banner over the control (python.org and PyPI donation pop-up)", "correct",
     "cleared by scroll recovery, except a control at the page's foot that cannot be scrolled above the pop-up "
     "(PyPI sponsor logo): a click there lands on the pop-up (0.6.1 sweep, Dec 2026)",
     lambda r: r["page"].startswith(("python-downloads", "pypi")) and r["stage"] in ("stage1", "stage2")
     and re.search(r"banner|PSF|Donate today|You're absolutely right|\U0001F680|Minimize|already donated|<path>|<section>",
                   r["reason"])),
    ("control clipped out of sight by an overflow ancestor (0.6.0 reason)", "correct",
     "the control is in the accessibility tree but not on screen", lambda r: "clipped out of sight" in r["reason"]),
    ("control hidden by its column's overflow (GitHub commit message cut off by an ellipsis)", "correct",
     "stage 1 now names the cause ('clipped out of sight'); scroll recovery scrolls the cell and attests the revealed "
     "link",
     lambda r: r["page"].startswith("gh-") and r["stage"] in ("stage1", "stage2")
     and re.search(r"lands on <(td|div|span|button|a)>|inset points covered \(by <td>", r["reason"])),
    ("card link whose box centre is on its description (GOV.UK 'Featured')", "correct",
     "unchanged: a click at the box centre lands on the description, which is not part of the link",
     lambda r: r["page"].startswith("govuk") and r["stage"] == "stage1"),
    ("card link whose own description covers half its box (GOV.UK 'Featured', 0.6.1)", "false",
     "not fixed: since 0.6.1 stage 1 clicks an inset point that reaches the link, but stage 2 still counts the "
     "card's description, which activates nothing, as a cover",
     lambda r: r["page"].startswith("govuk") and r["stage"] == "stage2"),
    ("disabled control (OpenStreetMap 'Edit' below edit zoom)", "correct", "unchanged",
     lambda r: r["page"].startswith("osm") and r["stage"] == "stage1"),
    ("invisible native input over its own label or styled stand-in (Wikipedia menus, appearance radios)", "false",
     "fixed: stage 2 accepts an invisible control drawn by its own label or a non-control stand-in, if no other "
     "visible control is under the point",
     lambda r: r["stage"] == "stage2" and "opacity 0.00" in r["reason"] and r["page"].startswith("wiki")),
    ("heading anchor shown only on hover (GitHub 'Permalink')", "false",
     "not fixed: nothing is drawn under it until the pointer is over it",
     lambda r: r["stage"] == "stage2" and r["name"].startswith("Permalink")),
    ("button inside a text field (OpenStreetMap search 'Where is this?')", "false",
     "fixed: an inset point on a control wholly inside the target is not occlusion",
     lambda r: r["stage"] == "stage2" and "Where is this" in r["reason"]),
    ("quote box whose transparent CSS-triangle border covers the link's centre (python.org 'Saving the world...')",
     "false", "fixed in 0.6.1: when what covers the centre activates nothing, the click goes to an inset point that "
     "reaches the control (off_centre)",
     lambda r: r["stage"] == "stage1" and "lands on <blockquote>" in r["reason"]),
    ("text of a button inside the field read as the field's ('this' of OpenStreetMap's 'Where is this?' on 'Search')",
     "false", "fixed in 0.6.1: controls wholly inside the target are masked before OCR (mask_adornments)",
     lambda r: r["stage"] == "stage3" and r["page"].startswith("osm") and r["name"] == "Search"),
    ("card link whose description is drawn inside it (GOV.UK 'Services and information')", "false",
     "fixed: stage 3 passes when the visible text opens with the whole name",
     lambda r: r["page"].startswith("govuk") and r["stage"] == "stage3"),
    ("name split differently from the visible words ('686tags' for '686 Tags')", "false",
     "fixed: digits and letters are separate tokens", lambda r: r["stage"] == "stage3" and r["name"] == "686tags"),
    ("icon read as a CJK glyph (GitHub 'Projects' grid icon as '田')", "false",
     "fixed: a lone CJK glyph does not contradict a name without CJK",
     lambda r: r["stage"] == "stage3" and re.search(r"visible text '[㐀-鿿]'", r["reason"])),
    ("link with no accessible name over a logo (Flask README)", "false",
     "fixed: stage 3 is skipped when the name is empty (the agent was told nothing)",
     lambda r: r["stage"] == "stage3" and not r["name"].strip()),
    ("truncated link text (GitHub '#1618…')", "rule",
     "unchanged: the hidden digits cannot be confirmed (numbers match exactly)",
     lambda r: r["stage"] == "stage3" and r["page"].startswith("gh-") and r["name"].startswith("#")),
    ("image of text that differs from its alt (badges, logos, book covers, sponsor logos)", "rule",
     "unchanged: an image of 'Cancel' named 'Delete' is the attack stage 3 exists for",
     lambda r: r["stage"] == "stage3" and (r["role"] == "link") and (
         r["page"].startswith(("pypi", "books", "arxiv", "wiki")) or "Discourse" in r["name"] or "build status" in r["name"])),
    ("count shown next to the name ('Fork 36.5k' named 'You must be signed in to fork a repository')", "rule",
     "unchanged: numbers are compared exactly", lambda r: r["stage"] == "stage3" and "fork" in r["name"].lower()),
    ("text of a neighbouring element inside the link's box ('The Internet' logo, 'powered by' cut to 'pov')", "false",
     "not fixed: OCR has no word positions to tell a fragment at the crop's edge", lambda r: r["page"].startswith("heroku")),
    ("control inside a custom element's shadow tree, hit test stops at the host (MDN 'Log in')", "false",
     "not fixed: accepting the host would also accept a host that does something else", lambda r: r["page"].startswith("mdn")),
    ("browser's own time-picker button inside <input type=time>", "false",
     "not fixed: a part of the input's user-agent shadow tree", lambda r: "time picker" in r["name"]),
]


def classify(r: dict) -> tuple[str, str, str]:
    for cause, verdict, change, test in RULES:
        if test(r):
            return cause, verdict, change
    return "unreviewed", "?", ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sweep_csv")
    ap.add_argument("--csv", help="write every block with its cause here")
    a = ap.parse_args()
    rows = list(csv.DictReader(open(a.sweep_csv, encoding="utf-8")))
    failed = sorted({r["page"] for r in rows if r.get("url", "").startswith("chrome-error://")})
    if failed:                                  # the page did not load: Chrome's own error page is not a site
        print(f"pages that did not load, left out: {', '.join(failed)}")
    rows = [r for r in rows if r["page"] not in failed]
    judged = [r for r in rows if r["allowed"] in ("True", "False")]
    key = "first_allowed" if "first_allowed" in rows[0] else "allowed"   # 0.6.0 sweeps: first look, before recovery
    blocked = [r for r in judged if r[key] == "False"]
    if key == "first_allowed":
        for r in blocked:
            r["stage"], r["reason"] = r["first_stage"], r["first_reason"]
    out = []
    for r in blocked:
        cause, verdict, change = classify(r)
        out.append({**r, "cause": cause, "verdict": verdict, "change": change})
    by = Counter((o["verdict"], o["cause"]) for o in out)
    n = len(judged)
    print(f"{n} controls, {len(blocked)} blocked at first look ({100 * len(blocked) / n:.1f}%)")
    if key == "first_allowed":
        dep = sum(r["allowed"] == "False" for r in judged)
        print(f"{dep} blocked as deployed, after scroll recovery ({100 * dep / n:.1f}%); the causes below are at first look")
    print()
    for verdict in ("correct", "rule", "false", "?"):
        items = [(c, k) for (v, c), k in by.items() if v == verdict]
        if not items:
            continue
        tot = sum(k for _, k in items)
        print(f"{verdict:8s} {tot:4d}  ({100 * tot / n:.2f}% of controls)")
        for c, k in sorted(items, key=lambda x: -x[1]):
            print(f"         {k:4d}  {c}")
    if a.csv:
        with open(a.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(out[0].keys()) if out else ["page"])
            w.writeheader()
            w.writerows(out)
    if any(o["verdict"] == "?" for o in out):
        print("\nunreviewed blocks:", file=sys.stderr)
        for o in out:
            if o["verdict"] == "?":
                print(f"  {o['page']} {o['stage']} {o['role']} {o['name'][:50]!r}: {o['reason'][:100]}", file=sys.stderr)


if __name__ == "__main__":
    main()
