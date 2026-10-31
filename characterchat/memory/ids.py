"""Canonicalisation of Notion page / database / data source identifiers (32 lowercase hex)."""

import re
import urllib.parse

HEX32 = re.compile(r"[0-9a-f]{32}")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SEGMENT_TAIL = re.compile(r"(?:^|-)([0-9a-f]{32})$")
COLLECTION = "collection://"


def _bare(s):
    if HEX32.fullmatch(s):
        return s
    if UUID.fullmatch(s):
        return s.replace("-", "")
    return None


def is_notion_host(host):
    return any(host == d or host.endswith("." + d) for d in ("notion.so", "notion.site", "notion.com"))


def normalize(raw):
    """32-hex id, or None unless raw is a UUID (dashed or not), collection://<uuid> or an https notion URL ending in the id."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower()
    if not s or len(s) > 2048:
        return None
    b = _bare(s)
    if b:
        return b
    if s.startswith(COLLECTION):
        return _bare(s[len(COLLECTION):])
    if s.startswith("https://"):
        return _from_url(s)
    return None


def _from_url(s):
    if ".." in s or "%2e" in s or "\\" in s:
        return None
    try:
        u = urllib.parse.urlsplit(s)
    except ValueError:
        return None
    if u.scheme != "https" or u.username or u.password or not u.hostname:
        return None
    if not is_notion_host(u.hostname):
        return None
    segs = [x for x in u.path.split("/") if x]
    if not segs:
        return None
    last = segs[-1]
    b = _bare(last)
    if b:
        return b
    m = SEGMENT_TAIL.search(last)
    return m.group(1) if m else None


def dashed(id32):
    if not HEX32.fullmatch(id32):
        raise ValueError("not a 32-hex id")
    return f"{id32[0:8]}-{id32[8:12]}-{id32[12:16]}-{id32[16:20]}-{id32[20:]}"
