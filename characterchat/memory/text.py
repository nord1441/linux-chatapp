"""Neutralizes text the APP writes to Notion (titles, summaries) so it is inert and passes the policy.

`<` `>` `\\` become `‹` `›` `∖`; `![`, `[^`, `://`, `notion.so/.site`, entity starts and 24+ hex runs get `·`
inserted; control / format characters are dropped. Matching runs on an NFKC / lowercase / whitespace-free skeleton.
"""

import re
import unicodedata

TITLE_MAX = 100
SUMMARY_MAX = 1000
MARK = "·"
ELLIPSIS = "…"
ZWJ = "‍"
HEX_CHUNK = 8

TITLE_SPACE = re.compile(r"[ \t\n]+")
BLANK_RUN = re.compile(r"\n{4,}")
PATTERNS = [(re.compile(r"://"), 1), (re.compile(r"notion\.(?:so|site)"), 6), (re.compile(r"!\["), 1),
            (re.compile(r"\[\^"), 1), (re.compile(r"&(?=#|[a-z][a-z0-9]*;)"), 1)]
HEX_RUN = re.compile(r"[0-9a-f]{24,}")


def _nfkc(c):
    return unicodedata.normalize("NFKC", c)


def title(raw):
    """Single line, at most TITLE_MAX code points."""
    return _truncate(_break_patterns(TITLE_SPACE.sub(" ", _clean(raw, False)).strip()), TITLE_MAX)


def summary(raw):
    """Multi-line, at most two consecutive blank lines, at most SUMMARY_MAX code points."""
    lines = "\n".join(line.rstrip() for line in _clean(raw, True).split("\n"))
    return _truncate(_break_patterns(BLANK_RUN.sub("\n\n\n", lines).strip()), SUMMARY_MAX)


def _clean(raw, keep_newlines):
    s = raw.replace("\r\n", "\n").replace("\r", "\n").replace(" ", "\n").replace(" ", "\n")
    out = []
    for c in s:
        cat = unicodedata.category(c)
        if c == "\n":
            out.append("\n" if keep_newlines else " ")
        elif c == "\t":
            out.append(" ")
        elif c == ZWJ:
            out.append(c)
        elif cat in ("Cc", "Cf", "Cs") or c == "͏":
            continue
        else:
            n = _nfkc(c)
            if "<" in n:
                out.append("‹")
            elif ">" in n:
                out.append("›")
            elif "\\" in n:
                out.append("∖")
            else:
                out.append(c)
    return "".join(out)


def _skeleton(s):
    sk = []
    origin = []
    for i, c in enumerate(s):
        for ch in _nfkc(c):
            cat = unicodedata.category(ch)
            if ch.isspace() or cat in ("Pd", "Cf", "Mn"):
                continue
            sk.append(ch.lower())
            origin.append(i)
    return "".join(sk), origin


def _break_patterns(s):
    for _ in range(3):
        inserts, replaces = set(), set()
        sk, origin = _skeleton(s)

        def break_before(k):
            if k >= len(origin):
                return
            if k > 0 and origin[k] == origin[k - 1]:
                replaces.add(origin[k])
            else:
                inserts.add(origin[k])

        for rx, offset in PATTERNS:
            for m in rx.finditer(sk):
                break_before(m.start() + offset)
        for m in HEX_RUN.finditer(sk):
            k = m.start() + HEX_CHUNK
            while k <= m.end() - 1:
                break_before(k)
                k += HEX_CHUNK
        if not inserts and not replaces:
            return s
        chars = list(s)
        for at in sorted(inserts | replaces, reverse=True):
            if at in replaces:
                chars[at] = MARK
            else:
                chars.insert(at, MARK)
        s = "".join(chars)
    return s


def _truncate(s, n):
    if len(s) <= n:
        return s
    return s[:n - 1].rstrip() + ELLIPSIS
