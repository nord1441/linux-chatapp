import json
import tempfile
import unittest

from characterchat.avatar import emotion as emo
from characterchat.avatar.suggester import suggest
from characterchat.character import Character
from characterchat.chat.attachments import AttachmentFiles
from characterchat.chat.emotion_tag_stream import EmotionTagStream
from characterchat.chat.engine import ChatEngine, FALLBACK_REPLY, MAX_TOOL_ROUNDS
from characterchat.data.db import Database, PendingOpDao
from characterchat.chat.repository import ChatRepository
from characterchat.llm.gemini import sanitize_schema
from characterchat.llm.registry import validate_key
from characterchat.llm.types import Capabilities, Done, TextDelta, ToolCall, ToolDef
from characterchat.mcp.servers import is_allowed_url, origin_of, slug
from characterchat.mcp.tool_host import ToolHost, ToolResult, UNVERIFIED
from characterchat.memory import ids, markup, parsers, text as notion_text
from characterchat.memory.policy_host import PolicyToolHost
from characterchat.memory.recorder import DONE, MemoryRecorder
from characterchat.memory.routing import NotionRoutedToolHost, is_notion_like, is_notion_mcp_url
from characterchat.container import AppContainer
from characterchat.data.secrets import MemorySecretStore
from characterchat.memory.scope_policy import NotionScopePolicy, PAGE_UNAVAILABLE

DB = "0123456789abcdef0123456789abcdef"
DS = "fedcba9876543210fedcba9876543210"
PAGE = "11111111222233334444555555555555"


class TagStreamTest(unittest.TestCase):
    def test_tag_split_across_chunks(self):
        s = EmotionTagStream()
        self.assertEqual(s.push("  [emo"), ("", None))
        self.assertEqual(s.push("tion:JOY]こんに"), ("こんに", "joy"))
        self.assertEqual(s.push("ちは"), ("ちは", None))

    def test_no_tag(self):
        s = EmotionTagStream()
        self.assertEqual(s.push("hello"), ("hello", "neutral"))

    def test_unknown_tag_is_neutral(self):
        s = EmotionTagStream()
        self.assertEqual(s.push("[emotion:xyz]hi"), ("hi", "neutral"))

    def test_finish_releases_partial(self):
        s = EmotionTagStream()
        s.push("[emo")
        self.assertEqual(s.finish(), ("[emo", "neutral"))


class FakeLlm:
    capabilities = Capabilities(True, True)

    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.requests = []

    def stream(self, req, cancel=None):
        self.requests.append(req)
        return iter(self.rounds.pop(0) if self.rounds else [Done()])


class FakeTools(ToolHost):
    def __init__(self):
        self.calls = []

    def list_tools(self):
        return [ToolDef("s__t", "d", '{"type":"object"}')]

    def call(self, name, args):
        self.calls.append((name, args))
        return ToolResult("result", False)


CHAR = Character(1, "ミク", persona="元気")


class EngineTest(unittest.TestCase):
    def test_text_and_emotion(self):
        llm = FakeLlm([[TextDelta("[emotion:joy]やあ"), TextDelta("！"), Done()]])
        ev = list(ChatEngine(lambda: llm, FakeTools()).send(CHAR, [], "hi", "m"))
        self.assertEqual(ev[0], ("emotion", "joy"))
        self.assertEqual(ev[-1], ("complete", "やあ！", "joy"))

    def test_the_current_date_travels_with_the_last_user_message_not_the_system_prompt(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        llm = FakeLlm([[TextDelta("[emotion:joy]やあ"), Done()]])
        fixed = datetime(2026, 11, 14, 14, 5, tzinfo=ZoneInfo("Asia/Tokyo"))  # a Saturday
        list(ChatEngine(lambda: llm, FakeTools(), now=lambda: fixed).send(CHAR, [], "hi", "m"))
        req = llm.requests[0]
        self.assertNotIn("2026年11月14日", req.system)
        self.assertIn("推測しない", req.system)
        last = req.messages[-1].text
        self.assertTrue(last.startswith("[現在の日時: ") and last.endswith("]\nhi"), last)
        for want in ("2026年11月14日", "土曜日", "14時05分", "Asia/Tokyo", "UTC+09:00", "2026-11-14T14:05+09:00"):
            self.assertIn(want, last)

    def test_the_system_prompt_stays_identical_across_turns_so_it_can_be_cached(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        llm = FakeLlm([[TextDelta("[emotion:joy]a"), Done()], [TextDelta("[emotion:joy]b"), Done()]])
        t = [datetime(2026, 11, 14, 23, 59, tzinfo=ZoneInfo("Asia/Tokyo"))]
        eng = ChatEngine(lambda: llm, FakeTools(), now=lambda: t[0])
        list(eng.send(CHAR, [], "x", "m"))
        t[0] += timedelta(minutes=2)
        list(eng.send(CHAR, [], "y", "m"))
        self.assertEqual(llm.requests[0].system, llm.requests[1].system)
        self.assertIn("14日", llm.requests[0].messages[-1].text)
        self.assertIn("15日", llm.requests[1].messages[-1].text)

    def test_notion_search_date_instruction_only_with_notion(self):
        from characterchat.chat import prompt
        with_notion = prompt.system(CHAR, DB, True)
        self.assertIn("YYYY-MM-DD", with_notion)
        self.assertNotIn("日付プロパティ", with_notion)
        self.assertNotIn("YYYY-MM-DD", prompt.system(CHAR, None, True))

    def test_tool_round(self):
        tools = FakeTools()
        llm = FakeLlm([[ToolCall("c1", "s__t", "{}"), Done()], [TextDelta("[emotion:sad]答え"), Done()]])
        ev = list(ChatEngine(lambda: llm, tools).send(CHAR, [], "q", "m"))
        self.assertIn(("tool_running", "s__t"), ev)
        self.assertEqual(ev[-1], ("complete", "答え", "sad"))
        self.assertEqual(tools.calls, [("s__t", "{}")])

    def test_cap_gives_fallback(self):
        rounds = [[ToolCall("c", "s__t", "{}"), Done()] for _ in range(MAX_TOOL_ROUNDS + 1)]
        ev = list(ChatEngine(lambda: FakeLlm(rounds), FakeTools()).send(CHAR, [], "q", "m"))
        self.assertEqual(ev[-1], ("complete", FALLBACK_REPLY, "troubled"))

    def test_no_key_fails(self):
        ev = list(ChatEngine(lambda: None, FakeTools()).send(CHAR, [], "q", "m"))
        self.assertEqual(ev[-1][0], "failed")


class NotionRoutedToolHostTest(unittest.TestCase):
    class Host(ToolHost):
        def __init__(self, *names):
            self.names, self.calls = names, []

        def list_tools(self):
            return [ToolDef(n, "長い説明" * 500, '{"type":"object"}') for n in self.names]

        def call(self, name, args):
            self.calls.append(name)
            return ToolResult("ok", False)

    def setUp(self):
        self.notion = self.Host(*(f"n__notion-{x}" for x in ("search", "fetch", "create-pages", "update-page")))
        self.others = self.Host("o__echo")
        self.host = NotionRoutedToolHost("n", self.notion, self.others)

    def test_the_chat_is_offered_only_search_and_fetch_with_short_definitions(self):
        tools = self.host.list_tools()
        self.assertEqual([t.name for t in tools], ["n__notion-search", "n__notion-fetch", "o__echo"])
        for t, required in zip(tools, (["query"], ["id"])):
            self.assertLess(len(t.description) + len(t.input_schema_json), 500)
            self.assertEqual(json.loads(t.input_schema_json)["required"], required)
        self.assertEqual(tools[-1], self.others.list_tools()[0])

    def test_a_tool_the_server_does_not_list_is_not_invented(self):
        host = NotionRoutedToolHost("n", self.Host("n__notion-search"), self.others)
        self.assertEqual([t.name for t in host.list_tools()], ["n__notion-search", "o__echo"])

    def test_the_chat_cannot_write_to_notion(self):
        for name in ("n__notion-create-pages", "n__notion-update-page", "N__notion-update-page"):
            self.assertTrue(self.host.call(name, "{}").is_error, name)
        self.assertEqual(self.notion.calls, [])
        self.host.call("n__notion-search", "{}")
        self.assertEqual(self.notion.calls, ["n__notion-search"])


class ModelListTest(unittest.TestCase):
    def test_model_list_is_sorted_alphabetically_ignoring_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = AppContainer(MemorySecretStore(), data_root=tmp, in_memory=True)

            class Client:
                def list_models_or_throw(self):
                    return ["openai/gpt-b", "Qwen/q1", "google/gemma", "openai/GPT-a", "Qwen/q1"]

            c.registry.client = lambda p: Client()
            self.assertEqual(c.llm_settings.fetch_models("FASTMETAL"),
                             ("ok", ["google/gemma", "openai/GPT-a", "openai/gpt-b", "Qwen/q1"]))


class IdsTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(ids.normalize(ids.dashed(DB)), DB)
        self.assertEqual(ids.normalize("collection://" + ids.dashed(DB)), DB)
        self.assertEqual(ids.normalize(f"https://www.notion.so/ws/Title-{DB}?v=1"), DB)
        self.assertIsNone(ids.normalize(f"https://evil.com/{DB}"))
        self.assertIsNone(ids.normalize(f"https://notion.so/../{DB}"))


class PolicyTest(unittest.TestCase):
    def policy(self, parent=None):
        return NotionScopePolicy(DB, lambda p: parent, lambda: {DS})

    def test_search_is_scoped(self):
        v = self.policy().audit("notion-search", json.dumps({"query": "x", "data_source_url": "collection://other"}))
        self.assertEqual(v[0], "allow")
        self.assertEqual(json.loads(v[1])["data_source_url"], "collection://" + ids.dashed(DS))

    def test_fetch_outside_denied(self):
        v = self.policy(parent="99999999999999999999999999999999").audit("notion-fetch", json.dumps({"id": PAGE}))
        self.assertEqual(v[:2], ("deny", PAGE_UNAVAILABLE))

    def test_fetch_unresolvable_unverified(self):
        v = self.policy(parent=None).audit("notion-fetch", json.dumps({"id": PAGE}))
        self.assertEqual(v[2], UNVERIFIED)

    def test_update_inside_allowed_and_move_denied(self):
        p = self.policy(parent=DS)
        ok = p.audit("notion-update-page", json.dumps({"page_id": PAGE, "command": "insert_content", "content": "- hi"}))
        self.assertEqual(ok[0], "allow")
        bad = p.audit("notion-update-page", json.dumps({"page_id": PAGE, "command": "update_properties", "properties": {"parent": DB}}))
        self.assertEqual(bad[0], "deny")

    def test_create_parent(self):
        p = self.policy()
        self.assertEqual(p.audit("notion-create-pages", json.dumps({"pages": [{}], "parent": {"data_source_id": ids.dashed(DS)}}))[0], "allow")
        self.assertEqual(p.audit("notion-create-pages", json.dumps({"pages": [{}], "parent": {"page_id": PAGE}}))[0], "deny")

    def test_unexposed(self):
        self.assertEqual(self.policy().audit("notion-move-pages", "{}")[0], "deny")

    def test_markup(self):
        self.assertIsNotNone(markup.violation("![x](https://e.com/a.png)"))
        self.assertIsNotNone(markup.violation('<embed src="x">'))
        self.assertIsNone(markup.violation("ふつうの<br>文章"))

    def test_policy_host_filters(self):
        class Inner(ToolHost):
            def list_tools(self):
                return [ToolDef("n__notion-search", "", "{}"), ToolDef("n__notion-move-pages", "", "{}"), ToolDef("x__y", "", "{}")]

            def call(self, name, a):
                return ToolResult("ok", False)

        h = PolicyToolHost(Inner(), self.policy(), "n")
        self.assertEqual([t.name for t in h.list_tools()], ["n__notion-search", "x__y"])
        self.assertTrue(h.call("n__notion-move-pages", "{}").is_error)


class TextTest(unittest.TestCase):
    def test_neutralizes(self):
        t = notion_text.title("見て https://notion.so/x <b> " + DB)
        self.assertNotIn("://", t)
        self.assertNotIn("<", t)
        self.assertIsNone(ids.HEX32.search(t))
        self.assertIsNone(markup.violation(t))

    def test_plain_japanese_unchanged(self):
        self.assertEqual(notion_text.title("今日は晴れ！"), "今日は晴れ！")


class ParserTest(unittest.TestCase):
    def test_parent(self):
        out = f'<page url="x"><ancestor-path><parent-data-source url="collection://{ids.dashed(DS)}"/></ancestor-path><properties>'
        self.assertEqual(parsers.direct_parent_id(out), DS)

    def test_schema_sqlite(self):
        out = '<sqlite-table>CREATE TABLE "x" (\n"名前" TEXT, -- title\n"日時" TEXT, -- date\n"担当" TEXT -- people\n)</sqlite-table>'
        title, props = parsers.schema(out)
        self.assertEqual(title, "名前")
        self.assertEqual(props["担当"], parsers.PEOPLE)

    def test_data_sources(self):
        out = f'<database><data-source url="{{{{collection://{ids.dashed(DS)}}}}}"/></database>'
        self.assertEqual(parsers.data_source_ids(out), [DS])


class UrlTest(unittest.TestCase):
    def test_urls(self):
        self.assertTrue(is_notion_mcp_url("https://mcp.notion.com/mcp"))
        self.assertFalse(is_notion_mcp_url("https://mcp.notion.com.evil.com/mcp"))
        self.assertTrue(is_notion_like("https://notion.evil.com"))
        self.assertTrue(is_allowed_url("https://example.com/mcp"))
        self.assertFalse(is_allowed_url("https://u@example.com/mcp"))
        self.assertFalse(is_allowed_url("http://example.com/mcp"))
        self.assertEqual(origin_of("https://Example.com/x"), "https://example.com:443")
        self.assertEqual(slug("Ｍｙ サーバー", ["my"]), "my-2")
        self.assertEqual(slug("123", []), "s-123")

    def test_key(self):
        self.assertEqual(validate_key("  abc "), ("abc", None))
        self.assertEqual(validate_key("a b")[1], "ILLEGAL_CHARACTER")


class GeminiSchemaTest(unittest.TestCase):
    def test_sanitize(self):
        s = sanitize_schema({"type": "object", "$schema": "x", "properties": {"a": {"type": ["string", "null"]},
                             "b": {"anyOf": [{"type": "integer", "enum": [1, 2]}, {"type": "null"}]}}, "required": ["a", "zz"]})
        self.assertEqual(s["properties"]["a"], {"type": "string", "nullable": True})
        self.assertEqual(s["properties"]["b"]["type"], "string")
        self.assertEqual(s["required"], ["a"])
        self.assertNotIn("$schema", s)


class RecorderTest(unittest.TestCase):
    def test_create_then_append_in_order(self):
        db = Database()
        chats = ChatRepository(db, AttachmentFiles(tempfile.mkdtemp()))
        pending = PendingOpDao(db)
        s = chats.start_session(1, 1000)
        calls = []

        class W:
            def create_session_page(self, *a):
                calls.append("create")
                return PAGE

            def append_summary(self, page, text, at):
                calls.append(("append", page, text))

        class S:
            def summarize(self, u, a, t):
                return ("タイトル", "要約")

        class Sch:
            def schedule(self):
                pass

        r = MemoryRecorder(W(), S(), chats, pending, lambda: DB, Sch())
        r.on_turn_complete(s, "ミク", "OPENAI:x", "u", "a", 2000)
        r.on_turn_complete(s, "ミク", "OPENAI:x", "u2", "a2", 3000)
        self.assertEqual(calls[0], "create")
        self.assertEqual(calls[1], ("append", PAGE, "要約"))
        self.assertEqual(len(calls), 3)
        self.assertEqual(chats.get(s.id).notion_page_id, PAGE)
        self.assertEqual(r.flush(), DONE)


class MiscTest(unittest.TestCase):
    def test_suggest(self):
        out = suggest(["笑い", "まばたき", "怒り", "あ"])
        self.assertEqual(out["joy"][0].name, "笑い")
        self.assertNotIn("neutral", out)

    def test_emotion_map_roundtrip(self):
        m = {"joy": emo.EmotionAction((emo.MorphSpec("笑い", 0.8),), "/x.vmd")}
        self.assertEqual(emo.decode_map(emo.encode_map(m)), m)


if __name__ == "__main__":
    unittest.main()
