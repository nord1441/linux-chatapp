"""The app's own Notion writes via the Notion MCP tools: session page creation and per-turn summary appends go
through the policy host (same scope rules as the LLM); the app's column DDL uses the raw host with a constant,
regex-checked statement."""

import json
import re
from datetime import datetime

from . import ids, parsers, text as notion_text, tool_call
from .tool_call import NotionWriteError, PERMANENT

PROP_DATE = "日時"
PROP_CHARACTER = "キャラ"
PROP_LLM = "LLM"
REQUIRED = [(PROP_DATE, "DATE"), (PROP_CHARACTER, "RICH_TEXT"), (PROP_LLM, "RICH_TEXT")]
TEXTLIKE = {parsers.TEXT, parsers.SELECT}
_ADD = '(?:ADD COLUMN "(?:日時|キャラ|LLM)" (?:DATE|RICH_TEXT))'
SAFE_STATEMENT = re.compile(f"^{_ADD}(?:; {_ADD})*$")
NOTION_URL = re.compile(r"https://(?:[a-z0-9-]+\.)*notion\.(?:so|site)/[^\s\"'<>)\]}]*", re.I)


def has_required_columns(info):
    return all(name in info.properties for name, _ in REQUIRED)


def is_safe_statement(s):
    return SAFE_STATEMENT.fullmatch(s) is not None


def page_id_from(content, depth=0):
    t = content.strip()
    if t.startswith("{") or t.startswith("["):
        try:
            el = json.loads(t)
        except Exception:
            el = None
        if el is not None:
            first = None
            if isinstance(el, list) and el:
                first = el[0]
            elif isinstance(el, dict) and isinstance(el.get("pages"), list) and el["pages"]:
                first = el["pages"][0]
            if isinstance(first, dict):
                for k in ("id", "url"):
                    if isinstance(first.get(k), str):
                        return ids.normalize(first[k])
                return None
            if depth == 0 and isinstance(el, dict) and isinstance(el.get("text"), str):
                return page_id_from(el["text"], 1)
            return None
    m = NOTION_URL.search(t)
    return ids.normalize(m.group(0)) if m else None


def _local(ms):
    return datetime.fromtimestamp(ms / 1000).astimezone()


class McpNotionWriter:
    def __init__(self, policy_host, raw_host, server_id, info, current_database_id=None, page_database_of=lambda _: None,
                 timeout=60):
        self._policy = policy_host
        self._raw = raw_host
        self._info = info
        self._current = current_database_id
        self._page_db = page_database_of
        self._timeout = timeout
        self._create = f"{server_id}__notion-create-pages"
        self._update = f"{server_id}__notion-update-page"
        self._ddl = f"{server_id}__notion-update-data-source"

    @staticmethod
    def _db_changed():
        return NotionWriteError(PERMANENT, "データベースが変更されました")

    def create_session_page(self, database_id, title, character_name, llm_label, started_at_ms):
        if self._current is not None:
            wanted = ids.normalize(database_id)
            cur = self._current()
            if wanted is None or (ids.normalize(cur) if cur else None) != wanted:
                raise self._db_changed()
        db = self._info.get(database_id)
        props = {db.title_property: notion_text.title(title)}
        if db.properties.get(PROP_DATE) == parsers.DATE and db.title_property != PROP_DATE:
            props[f"date:{PROP_DATE}:start"] = _local(started_at_ms).isoformat(timespec="seconds")
            props[f"date:{PROP_DATE}:is_datetime"] = 1
        for name, value in ((PROP_CHARACTER, character_name), (PROP_LLM, llm_label)):
            if name != db.title_property and db.properties.get(name) in TEXTLIKE:
                props[name] = notion_text.title(value)
        parent = {"data_source_id": ids.dashed(db.data_source_ids[0])} if db.data_source_ids else \
            {"database_id": ids.dashed(db.database_id)}
        args = {"pages": [{"properties": props}], "parent": parent, "allow_async": False}
        out = tool_call.call(self._policy, self._create, json.dumps(args, ensure_ascii=False), self._timeout)
        pid = page_id_from(out)
        if pid is None or pid == db.database_id or pid in db.data_source_ids:
            raise NotionWriteError(PERMANENT, "ページIDを取得できませんでした")
        return pid

    def append_summary(self, page_id, summary_text, at_ms):
        pid = ids.normalize(page_id)
        if pid is None:
            raise NotionWriteError(PERMANENT, "ページIDが正しくありません")
        if self._current is not None:
            recorded = self._page_db(pid)
            recorded = ids.normalize(recorded) if recorded else None
            cur = self._current()
            if recorded is not None and recorded != (ids.normalize(cur) if cur else None):
                raise self._db_changed()
        args = {"page_id": ids.dashed(pid), "command": "insert_content", "content": self._bullet(summary_text, at_ms),
                "position": {"type": "end"}, "allow_async": False}
        tool_call.call(self._policy, self._update, json.dumps(args, ensure_ascii=False), self._timeout)

    @staticmethod
    def _bullet(t, at_ms):
        lines = [x.strip() for x in notion_text.summary(t).split("\n") if x.strip()]
        head = "- " + _local(at_ms).strftime("%Y-%m-%d %H:%M")
        if not lines:
            return head
        return f"{head}  {lines[0]}" + "".join(f"\n  {x}" for x in lines[1:])

    def ensure_database_properties(self, database_id):
        db = self._info.get(database_id, force_refresh=True)
        if not db.data_source_ids:
            raise NotionWriteError(PERMANENT, "データソースを特定できません")
        missing = [(n, t) for n, t in REQUIRED if n not in db.properties]
        if not missing:
            return
        statements = "; ".join(f'ADD COLUMN "{n}" {t}' for n, t in missing)
        if not is_safe_statement(statements):
            raise NotionWriteError(PERMANENT, "内部エラー（列の追加）")
        args = {"data_source_id": ids.dashed(db.data_source_ids[0]), "statements": statements}
        tool_call.call(self._raw, self._ddl, json.dumps(args, ensure_ascii=False), self._timeout)
        self._info.get(database_id, force_refresh=True)
