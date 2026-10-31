"""Allowlist check for LLM-authored Notion-flavored Markdown (fail closed). See the Android NotionMarkup."""

import re
import unicodedata

DENIED_TAGS = {"synced-block", "synced-block-reference", "folder", "custom-block", "meeting-notes", "image", "embed", "pdf",
               "file", "video", "audio", "bookmark", "external_object_instance", "mail", "page", "database", "data-source"}
VETTED_TAGS = {"br", "empty-block", "callout", "details", "summary", "columns", "column", "table", "colgroup", "col", "tr",
               "td", "th", "span"}
ALLOWED_MENTIONS = {"mention-date", "mention-user"}

TAG = re.compile(r"""<\s*/?\s*([A-Za-z][A-Za-z0-9_:.-]*)((?:[^<>"']|"[^"<>]*"|'[^'<>]*')*)""")
NON_TAG_ANGLE = re.compile(r"<(?!\s|/|[^\W_])|<\s*/\s*(?![A-Za-z])")
ATTR = re.compile(r"""([A-Za-z_][-A-Za-z0-9_:.]*)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>]+)))?""")
IMAGE = re.compile(r"!\[")
CITATION = re.compile(r"\[\s*\^")
USER_URL = re.compile(r"user://[A-Za-z0-9-]{1,64}")
INVISIBLE = re.compile("[­͏᠎​-‏‪-‮⁠-⁤﻿]")
ENTITY = re.compile(r"&(#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|lt|gt|quot|apos|amp);")
URLISH_KEYS = ("url", "src", "href", "source", "definition")


def violation(text):
    """A short Japanese reason, or None when allowed."""
    return _violation_in(text) or _violation_in(normalized(text))


def normalized(text):
    n = INVISIBLE.sub("", unicodedata.normalize("NFKC", text))
    for _ in range(3):
        n = _decode_entities(n)
    return INVISIBLE.sub("", unicodedata.normalize("NFKC", n))


def _shown(name):
    return "".join(c for c in name if c.isalnum() or c in "_-")[:60]


def _violation_in(s):
    if IMAGE.search(s):
        return "本文に画像は使用できません"
    if CITATION.search(s):
        return "本文に引用（脚注）は使用できません"
    if NON_TAG_ANGLE.search(s):
        return "本文に「<」で始まる不正な記法があります"
    for m in TAG.finditer(s):
        name = m.group(1).lower()
        shown = _shown(name)
        nxt = s[m.end()] if m.end() < len(s) else None
        if nxt != ">":
            return f"本文のタグの形式が正しくありません（{shown}）"
        if name in DENIED_TAGS:
            return f"本文に同期ブロック・埋め込み・外部参照は使用できません（{shown}）"
        if name.startswith("mention-") and name not in ALLOWED_MENTIONS:
            return f"日付・ユーザー以外のメンションは使用できません（{shown}）"
        if name not in ALLOWED_MENTIONS and name not in VETTED_TAGS:
            return f"本文に未対応のタグがあります（{shown}）"
        if not _attributes_safe(name, m.group(2)):
            return f"本文のタグにURL等の属性は使用できません（{shown}）"
    return None


def _attributes_safe(tag, attrs):
    for a in ATTR.finditer(attrs):
        key = a.group(1).lower()
        value = a.group(2) or a.group(3) or a.group(4) or ""
        if tag == "mention-user" and key == "url" and USER_URL.fullmatch(value):
            continue
        if any(k in key for k in URLISH_KEYS) or key == "style":
            return False
        if _looks_like_url(value):
            return False
    return not _looks_like_url(ATTR.sub(" ", attrs))


def _looks_like_url(v):
    lv = v.lower()
    return "://" in lv or "//" in lv or "data:" in lv or "www." in lv or "url(" in lv


def _code_point(cp):
    if cp is not None and 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
        return chr(cp)
    return "�"


def _decode_entities(s):
    def rep(m):
        e = m.group(1)
        if e == "lt":
            return "<"
        if e == "gt":
            return ">"
        if e == "quot":
            return '"'
        if e == "apos":
            return "'"
        if e == "amp":
            return "&"
        try:
            return _code_point(int(e[2:], 16) if e[:2] in ("#x", "#X") else int(e[1:]))
        except ValueError:
            return "�"

    return ENTITY.sub(rep, s)
