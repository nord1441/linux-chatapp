"""The app-side security boundary for the Notion MCP server: the LLM may only search/view, create pages and update
pages inside the dedicated database. Everything is fail-closed (see the Android NotionScopePolicy for the details).

Verdicts: ("allow", args_json) or ("deny", reason, code).
"""

import json
import re
import unicodedata

from ..mcp.tool_host import POLICY, UNVERIFIED
from . import ids, markup

EXPOSED = ("notion-search", "notion-fetch", "notion-create-pages", "notion-update-page")

COLLECTION = "collection://"
DOCS = "notion://docs/"
MAX_ARGS_CHARS = 2_000_000
MAX_DEPTH = 64
MAX_PAGES = 100

SEARCH_KEYS = {"query", "query_type", "data_source_url", "page_url", "teamspace_id", "filters", "sort", "page_size",
               "max_highlight_length", "instructions_version"}
FETCH_KEYS = {"id", "include_discussions", "include_file_urls", "include_transcript", "instructions_version"}
CREATE_KEYS = {"pages", "parent", "allow_async", "instructions_version"}
PAGE_KEYS = {"properties", "content", "icon", "cover", "preserve_internal_links", "is_skill"}
PARENT_KEYS = {"type", "database_id", "data_source_id"}
UPDATE_KEYS = {"page_id", "command", "properties", "content", "position", "icon", "cover", "allow_async",
               "instructions_version", "allow_deleting_content"}
UPDATE_COMMANDS = {"update_properties", "insert_content"}
ID_LIKE = re.compile(r"[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|notion\.(?:so|site)|[a-z]+://", re.I)
DOCS_ID = re.compile(r"notion://docs/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")
PARENT_LIKE = re.compile(r"\s*parent(?:[\s_-]*id)?\s*", re.I)
CUSTOM_EMOJI = re.compile(r":[A-Za-z0-9_-]{1,64}:")
NOTION_ICON = re.compile(r"icons/[A-Za-z0-9_-]{1,64}(?:\.svg)?")
EXPANDED_KEY = re.compile(r"(?:date|place):(.+):[A-Za-z_]+", re.I)
USER_DEFINED = re.compile(r"userDefined:(.+)", re.I)

GENERIC_REASON = "安全性を確認できませんでした"
BAD_ARGS = "引数の形式が正しくありません"
PAGE_UNAVAILABLE = "このページは操作できません（専用データベース内のページとして確認できませんでした）"
RELATION = "プロパティにページ・ユーザーへの参照やURLは使用できません"
CREATE_PARENT = "ページは専用データベースの中にのみ作成できます"


def allow(args):
    return ("allow", json.dumps(args, ensure_ascii=False))


def deny(reason, code=POLICY):
    return ("deny", reason, code)


def _strip_dash_space(s):
    return "".join(c for c in s if not (c.isspace() or unicodedata.category(c) == "Pd"))


def safe(s):
    return "".join(c for c in s if c.isalnum() or c in "_-")[:60] or "?"


def nesting_depth(js):
    depth = mx = 0
    in_str = esc = False
    for c in js:
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
            mx = max(mx, depth)
        elif c in "}]":
            depth -= 1
    return mx


def is_single_emoji(s):
    if not s or len(s) > 32:
        return False
    cps = [ord(c) for c in s]
    first = cps[0]
    regional = 0x1F1E6 <= first <= 0x1F1FF
    if not regional and unicodedata.category(s[0]) != "So":
        return False
    prev = first
    regionals = 1 if regional else 0
    for cp in cps[1:]:
        if cp in (0xFE0F, 0xFE0E, 0x20E3, 0x200D) or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F:
            ok = True
        elif 0x1F1E6 <= cp <= 0x1F1FF:
            regionals += 1
            ok = regional and regionals <= 2
        elif prev == 0x200D:
            ok = unicodedata.category(chr(cp)) == "So"
        else:
            ok = False
        if not ok:
            return False
        prev = cp
    return prev != 0x200D


def property_name_of(key):
    m = EXPANDED_KEY.fullmatch(key)
    if m:
        return m.group(1)
    m = USER_DEFINED.fullmatch(key)
    if m:
        return m.group(1)
    return key


def _property_key(name):
    return markup.normalized(name).strip().lower()


def _is_bool(v):
    return isinstance(v, bool)


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _string(o, key):
    v = o.get(key)
    return v if isinstance(v, str) else None


class NotionScopePolicy:
    """database_id(): current dedicated DB; parent_of(id32): direct parent or None; data_source_ids(): ids of the DB;
    is_known_in_scope(id32): app-created page fast path; denied_property_names(): names the LLM may not write."""

    def __init__(self, database_id, parent_of, data_source_ids=lambda: set(), is_known_in_scope=lambda _: False,
                 denied_property_names=lambda: set()):
        self._db = database_id if callable(database_id) else (lambda: database_id)
        self._parent_of = parent_of
        self._ds = data_source_ids
        self._known = is_known_in_scope
        self._denied = denied_property_names

    @staticmethod
    def is_exposed(tool):
        return tool in EXPOSED

    def audit(self, tool, args_json):
        try:
            return self._audit(tool, args_json)
        except RecursionError:
            return deny(GENERIC_REASON, UNVERIFIED)
        except Exception:
            return deny(GENERIC_REASON, UNVERIFIED)

    def _audit(self, tool, args_json):
        if not self.is_exposed(tool):
            return deny(f"このツールは使用できません（{safe(tool)}）")
        raw_db = self._db()
        db = ids.normalize(raw_db) if raw_db else None
        if db is None:
            return deny("専用データベースが設定されていません")
        if len(args_json) > MAX_ARGS_CHARS or nesting_depth(args_json) > MAX_DEPTH:
            return deny(BAD_ARGS)
        try:
            args = json.loads(args_json)
        except Exception:
            return deny(BAD_ARGS)
        if not isinstance(args, dict):
            return deny(BAD_ARGS)
        return {"notion-search": lambda: self._search(args), "notion-fetch": lambda: self._fetch(args, db),
                "notion-create-pages": lambda: self._create(args, db), "notion-update-page": lambda: self._update(args, db)}[tool]()

    # ---- search -------------------------------------------------------------------------------------------------

    def _search(self, args):
        v = self._unknown_key(args, SEARCH_KEYS)
        if v:
            return v
        query = _string(args, "query")
        if query is None:
            return deny(BAD_ARGS)
        if "query_type" in args and args["query_type"] != "internal":
            return deny("ユーザー検索は使用できません")
        for k in ("page_size", "max_highlight_length"):
            if k in args and not _is_number(args[k]):
                return deny(BAD_ARGS)
        if "instructions_version" in args and _string(args, "instructions_version") is None:
            return deny(BAD_ARGS)
        ds = [ids.normalize(x) for x in self._ds()]
        if any(x is None for x in ds) or len(set(ds)) != 1:
            return deny("検索範囲（専用データベース）を特定できません")
        out = {"query": query}
        if "query_type" in args:
            out["query_type"] = args["query_type"]
        out["data_source_url"] = COLLECTION + ids.dashed(ds[0])
        for k in ("page_size", "max_highlight_length", "instructions_version"):
            if k in args:
                out[k] = args[k]
        return allow(out)

    # ---- fetch --------------------------------------------------------------------------------------------------

    def _fetch(self, args, db):
        v = self._unknown_key(args, FETCH_KEYS)
        if v:
            return v
        for k, val in args.items():
            if k not in ("id", "instructions_version") and isinstance(val, (dict, list)):
                return deny(BAD_ARGS)
        if "instructions_version" in args and _string(args, "instructions_version") is None:
            return deny(BAD_ARGS)
        raw = _string(args, "id")
        if raw is None:
            return deny(BAD_ARGS)
        raw = raw.strip()
        lower = raw.lower()
        if lower.startswith(DOCS):
            if not DOCS_ID.fullmatch(raw):
                return deny(BAD_ARGS)
            the_id = raw
        elif not lower or lower == "memory" or lower.startswith("view://"):
            return deny(PAGE_UNAVAILABLE)
        elif lower.startswith(COLLECTION):
            n = ids.normalize(raw)
            if n is None:
                return deny(BAD_ARGS)
            if n not in self._allowed_parents(db):
                return deny(PAGE_UNAVAILABLE)
            the_id = COLLECTION + ids.dashed(n)
        else:
            n = ids.normalize(raw)
            if n is None:
                return deny(BAD_ARGS)
            if n not in self._allowed_parents(db):
                v = self._page_scope(n, db)
                if v:
                    return v
            the_id = ids.dashed(n)
        out = {k: val for k, val in args.items() if k != "include_discussions"}
        out["id"] = the_id
        return allow(out)

    # ---- create -------------------------------------------------------------------------------------------------

    def _create(self, args, db):
        if "creation_mode" in args:
            return deny("下書きページは作成できません")
        v = self._unknown_key(args, CREATE_KEYS)
        if v:
            return v
        if "allow_async" in args and not _is_bool(args["allow_async"]):
            return deny(BAD_ARGS)
        if "instructions_version" in args and _string(args, "instructions_version") is None:
            return deny(BAD_ARGS)
        pages = args.get("pages")
        if not isinstance(pages, list) or not pages:
            return deny(BAD_ARGS)
        if len(pages) > MAX_PAGES:
            return deny(f"一度に作成できるページは{MAX_PAGES}件までです")
        for p in pages:
            v = self._check_new_page(p)
            if v:
                return v
        parent = args.get("parent")
        if not isinstance(parent, dict):
            return deny(CREATE_PARENT)
        if any(k not in PARENT_KEYS for k in parent):
            return deny(CREATE_PARENT)
        id_keys = [k for k in parent if k != "type"]
        if len(id_keys) != 1:
            return deny(CREATE_PARENT)
        kind = id_keys[0]
        if "type" in parent and _string(parent, "type") != kind:
            return deny(CREATE_PARENT)
        n = ids.normalize(_string(parent, kind)) if _string(parent, kind) else None
        if n is None or n not in self._allowed_parents(db):
            return deny(CREATE_PARENT)
        out = dict(args)
        out["parent"] = {"type": kind, kind: ids.dashed(n)}
        return allow(out)

    def _check_new_page(self, page):
        if not isinstance(page, dict):
            return deny(BAD_ARGS)
        if "template_id" in page:
            return deny("テンプレートは使用できません")
        if "is_skill" in page and page["is_skill"] is not False:
            return deny("スキルページは作成できません")
        v = self._unknown_key(page, PAGE_KEYS)
        if v:
            return v
        if "properties" in page:
            v = self._check_properties(page["properties"])
            if v:
                return v
        if "content" in page:
            v = self._check_content(page["content"])
            if v:
                return v
        if "icon" in page:
            v = self._check_icon(page["icon"])
            if v:
                return v
        if "cover" in page and page["cover"] != "none":
            return deny("カバー画像は使用できません")
        if "preserve_internal_links" in page and not _is_bool(page["preserve_internal_links"]):
            return deny(BAD_ARGS)
        return None

    # ---- update -------------------------------------------------------------------------------------------------

    def _update(self, args, db):
        for k in ("is_skill", "template_id", "verification_status", "verification_expiry_days", "content_updates"):
            if k in args:
                return deny("この更新方法は使用できません")
        v = self._unknown_key(args, UPDATE_KEYS)
        if v:
            return v
        if _string(args, "command") not in UPDATE_COMMANDS:
            return deny("この更新方法は使用できません")
        if "properties" in args:
            v = self._check_properties(args["properties"])
            if v:
                return v
        if "content" in args:
            v = self._check_content(args["content"])
            if v:
                return v
        if "position" in args:
            pos = args["position"]
            if not (isinstance(pos, dict) and len(pos) == 1 and _string(pos, "type") in ("start", "end")):
                return deny("挿入位置は先頭か末尾のみ指定できます")
        if "icon" in args:
            v = self._check_icon(args["icon"])
            if v:
                return v
        if "cover" in args and args["cover"] != "none":
            return deny("カバー画像は使用できません")
        if "allow_async" in args and not _is_bool(args["allow_async"]):
            return deny(BAD_ARGS)
        if "instructions_version" in args and _string(args, "instructions_version") is None:
            return deny(BAD_ARGS)
        pid = _string(args, "page_id")
        n = ids.normalize(pid) if pid else None
        if n is None:
            return deny(BAD_ARGS)
        if n in self._allowed_parents(db):
            return deny(PAGE_UNAVAILABLE)
        v = self._page_scope(n, db)
        if v:
            return v
        out = {k: val for k, val in args.items() if k != "allow_deleting_content"}
        out["page_id"] = ids.dashed(n)
        return allow(out)

    # ---- shared checks ------------------------------------------------------------------------------------------

    def _allowed_parents(self, db):
        out = {db}
        for x in self._ds():
            n = ids.normalize(x)
            if n:
                out.add(n)
        return out

    def _page_scope(self, id32, db):
        if self._guarded(lambda: self._known(id32)) is True:
            return None
        parent = self._guarded(lambda: self._parent_of(id32))
        parent = ids.normalize(parent) if parent else None
        if parent is None:
            return deny(PAGE_UNAVAILABLE, UNVERIFIED)
        return None if parent in self._allowed_parents(db) else deny(PAGE_UNAVAILABLE)

    @staticmethod
    def _guarded(fn):
        try:
            return fn()
        except Exception:
            return None

    def _check_properties(self, props):
        if not isinstance(props, dict):
            return deny(BAD_ARGS)
        if any(PARENT_LIKE.fullmatch(k) for k in props):
            return deny("親の変更は許可されていません")
        for v in props.values():
            r = self._check_property_value(v)
            if r:
                return r
        if props:
            return self._check_property_names(props.keys())
        return None

    def _check_property_names(self, keys):
        denied = self._guarded(lambda: {_property_key(n) for n in self._denied()})
        if denied is None:
            return deny("プロパティの種類を確認できません", UNVERIFIED)
        if not denied:
            return None
        for key in keys:
            name = property_name_of(key)
            if _property_key(key) in denied or _property_key(name) in denied:
                return deny(f"このプロパティは変更できません（{safe(name)[:20]}）")
        return None

    def _check_property_value(self, el):
        if isinstance(el, dict):
            for v in el.values():
                r = self._check_property_value(v)
                if r:
                    return r
            return None
        if isinstance(el, list):
            for e in el:
                if isinstance(e, str) and ids.normalize(e) is not None:
                    return deny(RELATION)
                r = self._check_property_value(e)
                if r:
                    return r
            return None
        if isinstance(el, str):
            if self._looks_like_reference(el):
                return deny(RELATION)
            reason = markup.violation(el)
            return deny(reason) if reason else None
        return None

    @staticmethod
    def _check_content(el):
        if not isinstance(el, str):
            return deny(BAD_ARGS)
        reason = markup.violation(el)
        return deny(reason) if reason else None

    @staticmethod
    def _looks_like_reference(s):
        n = markup.normalized(s)
        return bool(ID_LIKE.search(s) or ID_LIKE.search(n) or ID_LIKE.search(_strip_dash_space(n)))

    @staticmethod
    def _check_icon(v):
        ok = isinstance(v, str) and (v == "none" or CUSTOM_EMOJI.fullmatch(v) or NOTION_ICON.fullmatch(v) or is_single_emoji(v))
        return None if ok else deny("アイコンは絵文字かNotionのアイコンのみ使用できます")

    @staticmethod
    def _unknown_key(o, allowed):
        for k in o:
            if k not in allowed:
                return deny(f"許可されていない引数があります（{safe(k)}）")
        return None
