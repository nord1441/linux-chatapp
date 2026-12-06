import io
import json
import os
import unittest
from contextlib import redirect_stderr
from datetime import timezone
from unittest import mock

from characterchat.mcp.tool_host import ToolResult
from characterchat.memory import ids
from characterchat.memory.backup import transcript as tr
from characterchat.memory.backup import writer as bw
from characterchat.memory.backup.writer import BackupError, McpBackupWriter, PERMANENT, TRANSIENT
from characterchat.memory.db_info import DatabaseInfo, NotionDatabaseInfoProvider
from characterchat.memory.access import FetchParentResolver

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "notion-backup")


def res(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


DB = "41f7c1f8f3548076828bcb80ba526920"
DS = "41f7c1f8-f354-8057-af6a-000b6d16f4b3"
PAGE = "41f7c1f8f354810d8531c98e09a3f160"
MEM_DB = "aaaaaaaaaaaa4aaa8aaa000000000001"
MEM_DS = "aaaaaaaa-aaaa-4aaa-8aaa-000000000002"
OTHER_DS = "0a1b2c3d-0000-4000-8000-00000000abcd"
SECRET = "secret_AbCdEf0123456789TOKEN"
AT = 1795223100000  # 2026-11-21T01:05:00Z

FULL_SCHEMA = f"""<data-source url="{{{{collection://{DS}}}}}">
<data-source-state>
{{"schema":{{"名前":{{"type":"title"}},"日時":{{"type":"date"}},"キャラ":{{"type":"rich_text"}},"LLM":{{"type":"rich_text"}},
 "セッションID":{{"type":"rich_text"}},"メッセージ数":{{"type":"number"}},"最終更新":{{"type":"date"}}}}}}
</data-source-state>
</data-source>"""
TITLE_ONLY = f"""<data-source url="{{{{collection://{DS}}}}}">
<data-source-state>
{{"schema":{{"名前":{{"type":"title"}}}}}}
</data-source-state>
</data-source>"""
MEM_DB_FETCH = f"""<database url="{{{{https://app.notion.com/p/{MEM_DB}}}}}">
<ancestor-path></ancestor-path>
<data-sources>
<data-source url="{{{{collection://{MEM_DS}}}}}">
</data-source>
</data-sources>
</database>"""
MEM_SCHEMA = FULL_SCHEMA.replace(DS, MEM_DS)


class FakeHub:
    def __init__(self):
        self.calls = []
        self.schema = FULL_SCHEMA
        self.parents = {PAGE: f"collection://{DS}"}
        self.override = None
        self.memory_down = False

    def call(self, name, args_json):
        args = json.loads(args_json)
        self.calls.append((name, args))
        bare = name.split("__", 1)[1]
        if self.override:
            r = self.override(bare, args)
            if r is not None:
                return r
        if bare == "notion-fetch":
            n = ids.normalize(args["id"])
            if n == DB:
                return ToolResult(res("fetch-database.json"), False)
            if n == MEM_DB:
                return ToolResult("MCPサーバーとの通信に失敗しました", True) if self.memory_down else ToolResult(MEM_DB_FETCH, False)
            if n == ids.normalize(MEM_DS):
                return ToolResult(MEM_SCHEMA, False)
            if n == ids.normalize(DS):
                return ToolResult(self.schema, False)
            if n in self.parents:
                return ToolResult(res("fetch-page-roundtrip.json").replace(f"collection://{DS}", self.parents[n]), False)
            return ToolResult("object_not_found", True)
        if bare == "notion-create-pages":
            self.parents[PAGE] = f"collection://{DS}"
            return ToolResult(res("create-page.json"), False)
        if bare == "notion-update-page":
            return ToolResult(res("update-page.json"), False)
        if bare == "notion-update-data-source":
            return ToolResult("{}", False)
        if bare == "notion-query-data-sources":
            if "start_cursor" in args["data"]:
                return ToolResult(res("query-view-last-page.json"), False)
            return ToolResult(res("query-view-page1.json"), False)
        return ToolResult("unexpected", True)

    def named(self, tool):
        return [a for n, a in self.calls if n == f"notion1__notion-{tool}"]


class Store:
    def load(self, _):
        return None

    def save(self, _):
        pass

    def clear(self):
        pass


class WriterCase(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.backup = DB
        self.memory = MEM_DB
        self._warm = None

    def writer(self, page_db=lambda _: None):
        info = NotionDatabaseInfoProvider(self.hub, "notion1", Store(), current_database_id=lambda: self.backup, quiet=True)
        mem = NotionDatabaseInfoProvider(self.hub, "notion1", Store(), current_database_id=lambda: self.memory, quiet=True)
        return McpBackupWriter(self.hub, "notion1", info, page_db, parent_resolver=FetchParentResolver(self.hub, "notion1__"),
                               memory_info_provider=mem, backup_database_id=lambda: self.backup,
                               memory_database_id=lambda: self.memory, tz=timezone.utc)

    def writes(self):
        return sum(len(self.hub.named(t)) for t in ("create-pages", "update-page", "update-data-source"))

    def expect(self, kind, fn):
        with self.assertRaises(BackupError) as cm:
            fn()
        self.assertEqual(kind, cm.exception.kind)
        return cm.exception


class Create(WriterCase):
    def test_sends_properties_and_header(self):
        header = tr.header("spike-0001")
        pid = self.writer().create_session_page(DB, "[spike] roundtrip", "テスト太郎", "fugu", 1795222800000, header)
        self.assertEqual(PAGE, pid)
        call = self.hub.named("create-pages")
        self.assertEqual(1, len(call))
        self.assertEqual({"type": "data_source_id", "data_source_id": DS}, call[0]["parent"])
        p = call[0]["pages"][0]
        self.assertEqual(header, p["content"])
        props = p["properties"]
        self.assertEqual("[spike] roundtrip", props["名前"])
        self.assertEqual("2026-11-21T01:00:00+00:00", props["date:日時:start"])
        self.assertEqual(1, props["date:日時:is_datetime"])
        self.assertEqual("テスト太郎", props["キャラ"])
        self.assertEqual("fugu", props["LLM"])
        self.assertEqual("spike-0001", props["セッションID"])
        self.assertEqual(0, props["メッセージ数"])
        self.assertIsInstance(props["メッセージ数"], int)
        self.assertEqual("2026-11-21T01:00:00+00:00", props["date:最終更新:start"])
        self.assertEqual(1, props["date:最終更新:is_datetime"])
        self.assertFalse(call[0]["allow_async"])

    def test_header_without_sync_id_is_refused(self):
        self.expect(PERMANENT, lambda: self.writer().create_session_page(DB, "t", "c", "l", AT, "not a header"))
        self.assertEqual(0, self.writes())

    def test_page_id_equal_to_database_is_refused(self):
        self.hub.override = lambda b, a: ToolResult(json.dumps({"pages": [{"id": DB}]}), False) if b == "notion-create-pages" else None
        self.expect(PERMANENT, lambda: self.writer().create_session_page(DB, "t", "c", "l", AT, tr.header("s")))


class Append(WriterCase):
    def test_insert_at_end_then_update_properties(self):
        self.writer().append_transcript(DB, PAGE, "```txt\n{}\n```", 7, AT)
        ups = self.hub.named("update-page")
        self.assertEqual(2, len(ups))
        ins, upd = ups
        self.assertEqual(ids.dashed(PAGE), ins["page_id"])
        self.assertEqual("insert_content", ins["command"])
        self.assertEqual("```txt\n{}\n```", ins["content"])
        self.assertEqual({"type": "end"}, ins["position"])
        self.assertEqual("update_properties", upd["command"])
        self.assertEqual(7, upd["properties"]["メッセージ数"])
        self.assertEqual("2026-11-21T01:05:00+00:00", upd["properties"]["date:最終更新:start"])
        self.assertEqual(1, upd["properties"]["date:最終更新:is_datetime"])

    def test_page_outside_backup_database_is_refused_without_writing(self):
        self.hub.parents[PAGE] = f"collection://{OTHER_DS}"
        self.expect(PERMANENT, lambda: self.writer().append_transcript(DB, PAGE, "x", 1, AT))
        self.expect(PERMANENT, lambda: self.writer().read_page(DB, PAGE))
        self.assertEqual(0, self.writes())

    def test_unknown_parent_fails_closed(self):
        del self.hub.parents[PAGE]
        self.expect(TRANSIENT, lambda: self.writer().append_transcript(DB, PAGE, "x", 1, AT))
        self.expect(TRANSIENT, lambda: self.writer().read_page(DB, PAGE))
        self.assertEqual(0, self.writes())

    def test_page_recorded_for_another_database_is_refused(self):
        self.expect(PERMANENT, lambda: self.writer(page_db=lambda _: MEM_DB).append_transcript(DB, PAGE, "x", 1, AT))
        self.assertEqual(0, self.writes())

    def test_bad_page_id(self):
        self.expect(PERMANENT, lambda: self.writer().append_transcript(DB, "nope", "x", 1, AT))


class Listing(WriterCase):
    def test_pages_and_cursor(self):
        w = self.writer()
        first = w.list_sessions(DB, None)
        self.assertEqual(2, len(first.items))
        self.assertEqual("s:mcp_non_archived_9da26d3e-a305-4e82-b644-9a37cb29db0b:41f7c1f8-f354-814a-8b06-dfed3742f278", first.next_cursor)
        a = first.items[0]
        self.assertEqual("41f7c1f8f3548100aa10c3413e1e81b1", a.page_id)
        self.assertEqual("spike-list-24", a.sync_id)
        self.assertEqual("[spike] list 24", a.title)
        self.assertEqual(24, a.message_count)
        self.assertEqual(0, a.updated_at_ms)
        q1 = self.hub.named("query-data-sources")[0]["data"]
        self.assertEqual("view", q1["mode"])
        self.assertEqual(f"https://app.notion.com/p/{DB}?v=41f7c1f8f3548021802c000c3f94d624", q1["view_url"])
        self.assertEqual(100, q1["page_size"])
        self.assertNotIn("start_cursor", q1)
        fetches = len([a for a in self.hub.named("fetch") if a["id"] == ids.dashed(DB)])
        last = w.list_sessions(DB, first.next_cursor)
        self.assertIsNone(last.next_cursor)
        self.assertEqual(["spike-0002", "spike-0001"], [i.sync_id for i in last.items])
        self.assertEqual(AT, last.items[1].updated_at_ms)
        self.assertEqual(1795222800000, last.items[1].started_at_ms)
        self.assertEqual("テスト太郎", last.items[1].character_name)
        self.assertEqual(first.next_cursor, self.hub.named("query-data-sources")[1]["data"]["start_cursor"])
        self.assertEqual(fetches, len([a for a in self.hub.named("fetch") if a["id"] == ids.dashed(DB)]))

    def test_view_taken_from_views_section_not_description(self):
        decoy = "0a1b2c3d-0000-4000-8000-00000000abcd"
        env = json.loads(res("fetch-database.json"))
        env["text"] = env["text"].replace(
            "The title of this Database is: android-chatapp履歴\n",
            f"The title of this Database is: x\nDescription: view://{decoy}\n<views>\n<view url=\"{{{{view://{decoy}}}}}\">\n</views>\n", 1)
        self.hub.override = lambda b, a: ToolResult(json.dumps(env), False) if b == "notion-fetch" and ids.normalize(a["id"]) == DB else None
        self.writer().list_sessions(DB, None)
        q = self.hub.named("query-data-sources")[0]["data"]
        self.assertTrue(q["view_url"].endswith("?v=41f7c1f8f3548021802c000c3f94d624"))

    def test_view_accepted_without_braces(self):
        # Notion's fetch now writes <view url="view://ID"> (no {{ }}); the old form keeps working (see the fixture)
        env = json.loads(res("fetch-database.json"))
        self.assertIn("{{view://41f7c1f8", env["text"])
        env["text"] = env["text"].replace("{{view://", "view://").replace('}}">', '">')
        self.hub.override = lambda b, a: ToolResult(json.dumps(env), False) if b == "notion-fetch" and ids.normalize(a["id"]) == DB else None
        self.writer().list_sessions(DB, None)
        q = self.hub.named("query-data-sources")[0]["data"]
        self.assertTrue(q["view_url"].endswith("?v=41f7c1f8f3548021802c000c3f94d624"))

    def test_title_from_real_title_column(self):
        self.hub.schema = FULL_SCHEMA.replace('"名前"', '"Name"')
        body = json.dumps({"results": [{"Name": "English \\[x\\]", "名前": "wrong", "セッションID": "s1",
                                         "url": f"https://app.notion.com/p/{PAGE}"}], "has_more": False})
        self.hub.override = lambda b, a: ToolResult(body, False) if b == "notion-query-data-sources" else None
        self.assertEqual("English [x]", self.writer().list_sessions(DB, None).items[0].title)

    def test_rows_without_session_id_skipped(self):
        body = json.dumps({"results": [{"名前": "x", "url": f"https://app.notion.com/p/{PAGE}"},
                                        {"セッションID": "", "url": f"https://app.notion.com/p/{PAGE}"}], "has_more": False})
        self.hub.override = lambda b, a: ToolResult(body, False) if b == "notion-query-data-sources" else None
        r = self.writer().list_sessions(DB, None)
        self.assertEqual([], r.items)
        self.assertIsNone(r.next_cursor)

    def test_unparseable_listing_is_permanent(self):
        self.hub.override = lambda b, a: ToolResult("not json", False) if b == "notion-query-data-sources" else None
        self.expect(PERMANENT, lambda: self.writer().list_sessions(DB, None))


class Read(WriterCase):
    def test_returns_content_verbatim(self):
        content = self.writer().read_page(DB, PAGE)
        self.assertTrue(content.startswith("初期本文 line1\n\nappend1 single line"), content[:80])
        self.assertTrue(content.endswith("tail line\n```"))
        self.assertNotIn("<content>", content)

    def test_codeblock_fixture_content_is_returned_exactly(self):
        env = json.loads(res("fetch-page-codeblock.json"))
        self.hub.override = lambda b, a: ToolResult(res("fetch-page-codeblock.json"), False) \
            if b == "notion-fetch" and ids.normalize(a["id"]) == ids.normalize(PAGE) else None
        content = self.writer().read_page(DB, PAGE)
        text = env["text"]
        self.assertEqual(text[text.index("<content>\n") + 10:text.rindex("\n</content>")], content)
        self.assertTrue(content.startswith("````txt\nline1 with ``` fence inside"))


class ReadDecode(WriterCase):
    def test_read_page_then_decode_returns_the_lines(self):
        lines = [tr.Line(0, "user", "こんにちは", None, 1000, None, ""),
                 tr.Line(1, "assistant", "long " + "x" * 4000 + " ``` fence", "joy", 2000, "fugu", None)]
        lines[1] = tr.Line(1, "assistant", lines[1].text, "joy", 2000, "fugu", tr.chain_hash(lines[0]))
        body = tr.header("sid-9") + "\n\n" + tr.encode(lines)
        # Notion hands back a fence with a language name; same envelope as fetch-page-codeblock.json
        env = json.loads(res("fetch-page-codeblock.json"))
        a, b = env["text"].index("<content>\n") + 10, env["text"].rindex("\n</content>")
        env["text"] = env["text"][:a] + body + env["text"][b:]
        self.hub.override = lambda bare, args: ToolResult(json.dumps(env), False) \
            if bare == "notion-fetch" and ids.normalize(args["id"]) == PAGE else None
        got = tr.decode(self.writer().read_page(DB, PAGE))
        self.assertIsInstance(got, tr.Ok)
        self.assertEqual("sid-9", got.sync_id)
        self.assertEqual(lines, got.lines)


class Ddl(WriterCase):
    def test_adds_all_missing_columns_with_constant_statement(self):
        self.hub.schema = TITLE_ONLY
        self.writer().ensure_database_properties(DB)
        (call,) = self.hub.named("update-data-source")
        self.assertEqual(f"collection://{DS}", call["data_source_id"])
        self.assertEqual('ADD COLUMN "日時" DATE; ADD COLUMN "キャラ" RICH_TEXT; ADD COLUMN "LLM" RICH_TEXT; '
                         'ADD COLUMN "セッションID" RICH_TEXT; ADD COLUMN "メッセージ数" NUMBER; ADD COLUMN "最終更新" DATE',
                         call["statements"])
        self.assertTrue(bw.is_safe_statement(call["statements"]))

    def test_only_missing_columns(self):
        self.hub.schema = FULL_SCHEMA.replace('"最終更新":{"type":"date"}', '"x":{"type":"date"}')
        self.writer().ensure_database_properties(DB)
        self.assertEqual('ADD COLUMN "最終更新" DATE', self.hub.named("update-data-source")[0]["statements"])

    def test_no_call_when_complete(self):
        self.writer().ensure_database_properties(DB)
        self.assertEqual([], self.hub.named("update-data-source"))

    def test_is_safe_statement(self):
        self.assertFalse(bw.is_safe_statement('ADD COLUMN "日時" DATE; DROP COLUMN "x"'))
        self.assertFalse(bw.is_safe_statement('ADD COLUMN "日時" NUMBER'))
        self.assertFalse(bw.is_safe_statement('ADD COLUMN "メッセージ数" DATE'))
        self.assertFalse(bw.is_safe_statement('ADD COLUMN "x" DATE'))
        self.assertFalse(bw.is_safe_statement('ADD COLUMN "日時" DATE; ADD COLUMN "日時" DATE\n'))
        self.assertTrue(bw.is_safe_statement('ADD COLUMN "日時" DATE; ADD COLUMN "メッセージ数" NUMBER'))
        self.assertTrue(McpBackupWriter.is_safe_statement('ADD COLUMN "LLM" RICH_TEXT'))


class Scope(WriterCase):
    def test_security_arguments_are_required(self):
        info = NotionDatabaseInfoProvider(self.hub, "notion1", Store())
        with self.assertRaises(TypeError):
            McpBackupWriter(self.hub, "notion1", info, lambda _: None)
        with self.assertRaises(TypeError):
            McpBackupWriter(self.hub, "notion1", info, lambda _: None, backup_database_id=lambda: DB)

    def test_memory_database_as_target_is_refused_even_if_current(self):
        self.backup = MEM_DB
        w = self.writer()
        self.expect(PERMANENT, lambda: w.create_session_page(MEM_DB, "t", "c", "l", AT, tr.header("s")))
        self.assertEqual(0, self.writes())

    def every_call(self, w, db):
        return [lambda: w.ensure_database_properties(db),
                lambda: w.create_session_page(db, "t", "c", "l", AT, tr.header("s")),
                lambda: w.append_transcript(db, PAGE, "x", 1, AT),
                lambda: w.list_sessions(db, None),
                lambda: w.read_page(db, PAGE)]

    def test_wrong_database_and_memory_database_refused(self):
        for fn in self.every_call(self.writer(), MEM_DB):
            self.expect(PERMANENT, fn)
        self.backup = MEM_DB
        for fn in self.every_call(self.writer(), MEM_DB):
            self.expect(PERMANENT, fn)
        self.backup = None
        self.expect(PERMANENT, lambda: self.writer().read_page(DB, PAGE))
        self.assertEqual([], self.hub.calls)

    def test_backup_id_that_is_a_memory_data_source_is_refused(self):
        self.backup = ids.normalize(MEM_DS)
        self.hub.override = lambda b, a: ToolResult(FULL_SCHEMA.replace(DS, MEM_DS), False) \
            if b == "notion-fetch" and ids.normalize(a["id"]) == ids.normalize(MEM_DS) else None
        self.hub.parents[PAGE] = f"collection://{MEM_DS}"
        for fn in self.every_call(self.writer(), self.backup):
            self.expect(PERMANENT, fn)
        self.assertEqual(0, self.writes())
        self.assertEqual([], self.hub.named("query-data-sources"))

    def test_memory_id_that_is_a_backup_data_source_is_refused(self):
        self.memory = ids.normalize(DS)
        for fn in self.every_call(self.writer(), DB):
            self.expect(PERMANENT, fn)
        self.assertEqual(0, self.writes())

    def test_any_data_source_as_backup_is_refused(self):
        self.backup = ids.normalize(OTHER_DS)
        self.hub.override = lambda b, a: ToolResult(FULL_SCHEMA.replace(DS, OTHER_DS), False) \
            if b == "notion-fetch" and ids.normalize(a["id"]) == ids.normalize(OTHER_DS) else None
        for fn in self.every_call(self.writer(), self.backup):
            self.expect(PERMANENT, fn)
        self.assertEqual(0, self.writes())

    def test_unreadable_memory_database_fails_closed(self):
        self.hub.memory_down = True
        for fn in self.every_call(self.writer(), DB):
            self.expect(TRANSIENT, fn)
        self.assertEqual(0, self.writes())
        self.hub.memory_down = False
        self.writer().create_session_page(DB, "t", "c", "l", AT, tr.header("s"))
        self.assertEqual(1, len(self.hub.named("create-pages")))

    def test_memory_configured_without_provider_fails_closed(self):
        info = NotionDatabaseInfoProvider(self.hub, "notion1", Store(), current_database_id=lambda: self.backup, quiet=True)
        w = McpBackupWriter(self.hub, "notion1", info, lambda _: None, backup_database_id=lambda: DB,
                            memory_database_id=lambda: MEM_DB, memory_info_provider=None)
        self.expect(TRANSIENT, lambda: w.list_sessions(DB, None))

    def test_without_memory_database_it_is_never_fetched(self):
        self.memory = None
        self.writer().create_session_page(DB, "t", "c", "l", AT, tr.header("s"))
        self.assertEqual([], [a for a in self.hub.named("fetch") if ids.normalize(a["id"]) == MEM_DB])

    def test_shares_ids(self):
        a = DatabaseInfo(DB, (ids.normalize(DS),), "t", {})
        self.assertTrue(bw.shares_ids(a, DatabaseInfo(MEM_DB, (ids.normalize(DS),), "t", {})))
        self.assertTrue(bw.shares_ids(a, DatabaseInfo(ids.normalize(DS), (), "t", {})))
        self.assertTrue(McpBackupWriter.shares_ids(DatabaseInfo(DB, (), "t", {}), DatabaseInfo(MEM_DB, (DB,), "t", {})))
        self.assertFalse(bw.shares_ids(a, DatabaseInfo(MEM_DB, (ids.normalize(MEM_DS),), "t", {})))


class Allowlist(WriterCase):
    def test_only_allowlisted_tools(self):
        self.hub.schema = TITLE_ONLY
        self.writer().ensure_database_properties(DB)
        self.hub.schema = FULL_SCHEMA
        w = self.writer()
        w.create_session_page(DB, "t", "c", "l", AT, tr.header("s"))
        w.append_transcript(DB, PAGE, "x", 1, AT)
        w.list_sessions(DB, None)
        w.read_page(DB, PAGE)
        allowed = {f"notion1__notion-{t}" for t in ("create-pages", "update-page", "fetch", "query-data-sources", "update-data-source")}
        used = {n for n, _ in self.hub.calls}
        self.assertTrue(used <= allowed, used)
        self.assertIn("notion1__notion-query-data-sources", used)


class Secrets(WriterCase):
    def test_notion_error_text_not_logged_or_in_message(self):
        self.hub.override = lambda b, a: ToolResult(f"validation_error {SECRET}", True) if b == "notion-update-page" else None
        err = io.StringIO()
        with redirect_stderr(err):
            e = self.expect(PERMANENT, lambda: self.writer().append_transcript(DB, PAGE, "x", 1, AT))
        self.assertNotIn(SECRET, str(e))
        self.assertNotIn(SECRET, repr(e))
        self.assertNotIn(SECRET, err.getvalue())

    def test_transient_error_and_create_error(self):
        self.hub.override = lambda b, a: ToolResult(f"boom {SECRET}", True) if b == "notion-create-pages" else None
        err = io.StringIO()
        with redirect_stderr(err):
            e = self.expect(TRANSIENT, lambda: self.writer().create_session_page(DB, "t", "c", "l", AT, tr.header("s")))
        self.assertNotIn(SECRET, str(e) + err.getvalue())

    def test_schema_error_text_not_in_message(self):
        self.hub.override = lambda b, a: ToolResult(f"validation {SECRET}", True) if b == "notion-fetch" and ids.normalize(a["id"]) == DB else None
        err = io.StringIO()
        with redirect_stderr(err):
            e = self.expect(PERMANENT, lambda: self.writer().list_sessions(DB, None))
        self.assertNotIn(SECRET, str(e))
        self.assertNotIn(SECRET, err.getvalue())

    def test_memory_schema_error_text_not_logged(self):
        self.hub.override = lambda b, a: ToolResult(f"boom {SECRET}", True) if b == "notion-fetch" and ids.normalize(a["id"]) == MEM_DB else None
        err = io.StringIO()
        with redirect_stderr(err):
            self.expect(TRANSIENT, lambda: self.writer().list_sessions(DB, None))
        self.assertNotIn(SECRET, err.getvalue())

    def test_provider_logs_unless_quiet(self):
        self.hub.override = lambda b, a: ToolResult(f"validation {SECRET}", True) if b == "notion-fetch" else None
        for quiet, logged in ((False, True), (True, False)):
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(Exception):
                    NotionDatabaseInfoProvider(self.hub, "notion1", Store(), quiet=quiet).get(DB)
            self.assertEqual(logged, SECRET in err.getvalue())




class SharesDataWithMemoryTest(unittest.TestCase):
    def _writer(self, info, memory_info, memory_id="a" * 32):
        from characterchat.memory.backup.writer import McpBackupWriter
        return McpBackupWriter(None, "n", info, backup_database_id=lambda: None, memory_database_id=lambda: memory_id,
                               memory_info_provider=memory_info)

    class Info:
        def __init__(self, db, sources=(), fail=None):
            self.db, self.sources, self.fail = db, sources, fail

        def get(self, _id, **kw):
            from types import SimpleNamespace
            from characterchat.memory.tool_call import TRANSIENT, NotionWriteError
            if self.fail:
                raise NotionWriteError(TRANSIENT, "x")
            return SimpleNamespace(database_id=self.db, data_source_ids=list(self.sources), properties={})

        def cached(self, _id):
            return None

    def test_shared_source_is_detected_without_a_configured_backup_id(self):
        w = self._writer(self.Info("b" * 32, ["c" * 32]), self.Info("a" * 32, ["c" * 32]))
        self.assertTrue(w.shares_data_with_memory("b" * 32))

    def test_distinct_and_equal_and_failing(self):
        w = self._writer(self.Info("b" * 32, ["d" * 32]), self.Info("a" * 32, ["c" * 32]))
        self.assertFalse(w.shares_data_with_memory("b" * 32))
        self.assertTrue(w.shares_data_with_memory("a" * 32))
        bad = self._writer(self.Info("b" * 32, fail=True), self.Info("a" * 32))
        with self.assertRaises(Exception):
            bad.shares_data_with_memory("b" * 32)
        bad_mem = self._writer(self.Info("b" * 32), self.Info("a" * 32, fail=True))
        with self.assertRaises(Exception):
            bad_mem.shares_data_with_memory("b" * 32)

    def test_no_memory_database(self):
        w = self._writer(self.Info("b" * 32), None, memory_id=None)
        self.assertFalse(w.shares_data_with_memory("b" * 32))


class SharesDataWithDatabaseTest(SharesDataWithMemoryTest):
    def _w(self, infos):
        from characterchat.memory.backup.writer import McpBackupWriter

        class Provider:
            def get(self, db, **kw):
                return infos[db].get(db)

        return McpBackupWriter(None, "n", Provider(), backup_database_id=lambda: None, memory_database_id=lambda: None,
                               memory_info_provider=None)

    def test_overlap_by_data_source_by_id_and_distinct(self):
        b, m = "b" * 32, "a" * 32
        w = self._w({m: self.Info(m, ["c" * 32]), b: self.Info(b, ["c" * 32])})
        self.assertTrue(w.shares_data_with_database(m, b))
        self.assertTrue(w.shares_data_with_database(b, m))  # both directions
        self.assertTrue(w.shares_data_with_database(b.upper(), b))
        w = self._w({m: self.Info(m, ["d" * 32]), b: self.Info(b, ["c" * 32])})
        self.assertFalse(w.shares_data_with_database(m, b))
        # the candidate is the backup's data source id itself
        ds = "c" * 32
        w = self._w({ds: self.Info(ds, [ds]), b: self.Info(b, [ds])})
        self.assertTrue(w.shares_data_with_database(ds, b))

    def test_unreadable_either_side_raises(self):
        b, m = "b" * 32, "a" * 32
        for infos in ({m: self.Info(m, fail=True), b: self.Info(b)}, {m: self.Info(m), b: self.Info(b, fail=True)}):
            with self.assertRaises(Exception):
                self._w(infos).shares_data_with_database(m, b)


if __name__ == "__main__":
    unittest.main()
