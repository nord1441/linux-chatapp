"""Lossless text format for the chat backup page body, byte-compatible with the Android app's BackupTranscript.kt.

Notion Markdown-parses plain text, so everything is written inside fenced code blocks (fixed language name; the
language Notion returns is ignored). One JSON object per line. Backtick, ``<``, ``>``, ``&`` and every control char
are written as ``\\uXXXX`` so a line never holds a raw newline or backtick. Text is split into parts (``p`` of ``n``)
so every emitted JSON line is at most MAX_LINE_CHARS characters.

Kotlin strings are UTF-16: every length, budget and cut here is measured in UTF-16 code units, and unpaired
surrogates are preserved (Python str may hold them). The page is UNTRUSTED: decode never raises.
"""

import enum
import hashlib
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple, Union

VERSION = 1

# Max length of one emitted JSON line, escapes included.
MAX_LINE_CHARS = 1500
MAX_EMOTION_CHARS = 64
MAX_LLM_CHARS = 256

_MIN_TEXT_BUDGET = 100
_PART_CHARS = MAX_LINE_CHARS
_LANG = "txt"
_SEQ_FACTOR = 4
_HASH_BYTES = 6
_HASH_CHARS = _HASH_BYTES * 2
_WORST_INT = "2147483647"
_INT_MAX = 2**31 - 1
_INT_MIN = -(2**31)
_LONG_MAX = 2**63 - 1
_LONG_MIN = -(2**63)

TRUNCATION_MARKER = "…（長すぎるため省略）"


# ---------------------------------------------------------------- UTF-16 helpers

def _units(s: str) -> List[int]:
    b = s.encode("utf-16-le", "surrogatepass")
    return [b[i] | (b[i + 1] << 8) for i in range(0, len(b), 2)]


def _from_units(u: List[int]) -> str:
    return b"".join(x.to_bytes(2, "little") for x in u).decode("utf-16-le", "surrogatepass")


def _ulen(s: str) -> int:
    if s.isascii():
        return len(s)
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _normalize(s: str) -> str:
    """Merge adjacent high+low surrogate code points into one, as a UTF-16 string would hold them."""
    for ch in s:
        if "\ud800" <= ch <= "\udfff":
            return _from_units(_units(s))
    return s


def _is_high(c: int) -> bool:
    return 0xD800 <= c <= 0xDBFF


def _is_low(c: int) -> bool:
    return 0xDC00 <= c <= 0xDFFF


def _cut_units(s: str, max_units: int) -> str:
    """At most max_units UTF-16 units, never splitting a surrogate pair."""
    if _ulen(s) <= max_units:
        return s
    u = _units(s)
    end = max_units - 1 if max_units > 0 and _is_high(u[max_units - 1]) and _is_low(u[max_units]) else max_units
    return _from_units(u[:end])


def _needs_escape(c: int) -> bool:
    return (c < 0x20 or c == 0x7F or c == 0x2028 or c == 0x2029 or c in (0x60, 0x3C, 0x3E, 0x26)
            or 0xD800 <= c <= 0xDFFF)


def _escaped_width(c: int) -> int:
    if c == 0x22 or c == 0x5C:
        return 2
    return 6 if _needs_escape(c) else 1


def _cut_escaped(s: str, max_width: int) -> str:
    u = _units(s)
    size = 0
    i = 0
    while i < len(u):
        pair = _is_high(u[i]) and i + 1 < len(u) and _is_low(u[i + 1])
        w = 2 if pair else _escaped_width(u[i])
        if size + w > max_width:
            break
        size += w
        i += 2 if pair else 1
    return _from_units(u[:i])


def _quote(s: str) -> str:
    u = _units(s)
    out = ['"']
    i = 0
    n = len(u)
    while i < n:
        c = u[i]
        if _is_high(c) and i + 1 < n and _is_low(u[i + 1]):
            out.append(_from_units([c, u[i + 1]]))
            i += 2
            continue
        if c == 0x22:
            out.append('\\"')
        elif c == 0x5C:
            out.append("\\\\")
        elif _needs_escape(c):
            out.append("\\u%04x" % c)
        else:
            out.append(chr(c))
        i += 1
    out.append('"')
    return "".join(out)


def _quote_or_null(s: Optional[str]) -> str:
    return "null" if s is None else _quote(s)


def _split(text: str, budget: int) -> List[str]:
    """Parts whose ESCAPED length is at most budget; never cuts a surrogate pair. "" is one empty part."""
    if text == "":
        return [""]
    u = _units(text)
    parts = []
    start = 0
    size = 0
    i = 0
    while i < len(u):
        pair = _is_high(u[i]) and i + 1 < len(u) and _is_low(u[i + 1])
        w = 2 if pair else _escaped_width(u[i])
        if size + w > budget:
            parts.append(_from_units(u[start:i]))
            start = i
            size = 0
        size += w
        i += 2 if pair else 1
    parts.append(_from_units(u[start:]))
    return parts


# ---------------------------------------------------------------- limits / fitting

@dataclass(frozen=True)
class Limits:
    max_messages: int = 20_000
    max_message_chars: int = 200_000
    max_total_chars: int = 8_000_000


def fit_text(text: str) -> str:
    """text unchanged when within the default per-message limit, else cut and ended with TRUNCATION_MARKER."""
    mx = Limits().max_message_chars
    if _ulen(text) <= mx:
        return text
    return _cut_units(text, mx - _ulen(TRUNCATION_MARKER)) + TRUNCATION_MARKER


def fit_labels(emotion: Optional[str], llm: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Cut emotion to 64 and llm to 256 UTF-16 units, then llm by its escaped width so encode accepts the pair."""
    e = None if emotion is None else _cut_units(emotion, MAX_EMOTION_CHARS)
    if llm is None:
        return e, None
    l = _cut_units(llm, MAX_LLM_CHARS)
    fixed = _ulen(_line_json(_INT_MAX, _WORST_INT, _WORST_INT, "assistant", '""', e, _LONG_MIN, None,
                             "0" * _HASH_CHARS)) - len("null")
    room = MAX_LINE_CHARS - _MIN_TEXT_BUDGET - fixed - 2  # the llm's quotes
    return e, _cut_escaped(l, max(room, 0))


# ---------------------------------------------------------------- lines / chain

@dataclass(frozen=True)
class Line:
    """prev_hash: None = line written before chains existed (not checked), "" = the first message,
    otherwise chain_hash of the previous message. Defaults to None (as Kotlin): no "h" field is written."""
    seq: int
    role: str
    text: str
    emotion: Optional[str]
    created_at: int
    llm_label: Optional[str]
    prev_hash: Optional[str] = None


def chain_hash(line: Line) -> str:
    """Short fingerprint of a message (seq, role, time, text); labels are not part of it. Unpaired surrogates
    become '?' exactly as Kotlin's toByteArray(UTF_8) does."""
    data = f"{line.seq}\n{line.role}\n{line.created_at}\n{line.text}".encode("utf-8", "replace")
    return hashlib.sha256(data).digest()[:_HASH_BYTES].hex()


class Reject(enum.Enum):
    UNKNOWN_VERSION = "UNKNOWN_VERSION"
    CORRUPT = "CORRUPT"
    TOO_LARGE = "TOO_LARGE"


@dataclass(frozen=True)
class Ok:
    """lines are in ascending seq order, duplicate seqs removed (first complete copy wins)."""
    sync_id: str
    lines: List[Line]


@dataclass(frozen=True)
class Rejected:
    reason: Reject


Decoded = Union[Ok, Rejected]

_ROLES = ("user", "assistant")


def _block(body_lines: List[str]) -> str:
    return "```%s\n%s\n```" % (_LANG, "\n".join(body_lines))


def header(sync_id: str) -> str:
    """First block of the page body: format version and syncId."""
    return _block(['{"v":%d,"sync":%s}' % (VERSION, _quote(sync_id))])


def _line_json(seq, p, n, role, text_json, emotion, at, llm, prev_hash) -> str:
    s = ('{"seq":%s,"p":%s,"n":%s,"role":%s,"text":%s,"emotion":%s,"at":%s,"llm":%s'
         % (seq, p, n, _quote(role), text_json, _quote_or_null(emotion), at, _quote_or_null(llm)))
    if prev_hash is not None:
        s += ',"h":%s' % _quote(prev_hash)
    return s + "}"


def encode(lines: List[Line]) -> str:
    """Body to append: one code block with one JSON line per message part; "" for no lines.
    Raises ValueError where Kotlin throws IllegalArgumentException."""
    out: List[str] = []
    limits = Limits()
    for l in lines:
        if l.role not in _ROLES:
            raise ValueError("role must be user or assistant")
        for name, v, lo, hi in (("seq", l.seq, 0, _INT_MAX), ("created_at", l.created_at, _LONG_MIN, _LONG_MAX)):
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(name + " must be an int")
            if v < lo or v > hi:
                raise ValueError(name + " out of range")
        if _ulen(l.text) > limits.max_message_chars:
            raise ValueError("text too long")
        if l.emotion is not None and _ulen(l.emotion) > MAX_EMOTION_CHARS:
            raise ValueError("emotion too long")
        if l.llm_label is not None and _ulen(l.llm_label) > MAX_LLM_CHARS:
            raise ValueError("llm label too long")
        if l.prev_hash is not None and _ulen(l.prev_hash) > _HASH_CHARS:
            raise ValueError("prev hash too long")

        def fmt(p, n, text_json, l=l):
            return _line_json(l.seq, p, n, l.role, text_json, l.emotion, l.created_at, l.llm_label, l.prev_hash)

        budget = MAX_LINE_CHARS - _ulen(fmt(_WORST_INT, _WORST_INT, '""'))
        if budget < _MIN_TEXT_BUDGET:
            raise ValueError("emotion / llm label leave no room in the line")
        parts = _split(l.text, budget)
        for p, t in enumerate(parts):
            out.append(fmt(str(p), str(len(parts)), _quote(t)))
    return "" if not out else _block(out)


# ---------------------------------------------------------------- decode

class _Rejection(Exception):
    def __init__(self, reason: Reject):
        super().__init__(reason)
        self.reason = reason


def _reject(reason: Reject):
    raise _Rejection(reason)


class _Lit:
    """A non-string JSON primitive; content is its raw token (number, true, false, null)."""
    __slots__ = ("content",)

    def __init__(self, content: str):
        self.content = content


_JSON_WS = " \t\r\n"
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_LIT_STOP = set('{}[],:"' + _JSON_WS)
_HEX = set("0123456789abcdefABCDEF")


class _Parser:
    """JSON reader matching kotlinx.serialization's strict parser where it matters: non-string primitives are kept
    as raw tokens (so `01` is a valid number token), duplicate keys keep the last value."""

    def __init__(self, s: str):
        self.s = s
        self.i = 0

    def fail(self):
        raise ValueError("bad json")

    def ws(self):
        s, i = self.s, self.i
        while i < len(s) and s[i] in _JSON_WS:
            i += 1
        self.i = i

    def parse_all(self):
        v = self.value()
        self.ws()
        if self.i != len(self.s):
            self.fail()
        return v

    def value(self):
        self.ws()
        s = self.s
        if self.i >= len(s):
            self.fail()
        c = s[self.i]
        if c == "{":
            return self.obj()
        if c == "[":
            return self.arr()
        if c == '"':
            return self.string()
        j = self.i
        while j < len(s) and s[j] not in _LIT_STOP:
            j += 1
        if j == self.i:
            self.fail()
        lit = s[self.i:j]
        self.i = j
        return _Lit(lit)

    def obj(self):
        self.i += 1
        d = {}
        self.ws()
        if self.i < len(self.s) and self.s[self.i] == "}":
            self.i += 1
            return d
        while True:
            self.ws()
            if self.i >= len(self.s) or self.s[self.i] != '"':
                self.fail()
            k = self.string()
            self.ws()
            if self.i >= len(self.s) or self.s[self.i] != ":":
                self.fail()
            self.i += 1
            d[k] = self.value()
            self.ws()
            if self.i >= len(self.s):
                self.fail()
            c = self.s[self.i]
            self.i += 1
            if c == "}":
                return d
            if c != ",":
                self.fail()

    def arr(self):
        self.i += 1
        a = []
        self.ws()
        if self.i < len(self.s) and self.s[self.i] == "]":
            self.i += 1
            return a
        while True:
            a.append(self.value())
            self.ws()
            if self.i >= len(self.s):
                self.fail()
            c = self.s[self.i]
            self.i += 1
            if c == "]":
                return a
            if c != ",":
                self.fail()

    def string(self) -> str:
        s = self.s
        i = self.i + 1
        out = []
        while True:
            if i >= len(s):
                self.fail()
            c = s[i]
            if c == '"':
                self.i = i + 1
                return _normalize("".join(out))
            if c == "\\":
                i += 1
                if i >= len(s):
                    self.fail()
                e = s[i]
                if e == "u":
                    h = s[i + 1:i + 5]
                    if len(h) != 4 or any(x not in _HEX for x in h):
                        self.fail()
                    out.append(chr(int(h, 16)))
                    i += 5
                    continue
                if e not in _ESCAPES:
                    self.fail()
                out.append(_ESCAPES[e])
                i += 1
                continue
            out.append(c)
            i += 1


_INT_RE = re.compile(r"[+-]?[0-9]+")
_VERSION_DIGITS = re.compile(r"-?[0-9]+")
_OPEN_FENCE = re.compile(r" {0,3}(`{3,})[^`]*")
_CLOSE_FENCE = re.compile(r" {0,3}(`{3,})[ \t]*")


def _parse_object(s: str) -> dict:
    v = _Parser(s).parse_all()
    if not isinstance(v, dict):
        _reject(Reject.CORRUPT)
    return v


def _num(o: dict, key: str, lo: int, hi: int) -> int:
    v = o.get(key)
    if not isinstance(v, _Lit) or not _INT_RE.fullmatch(v.content):
        _reject(Reject.CORRUPT)
    n = int(v.content)
    if n < lo or n > hi:
        _reject(Reject.CORRUPT)
    return n


def _string(o: dict, key: str) -> Optional[str]:
    v = o.get(key)
    return v if isinstance(v, str) else None


def _string_or_null(o: dict, key: str) -> Optional[str]:
    if key not in o:
        _reject(Reject.CORRUPT)
    v = o[key]
    if isinstance(v, _Lit) and v.content == "null":
        return None
    if not isinstance(v, str):
        _reject(Reject.CORRUPT)
    return v


def _code_blocks(page: str) -> List[List[str]]:
    start = page.rfind("<content>")
    text = page[start + len("<content>"):] if start >= 0 else page
    if start >= 0:
        text = text.split("</content>", 1)[0]
    blocks: List[List[str]] = []
    current: Optional[List[str]] = None
    fence_len = 0
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        if current is None:
            m = _OPEN_FENCE.fullmatch(line)
            if m is None:
                continue
            fence_len = len(m.group(1))
            current = []
        else:
            m = _CLOSE_FENCE.fullmatch(line)
            if m is not None and len(m.group(1)) >= fence_len:
                blocks.append(current)
                current = None
            elif line.strip() != "":
                current.append(line.strip())
    if current is not None:
        _reject(Reject.CORRUPT)  # unterminated fence: truncated page
    return blocks


class _Group:
    def __init__(self, n, role, emotion, at, llm, prev_hash):
        self.n, self.role, self.emotion, self.at, self.llm, self.prev_hash = n, role, emotion, at, llm, prev_hash
        self.parts = {}


def _chain_fits(seq: int, prev_hash: str, done: dict) -> bool:
    if seq == 0:
        return prev_hash == ""
    prev = done.get(seq - 1)
    return prev is not None and chain_hash(prev) == prev_hash


def _decode_unsafe(page: str, limits: Limits) -> Ok:
    if _ulen(page) > limits.max_total_chars * 8 + 1_000_000:
        _reject(Reject.TOO_LARGE)
    blocks = _code_blocks(page)
    if not blocks:
        _reject(Reject.CORRUPT)
    header_lines = blocks[0]
    if not header_lines:
        _reject(Reject.CORRUPT)
    h = _parse_object(header_lines[0])
    # version first: a future header may have any other shape
    vv = h.get("v")
    if not isinstance(vv, _Lit):
        _reject(Reject.CORRUPT)
    v = vv.content
    if not _VERSION_DIGITS.fullmatch(v):
        _reject(Reject.CORRUPT)
    if v.startswith("-"):
        _reject(Reject.CORRUPT)
    digits = v.lstrip("0")
    if len(digits) > 1 or (len(digits) == 1 and int(digits) > VERSION):
        _reject(Reject.UNKNOWN_VERSION)
    if digits == "":
        _reject(Reject.CORRUPT)
    if len(header_lines) != 1:
        _reject(Reject.CORRUPT)
    sync = _string(h, "sync")
    if sync is None:
        _reject(Reject.CORRUPT)

    max_lines = 2 * (limits.max_messages + limits.max_total_chars // _PART_CHARS + 1)
    line_count = 0
    total = 0
    done: dict = {}
    pending: dict = {}

    for b in range(1, len(blocks)):
        for raw in blocks[b]:
            line_count += 1
            if line_count > max_lines:
                _reject(Reject.TOO_LARGE)
            o = _parse_object(raw)
            seq = _num(o, "seq", _INT_MIN, _INT_MAX)
            p = _num(o, "p", _INT_MIN, _INT_MAX)
            n = _num(o, "n", _INT_MIN, _INT_MAX)
            role = _string(o, "role")
            if role is None:
                _reject(Reject.CORRUPT)
            text = _string(o, "text")
            if text is None:
                _reject(Reject.CORRUPT)
            emotion = _string_or_null(o, "emotion")
            at = _num(o, "at", _LONG_MIN, _LONG_MAX)
            llm = _string_or_null(o, "llm")
            prev_hash = None
            if "h" in o:
                prev_hash = _string(o, "h")
                if prev_hash is None:
                    _reject(Reject.CORRUPT)
            if role not in _ROLES:
                _reject(Reject.CORRUPT)
            if seq < 0 or seq > limits.max_messages * _SEQ_FACTOR:
                _reject(Reject.CORRUPT)
            if n < 1 or p < 0 or p >= n:
                _reject(Reject.CORRUPT)
            if n > max(limits.max_message_chars, 1):
                _reject(Reject.TOO_LARGE)
            text_len = _ulen(text)
            if text_len > limits.max_message_chars:
                _reject(Reject.TOO_LARGE)
            elen = 0 if emotion is None else _ulen(emotion)
            llen = 0 if llm is None else _ulen(llm)
            if elen > MAX_EMOTION_CHARS or llen > MAX_LLM_CHARS:
                _reject(Reject.TOO_LARGE)
            if seq in done:
                continue  # retry wrote this message again: first complete copy wins
            if prev_hash is not None and _ulen(prev_hash) > _HASH_CHARS:
                _reject(Reject.CORRUPT)
            # a chained line that does not continue what was accepted so far belongs to a stale writer
            if prev_hash is not None and not _chain_fits(seq, prev_hash, done):
                continue

            g = pending.get(seq)
            if g is None:
                g = pending[seq] = _Group(n, role, emotion, at, llm, prev_hash)
            if g.n != n or g.role != role or g.emotion != emotion or g.at != at or g.llm != llm:
                _reject(Reject.CORRUPT)
            g.parts.setdefault(p, text)
            if len(g.parts) == n:
                full = _normalize("".join(g.parts[i] for i in range(n)))
                full_len = _ulen(full)
                if full_len > limits.max_message_chars:
                    _reject(Reject.TOO_LARGE)
                total += full_len + elen + llen
                if total > limits.max_total_chars:
                    _reject(Reject.TOO_LARGE)
                del pending[seq]
                done[seq] = Line(seq, role, full, emotion, at, llm, g.prev_hash)
                if len(done) > limits.max_messages:
                    _reject(Reject.TOO_LARGE)
    if pending:
        _reject(Reject.CORRUPT)
    return Ok(sync, [done[k] for k in sorted(done)])


def decode(page_content: str, limits: Limits = Limits()) -> Decoded:
    """Never raises; any problem yields Rejected instead of a partial result."""
    try:
        return _decode_unsafe(page_content, limits)
    except _Rejection as e:
        return Rejected(e.reason)
    except (Exception, RecursionError):
        return Rejected(Reject.CORRUPT)
