"""Readers of Notion MCP `notion-fetch` output: a page's direct parent and a database's data sources / schema.

Assumed formats as in the Android app (not verified against a live server). Only the structured header (text before
the first <properties>/<content>/<rows>) is read so body text cannot forge structure; anything odd fails closed.
"""

import json
import re

from . import ids

MAX_INPUT = 4_000_000
UNREADABLE = "データベースの構造を読み取れませんでした"
MAX_PROPERTIES = 500

TITLE, TEXT, DATE, SELECT, MULTI_SELECT, NUMBER, CHECKBOX, URL, EMAIL, PHONE, PEOPLE, FILES, RELATION, ROLLUP, \
    FORMULA, STATUS, UNIQUE_ID, CREATED_TIME, LAST_EDITED_TIME, OTHER = (
        "TITLE", "TEXT", "DATE", "SELECT", "MULTI_SELECT", "NUMBER", "CHECKBOX", "URL", "EMAIL", "PHONE", "PEOPLE",
        "FILES", "RELATION", "ROLLUP", "FORMULA", "STATUS", "UNIQUE_ID", "CREATED_TIME", "LAST_EDITED_TIME", "OTHER")
DENIED_FOR_LLM = {PEOPLE, FILES, RELATION, ROLLUP, OTHER}


class SchemaUnreadable(Exception):
    pass


def unwrap(raw):
    t = raw.lstrip()
    if not t.startswith("{"):
        return raw
    try:
        obj = json.loads(t)
    except Exception:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        return None
    return obj["text"]


ATTR = re.compile(r'\s*([A-Za-z_][-A-Za-z0-9_:.]*)\s*=\s*"([^"]*)"')
TAG_END = re.compile(r"\s*/?\s*")


def single_url_attribute(attrs):
    pos = 0
    urls = []
    while True:
        m = ATTR.match(attrs, pos)
        if not m or m.end() == pos:
            break
        if m.group(1).lower() == "url":
            urls.append(m.group(2))
        pos = m.end()
    if not TAG_END.fullmatch(attrs[pos:]):
        return None
    return urls[0] if len(urls) == 1 else None


# ---- page parent ---------------------------------------------------------------------------------------------------

_P_BODY = re.compile(r"<\s*(properties|content)\b", re.I)
_OPEN = re.compile(r"<\s*ancestor-path\s*>", re.I)
_CLOSE = re.compile(r"<\s*/\s*ancestor-path\s*>", re.I)
_BLOCK_TAG = re.compile(r'\s*<\s*([a-z0-9-]+)((?:\s+[A-Za-z_][-A-Za-z0-9_:.]*\s*=\s*"[^"<>]*")*)\s*/?\s*>', re.I)


def direct_parent_id(fetch_output):
    if len(fetch_output) > MAX_INPUT:
        return None
    text = unwrap(fetch_output)
    if text is None:
        return None
    m = _P_BODY.search(text)
    header = text[:m.start()] if m else text
    opens, closes = list(_OPEN.finditer(header)), list(_CLOSE.finditer(header))
    if len(opens) != 1 or len(closes) != 1:
        return None
    start, end = opens[0].end(), closes[0].start()
    if end < start:
        return None
    block = header[start:end]
    tags = []
    pos = 0
    while True:
        t = _BLOCK_TAG.match(block, pos)
        if not t or t.end() == pos:
            break
        tags.append(t)
        pos = t.end()
    if not tags or block[pos:].strip():
        return None
    first = tags[0]
    if not first.group(1).lower().startswith("parent-"):
        return None
    url = single_url_attribute(first.group(2))
    return ids.normalize(url.replace("&amp;", "&")) if url is not None else None


# ---- database schema -----------------------------------------------------------------------------------------------

_S_BODY = re.compile(r"<\s*(content|properties|rows)\b", re.I)
_DATA_SOURCE_TAG = re.compile(r'<\s*data-source((?:\s+[A-Za-z_][-A-Za-z0-9_:.]*\s*=\s*"[^"<>]*")*)\s*/?\s*>', re.I)
_CURLY = re.compile(r"^\{\{(.*)\}\}$", re.S)
_CREATE = re.compile(r"\bCREATE\s+TABLE\b", re.I)


def _block(name):
    return re.compile(rf"<\s*{name}\s*>", re.I), re.compile(rf"<\s*/\s*{name}\s*>", re.I)


_STATE = _block("data-source-state")
_SQLITE = _block("sqlite-table")


def _header(raw):
    if len(raw) > MAX_INPUT:
        return None
    text = unwrap(raw)
    if text is None:
        return None
    m = _S_BODY.search(text)
    return text[:m.start()] if m else text


def data_source_ids(fetch_output):
    header = _header(fetch_output)
    if header is None:
        return []
    out = []
    for m in _DATA_SOURCE_TAG.finditer(header):
        url = single_url_attribute(m.group(1))
        if url is None:
            continue
        c = _CURLY.match(url.strip())
        u = (c.group(1) if c else url).strip()
        if not u.lower().startswith("collection://"):
            continue
        n = ids.normalize(u)
        if n and n not in out:
            out.append(n)
    return out


def schema(fetch_output):
    """(title_property, {name: type}); raises SchemaUnreadable."""
    try:
        r = _parse_schema(fetch_output)
    except (Exception, RecursionError):
        r = None
    if r is None:
        raise SchemaUnreadable(UNREADABLE)
    return r


def _parse_schema(raw):
    if len(raw) > MAX_INPUT:
        return None
    t = raw.lstrip()
    if t.startswith("{"):
        obj = json.loads(t)
        if not isinstance(obj, dict):
            return None
        if "text" not in obj:
            return _from_json(obj)
        if not isinstance(obj["text"], str):
            return None
    header = _header(raw)
    if header is None:
        return None
    state = _single_block(header, _STATE)
    if state is not None:
        try:
            js = json.loads(state.strip())
        except Exception:
            js = None
        if isinstance(js, dict):
            r = _from_json(js)
            if r is not None:
                return r
    sql = _single_block(header, _SQLITE)
    return _from_create_table(sql) if sql is not None else None


def _single_block(header, tags):
    opens, closes = list(tags[0].finditer(header)), list(tags[1].finditer(header))
    if not opens and not closes:
        return None
    if len(opens) != 1 or len(closes) != 1:
        raise ValueError("ambiguous block")
    start, end = opens[0].end(), closes[0].start()
    if end < start:
        raise ValueError("bad block")
    return header[start:end]


def _from_json(obj):
    m = obj.get("schema") if isinstance(obj.get("schema"), dict) else obj.get("properties") if isinstance(obj.get("properties"), dict) else obj
    if not m or len(m) > MAX_PROPERTIES:
        return None
    props = {}
    for name, v in m.items():
        tn = v if isinstance(v, str) else v.get("type") if isinstance(v, dict) and isinstance(v.get("type"), str) else None
        if tn is None or not name.strip():
            return None
        props[name] = type_of(tn)
    return _with_title(props)


_QUOTED_COLUMN = re.compile(r'^"((?:[^"]|"")+)"\s*([A-Za-z_]+)?')
_BARE_COLUMN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z_]+)")
_SKIP_BARE = {"url", "createdtime", "id", "primary", "unique", "check", "foreign", "constraint"}
_EXPANDED = re.compile(r"^(date|place):(.+):([A-Za-z_]+)$", re.I)
_USER_DEFINED = re.compile(r"^userDefined:(.+)$", re.I)
_QUOTED_TEXT = re.compile(r"\"[^\"]*\"|'[^']*'|\[[^\]]*]")


def _from_create_table(block):
    c = _CREATE.search(block)
    if not c:
        return None
    open_i = block.find("(", c.end())
    if open_i < 0:
        return None
    props = {}
    for definition, comment in _split_columns(block[open_i + 1:]):
        line = definition.strip().rstrip(",").strip()
        if not line or line in (")", ");"):
            continue
        q = _QUOTED_COLUMN.match(line)
        if q:
            column, sql_type = q.group(1).replace('""', '"'), q.group(2) or ""
        else:
            b = _BARE_COLUMN.match(line)
            if not b or b.group(1).lower() in _SKIP_BARE:
                continue
            column, sql_type = b.group(1), b.group(2)
        e = _EXPANDED.match(column)
        if e and e.group(1).lower() == "date":
            name, typ = e.group(2), DATE
        elif e:
            name, typ = e.group(2), OTHER
        else:
            u = _USER_DEFINED.match(column)
            name, typ = (u.group(1) if u else column), _column_type(sql_type, comment)
        if not name.strip():
            return None
        if name in props and props[name] != typ:
            return None
        props[name] = typ
        if len(props) > MAX_PROPERTIES:
            return None
    return _with_title(props)


def _closing_quote(s, start):
    q = s[start]
    i = start + 1
    while i < len(s):
        if s[i] == q:
            if i + 1 < len(s) and s[i + 1] == q:
                i += 2
                continue
            return i
        i += 1
    return len(s) - 1


def _split_columns(body):
    out = []
    buf = []
    state = {"last": -1}

    def flush(comment=""):
        d = "".join(buf)
        if d.strip():
            out.append([d, comment])
            state["last"] = len(out) - 1
        elif comment and state["last"] >= 0 and not out[state["last"]][1]:
            out[state["last"]][1] = comment
        buf.clear()

    depth = 0
    i = 0
    while i < len(body):
        c = body[i]
        if c in "\"'":
            end = _closing_quote(body, i)
            buf.append(body[i:end + 1])
            i = end
        elif c == "-" and body.startswith("--", i):
            eol = body.find("\n", i)
            eol = len(body) if eol < 0 else eol
            flush(body[i + 2:eol].strip())
            state["last"] = -1
            i = eol
        elif c == "(":
            depth += 1
            buf.append(c)
        elif c == ")":
            if depth == 0:
                flush()
                return [tuple(x) for x in out]
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 0:
            flush()
        elif c == "\n":
            if "".join(buf).strip():
                flush()
            state["last"] = -1
        else:
            buf.append(c)
        i += 1
    flush()
    return [tuple(x) for x in out]


def _column_type(sql_type, comment):
    direct = type_of(sql_type)
    if direct not in (OTHER, TEXT):
        return direct
    if sql_type.lower() == "rich_text":
        return TEXT
    c = comment.lower()
    if "__yes__" in c or "checkbox" in c:
        return CHECKBOX
    bare = _QUOTED_TEXT.sub(" ", c)
    rules = [(r"\btitle\b", TITLE), (r"\b(user|users|people|person)\b", PEOPLE), (r"\bfiles?\b", FILES),
             (r"\brelation\b|\bpage urls?\b", RELATION), (r"\brollup\b", ROLLUP), (r"\bformula\b", FORMULA),
             (r"\bstatus\b", STATUS), (r"\bmulti[-_ ]?select\b|\bany of\b", MULTI_SELECT),
             (r"\bselect\b|\bone of\b", SELECT), (r"\bemail\b", EMAIL), (r"\bphone\b", PHONE)]
    for rx, t in rules:
        if re.search(rx, bare):
            return t
    if sql_type.upper() in ("INTEGER", "REAL", "FLOAT", "DOUBLE", "NUMERIC"):
        return NUMBER
    if sql_type.lower() == "text" or not sql_type:
        return TEXT
    return OTHER


def _with_title(props):
    if not props:
        return None
    titles = [k for k, v in props.items() if v == TITLE]
    if len(titles) != 1:
        return None
    return titles[0], props


def type_of(raw):
    k = raw.strip().lower().replace("-", "_").replace(" ", "_")
    return {"title": TITLE, "rich_text": TEXT, "text": TEXT, "date": DATE, "select": SELECT, "multi_select": MULTI_SELECT,
            "number": NUMBER, "checkbox": CHECKBOX, "url": URL, "email": EMAIL, "phone_number": PHONE, "phone": PHONE,
            "people": PEOPLE, "person": PEOPLE, "files": FILES, "file": FILES, "relation": RELATION, "rollup": ROLLUP,
            "formula": FORMULA, "status": STATUS, "unique_id": UNIQUE_ID, "auto_increment_id": UNIQUE_ID,
            "created_time": CREATED_TIME, "last_edited_time": LAST_EDITED_TIME}.get(k, OTHER)
