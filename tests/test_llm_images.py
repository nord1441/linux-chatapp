import unittest

from characterchat.data.secrets import MemorySecretStore
from characterchat.llm.anthropic import AnthropicClient
from characterchat.llm.gemini import GeminiClient
from characterchat.llm.openai_compat import OpenAiCompatClient
from characterchat.llm.registry import PROVIDERS, ProviderRegistry, secret_key
from characterchat.llm.types import Capabilities, LlmImage, LlmRequest, User

IMG = LlmImage("image/jpeg", "QUJD")


def req(text, images=()):
    return LlmRequest("m", "sys", (User(text, tuple(images)),))


class ImageSerializationTest(unittest.TestCase):
    def test_anthropic_image_then_text(self):
        body = AnthropicClient("k")._body(req("見て", [IMG]))
        self.assertEqual(body["messages"], [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}},
            {"type": "text", "text": "見て"}]}])

    def test_anthropic_image_only_omits_text_block(self):
        body = AnthropicClient("k")._body(req("", [IMG]))
        self.assertEqual([b["type"] for b in body["messages"][0]["content"]], ["image"])

    def test_gemini_inline_data_then_text(self):
        body = GeminiClient("k")._body(req("見て", [IMG]))
        self.assertEqual(body["contents"], [{"role": "user", "parts": [
            {"inline_data": {"mime_type": "image/jpeg", "data": "QUJD"}}, {"text": "見て"}]}])

    def test_gemini_image_only(self):
        body = GeminiClient("k")._body(req("", [IMG]))
        self.assertEqual(body["contents"][0]["parts"], [{"inline_data": {"mime_type": "image/jpeg", "data": "QUJD"}}])

    def test_openai_content_array_with_image(self):
        c = OpenAiCompatClient("https://x", "k", Capabilities(True, True, True))
        msg = c._body(req("見て", [IMG]))["messages"][1]
        self.assertEqual(msg, {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}, {"type": "text", "text": "見て"}]})

    def test_openai_text_only_stays_string(self):
        c = OpenAiCompatClient("https://x", "k", Capabilities(True, True, True))
        self.assertEqual(c._body(req("やあ"))["messages"][1], {"role": "user", "content": "やあ"})

    def test_real_clients_declare_images(self):
        secrets = MemorySecretStore()
        for p in PROVIDERS:
            secrets.put_durable(secret_key(p), "dummy-key")
        reg = ProviderRegistry(secrets)
        for p in PROVIDERS:
            self.assertTrue(reg.client(p).capabilities.images, p)

    def test_fastmetal_uses_its_own_base_url_and_key(self):
        from characterchat.llm.registry import FASTMETAL_CAPABILITIES, provider_label
        secrets = MemorySecretStore()
        self.assertIsNone(ProviderRegistry(secrets).client("FASTMETAL"))
        secrets.put_durable(secret_key("FASTMETAL"), "fm-key")
        c = ProviderRegistry(secrets).client("FASTMETAL")
        self.assertEqual(c.base, "https://api.fastmetal.ai")
        self.assertEqual(c.capabilities, FASTMETAL_CAPABILITIES)
        self.assertEqual(provider_label("FASTMETAL"), "FastMetal")


if __name__ == "__main__":
    unittest.main()
