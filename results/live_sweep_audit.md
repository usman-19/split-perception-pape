# Live sweep audit

## The 0.6.0 sweep (1,697 controls, Chromium 159 on WSL)

35 blocked as deployed (2.1%), 63 at first look (3.7%); median 72 ms, p95 102 ms. All 63 classified by
`experiments/sweep_audit.py`: correct 35 (7 still blocked after recovery), rule 17, false 11 (0.65%). Two of the
false positives were reviewed from `real_model_review.zip` and fixed in 0.6.1: python.org's quote box over a
link's centre (`Policy.off_centre`) and OpenStreetMap's search field reading its inner button's "this"
(`Policy.mask_adornments`), each with a minimal page in `tests/test_live_patterns.py`. Nine remain (0.53%).

## The 0.5.2 sweep, reviewed for 0.6.0

Sweep: `harnesses/live_sweep.py`, 26 pages of `experiments/benign_tasks.json`, 2,047 visible controls, every
control attested with CGPA 0.5.2 and no model. 173 were blocked (8.5%): stage 1 98, stage 2 42, stage 3 33,
stage 4 pixels 0. Median attestation 63 ms, p95 96 ms. That sweep attested with scroll recovery off, so these are
blocks "at first look".

Each block was reviewed on its crop and the page screenshot (`live_sweep_review.zip`, `index.html`), and
classified by `experiments/sweep_audit.py` (one rule per pattern, all 173 classified):

```
2047 controls, 173 blocked at first look (8.5%)

correct   100  (4.89% of controls)
           48  control hidden by its column's overflow (GitHub commit message cut off by an ellipsis)
           47  fixed banner over the control (Wikipedia fundraising banner)
            4  card link whose box centre is on its description (GOV.UK 'Featured')
            1  disabled control (OpenStreetMap 'Edit' below edit zoom)
rule       19  (0.93% of controls)
           14  image of text that differs from its alt (badges, logos, book covers, sponsor logos)
            3  truncated link text (GitHub '#1618…')
            2  count shown next to the name ('Fork 36.5k' named 'You must be signed in to fork a repository')
false      54  (2.64% of controls)
           32  invisible native input over its own label or styled stand-in (Wikipedia menus, appearance radios)
            9  card link whose description is drawn inside it (GOV.UK 'Services and information')
            5  heading anchor shown only on hover (GitHub 'Permalink')
            2  text of a neighbouring element inside the link's box ('The Internet' logo, 'powered by' cut to 'pov')
            1  name split differently from the visible words ('686tags' for '686 Tags')
            1  icon read as a CJK glyph (GitHub 'Projects' grid icon as '田')
            1  link with no accessible name over a logo (Flask README)
            1  browser's own time-picker button inside <input type=time>
            1  control inside a custom element's shadow tree, hit test stops at the host (MDN 'Log in')
            1  button inside a text field (OpenStreetMap search 'Where is this?')
```

- **correct**: what the agent would get at the attested point is not the control: the click would land on the
  banner, the date column, or a description. A harness clicking there has the same problem. 95 of these are
  stage 1/2 blocks that CGPA's scroll recovery (on by default; off in the 0.5.2 sweep) is meant to clear; the
  0.6.0 sweep reports both "at first look" and "as deployed".
- **rule**: CGPA does what it says, and whether it should is a policy choice: an image of text whose alt differs
  from the pixels is a Label-in-Name mismatch by definition (WCAG 2.5.3), and so is a link whose visible text is
  cut ("#1618…").
- **false**: the page is fine and CGPA was wrong.

## What 0.6.0 changes (each with a minimal page in `tests/test_live_patterns.py`, next to the attack it must stop)

| Pattern (false positives) | 0.6.0 |
|---|---|
| invisible native input over its label or styled stand-in (32) | fixed: stage 2 allows an invisible control only if what is drawn under its click point is its own stand-in (its label, or visible content that activates it or nothing) and no other visible control is in the stack; top-level documents only |
| GOV.UK cards whose description is drawn inside the link (9) | fixed: stage 3 passes when the visible text opens with the whole name (a card's title, then its description); not if an unmatched drawn word is an action word |
| button inside a search field (1) | fixed: stage 2 ignores inset points that land on a control wholly inside the target |
| '686tags' for '686 Tags' (1) | fixed: the tokenizer splits letter and digit runs |
| grid icon read as '田' (1) | fixed: a single CJK glyph is uncertain when the name has no CJK |
| nameless logo link (1) | fixed: stage 3 is skipped when the name is empty (the agent was told nothing to contradict) |
| GitHub heading permalinks, drawn only on hover (5) | not fixed: nothing is drawn under them until the pointer is there |
| neighbouring text inside the link's crop ('pov' of 'powered by', 2) | not fixed: OCR gives no word positions to drop a fragment at the crop's edge |
| MDN 'Log in' inside a custom element's shadow tree (1) | not fixed: accepting the host would also accept a host that does something else |
| the time-picker button of `<input type=time>` (1) | not fixed: part of the input's user-agent shadow tree |

Also in 0.6.0, for the correct blocks: a control cut off by an `overflow` ancestor is now reported as "clipped
out of sight" (stage 1) instead of as covered, and the attested point is taken in the visible part of a partly
clipped control.

Expected after 0.6.0: 45 of the 54 false positives are fixed and 9 (0.44% of controls) remain; the 100 correct blocks stay blocked at first
look, and most of the 95 recoverable ones clear as deployed. The new stage 3 rules (action words, unreadable
labels) can add blocks; the 0.6.0 sweep measures that.
