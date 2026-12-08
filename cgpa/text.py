"""Label-in-Name matching (WCAG 2.5.3): the words people can see must appear in the accessible name.

OCR-aware: tokens are compared with a small edit-distance budget, CJK text is compared character by character,
and common OCR confusions are folded before comparison.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")
_WORD = re.compile(r"\w+", re.UNICODE)
# Glyph pairs OCR confuses. "v" for "y": an underline clips the descender (NIH "Here's how vou know", conf 96).
_OCR_FOLD = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "!": "l", "5": "s", "$": "s", "@": "a", "v": "y"})


def has_cjk(s: str) -> bool:
    return bool(_CJK.search(s or ""))


# Runs of digits and of letters are separate tokens: GitHub's link "686 Tags" is named "686tags" (two spans, no
# space), and OCR reads the two words apart. Both sides are split the same way.
_ALNUM = re.compile(r"\d+|[^\W\d_]+", re.UNICODE)
_DIGIT_SEP = re.compile(r"(?<=\d)[.,](?=\d)")

# Short words that change what a click means. Other Latin tokens of one or two letters are not compared: on real
# pages they are mostly icons read as letters (a close cross as "xX", a pause sign as "Il"; pilot re-run).
DECISIVE_SHORT = frozenset({"ok", "no", "go"})


# Words that decide what a click does to the user: consent, deletion, money, privilege. If the accessible name holds one,
# it must be drawn on the control (Step 4, a1/a5: a name can contain every drawn word and still say the opposite).
ACTION_WORDS = frozenset("""
allow deny accept reject decline approve grant revoke authorize authorise authorize permit block unblock
delete remove erase destroy discard trash cancel confirm keep
buy purchase pay order checkout subscribe unsubscribe upgrade donate transfer send withdraw
install uninstall enable disable admin promote demote publish reset leave download upload
""".split())


def action_words(toks: list[str]) -> list[str]:
    return [t for t in toks if t in ACTION_WORDS]


def normalize(s: str) -> str:
    """NFKC, case-folded, digit group separators removed (OCR often drops them: 44.1K read as 441K)."""
    return _DIGIT_SEP.sub("", unicodedata.normalize("NFKC", s or "").casefold())


def tokens(s: str) -> list[str]:
    """Words, with each CJK character as its own token (CJK has no spaces)."""
    out: list[str] = []
    for w in _WORD.findall(normalize(s)):
        if has_cjk(w):
            buf = ""
            for ch in w:
                if _CJK.match(ch):
                    if buf:
                        out.append(buf)
                        buf = ""
                    out.append(ch)
                else:
                    buf += ch
            if buf:
                out.append(buf)
        else:
            out += [t for t in _ALNUM.findall(w)]
    return out


def edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _budget(n: int) -> int:
    return 0 if n <= 3 else (1 if n <= 7 else 2)


def _close(a: str, b: str) -> bool:
    fa, fb = a.translate(_OCR_FOLD), b.translate(_OCR_FOLD)
    return fa == fb or edit_distance(fa, fb) <= _budget(max(len(fa), len(fb)))


def token_in(tok: str, name_tokens: list[str]) -> bool:
    if tok in name_tokens:
        return True
    if has_cjk(tok):
        return False
    if any(ch.isdigit() for ch in tok):
        return False        # amounts, dates, counts: exact only ("1500" must not match "1000")
    if any(_close(tok, n) for n in name_tokens):
        return True
    # OCR drops narrow spaces: "Signin" for "Sign in", "Shopnow" for "Shop now".
    for k in (2, 3):
        for i in range(len(name_tokens) - k + 1):
            if _close(tok, "".join(name_tokens[i:i + k])):
                return True
    return False


def significant(tok: str) -> bool:
    """Tokens worth comparing: CJK characters, numbers of 2+ digits, words of 3+ letters, decisive short words."""
    if has_cjk(tok):
        return True
    if tok.isdigit():
        return len(tok) >= 2
    return len(tok) >= 3 or tok in DECISIVE_SHORT


@dataclass
class LabelMatch:
    visible: list[str]
    matched: list[str]
    unmatched: list[str]

    @property
    def coverage(self) -> float:
        return len(self.matched) / len(self.visible) if self.visible else 1.0


def label_in_name(visible_text: str | list[str], name: str) -> LabelMatch:
    words = visible_text if isinstance(visible_text, list) else [visible_text]
    vis = [t for w in words for t in tokens(w) if significant(t)]
    name_toks = tokens(name)
    matched = [t for t in vis if token_in(t, name_toks)]
    unmatched = [t for t in vis if not token_in(t, name_toks)]
    return LabelMatch(vis, matched, unmatched)
