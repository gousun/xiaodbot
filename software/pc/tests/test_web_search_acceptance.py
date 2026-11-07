"""Program-level privacy and routing acceptance checks for public search."""

import json
import unittest

from web_search import (
    SEARCH_URL,
    search_deepseek,
    should_block_offline_volatile,
    should_route_to_search_reply,
    web_search_enabled,
)
from local_context import local_time_query_kind


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return self.body[:limit]


class FakeOpener:
    def __init__(self):
        self.calls = []

    def __call__(self, request, timeout):
        self.calls.append((request, timeout))
        return FakeResponse(json.dumps({"results": []}).encode("utf-8"))


def official_config(api_key="sk-test-key-12345678"):
    return {
        "llm": {
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": api_key,
            "model": "deepseek-chat",
        }
    }


class WebSearchAcceptanceTests(unittest.TestCase):
    def test_default_and_explicitly_disabled_search_never_route(self):
        self.assertFalse(web_search_enabled({}))
        self.assertFalse(web_search_enabled({"web_search": {}}))
        self.assertFalse(should_route_to_search_reply(
            "今天嘉兴天气怎么样", enabled=web_search_enabled({})
        ))
        self.assertFalse(should_route_to_search_reply("今天嘉兴天气怎么样", enabled=False))

    def test_explicit_no_web_request_is_never_routed(self):
        self.assertFalse(should_route_to_search_reply("不要联网查今天股价", enabled=True))

    def test_fresh_public_topics_route_without_question_mark(self):
        topics = (
            "今天嘉兴天气",
            "现任美国总统",
            "特斯拉价格",
            "美元人民币汇率",
        )
        for text in topics:
            with self.subTest(text=text):
                self.assertTrue(should_route_to_search_reply(text, enabled=True))

    def test_local_time_and_place_are_excluded_but_mixed_weather_is_allowed(self):
        local_only = ("现在几点", "现在几点了？", "现在是什么时间", "几点钟了",
                      "今天星期几", "我现在在哪里", "本地时间")
        for text in local_only:
            with self.subTest(text=text):
                self.assertFalse(should_route_to_search_reply(text, enabled=True))
                self.assertFalse(should_block_offline_volatile(text, enabled=False))
        self.assertTrue(should_route_to_search_reply(
            "现在几点，今天嘉兴天气怎么样", enabled=True
        ))

    def test_other_time_intents_are_not_misclassified_as_local_clock(self):
        excluded_from_local_clock = (
            "我昨晚几点睡觉", "明天几点吃饭", "时间是什么",
            "把现在几点了翻译成英语", "伦敦现在几点",
        )
        for text in excluded_from_local_clock:
            with self.subTest(text=text):
                self.assertIsNone(local_time_query_kind(text))
        self.assertFalse(should_block_offline_volatile("把现在几点了翻译成英语", enabled=False))
        self.assertTrue(should_block_offline_volatile("伦敦现在几点", enabled=False))

    def test_private_creative_and_action_requests_do_not_mix_into_search(self):
        excluded = (
            "记住今天的新闻标题",
            "把今天的天气翻译成英文",
            "唱首关于今天股价的歌",
            "挥手并搜索今天新闻",
            "我想查今天新闻，并记住我的住址",
            "我最爱吃什么",
            "我爸爸叫什么",
            "张三喜欢什么",
            "我们上次聊什么",
            "你还记得李叔家在哪吗",
            "我小时候怕什么",
        )
        for text in excluded:
            with self.subTest(text=text):
                self.assertFalse(should_route_to_search_reply(text, enabled=True))
        self.assertTrue(should_route_to_search_reply("我想查今天新闻", enabled=True))

    def test_sensitive_markers_are_blocked_before_fake_transport(self):
        cases = (
            "查一下 sk-abcdefgh12345678",
            "查询 Bearer topsecretvalue",
            "查询 access_token=abc123",
        )
        config = official_config()
        for query in cases:
            with self.subTest(query=query):
                opener = FakeOpener()
                result = search_deepseek(query, config=config, opener=opener)
                self.assertEqual(result["error"], "sensitive_query_blocked")
                self.assertEqual(opener.calls, [])

    def test_literal_local_config_key_is_never_sent_as_query(self):
        # This key is intentionally opaque: privacy protection must not depend
        # on recognizable prefixes such as ``sk-`` or words such as ``token``.
        local_key = "q7m4p9x2v6n8c3k5"
        opener = FakeOpener()
        result = search_deepseek(
            "查一下 q7m4p9x2v6n8c3k5", config=official_config(local_key), opener=opener
        )
        self.assertFalse(opener.calls, "the literal configured API key reached the transport")
        self.assertEqual(result["error"], "sensitive_query_blocked")

    def test_forged_provider_host_never_sends_its_key_to_official_endpoint(self):
        config = official_config("other-provider-key-999999")
        config["llm"]["provider"] = "other-provider"
        config["llm"]["base_url"] = "https://api.deepseek.com.attacker.example/v1"
        opener = FakeOpener()
        result = search_deepseek("今天的公开新闻", config=config, opener=opener)
        self.assertFalse(opener.calls)
        self.assertEqual(result["error"], "deepseek_search_unavailable")
        self.assertEqual(SEARCH_URL, "https://api.deepseek.com/v1/tools/search")

    def test_official_endpoint_is_fixed_for_accepted_provider(self):
        opener = FakeOpener()
        search_deepseek("今天的公开新闻", config=official_config(), opener=opener)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(opener.calls[0][0].full_url, SEARCH_URL)


if __name__ == "__main__":
    unittest.main()
