import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import local_context
from local_context import RuntimeContextProvider, get_local_context


class LocalContextTests(unittest.TestCase):
    def test_local_clock_query_classifier_is_exact_and_bounded(self):
        for text, kind in (
            ("现在几点了？", "time"), ("几点钟了", "time"),
            ("现在几点钟了", "time"), ("现在的时间", "time"),
            ("今天日期", "date"), ("今天几月几日", "date"),
            ("现在日期", "date"), ("今天周几", "weekday"),
        ):
            with self.subTest(text=text):
                self.assertEqual(local_context.local_time_query_kind(text), kind)
        for text in (
            "我昨晚几点睡觉", "明天几点吃饭", "时间是什么",
            "把现在几点了翻译成英语", "伦敦现在几点",
        ):
            with self.subTest(text=text):
                self.assertIsNone(local_context.local_time_query_kind(text))

    def test_local_clock_answer_only_speaks_requested_field(self):
        snapshot = {"year": 2026, "month": 10, "day": 21, "weekday": 3,
                    "hour": 11, "minute": 50, "second": 57, "timezone": "UTC+0800"}
        self.assertEqual(local_context.format_local_time_answer(snapshot, "time"), "现在是11点50分。")
        self.assertEqual(local_context.format_local_time_answer(snapshot, "date"), "今天是2026年10月21日。")
        self.assertEqual(local_context.format_local_time_answer(snapshot, "weekday"), "今天是星期三。")

    def test_clock_is_refreshed_for_each_snapshot(self):
        moments = [
            datetime(2026, 10, 20, 9, 30, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 20, 9, 30, 2, tzinfo=timezone.utc),
        ]

        class Clock:
            @classmethod
            def now(cls, tz=None):
                value = moments.pop(0)
                return value if tz is None else value.astimezone(tz)

        provider = RuntimeContextProvider({"local_context": {"network_location_enabled": False}})
        with mock.patch.object(local_context, "datetime", Clock):
            first = provider.snapshot()
            second = provider.snapshot()
        self.assertEqual(first["second"], 0)
        self.assertEqual(second["second"], 2)
        self.assertEqual(first["weekday"], 2)
        self.assertEqual(first["source"], "system_clock")
        self.assertEqual(first["location_status"], "disabled")

    def test_manual_city_wins_without_starting_lookup(self):
        provider = RuntimeContextProvider({"local_context": {
            "city": "嘉兴", "country": "中国", "network_location_enabled": True,
        }})
        with mock.patch.object(local_context, "_fetch_location") as fetch:
            snapshot = provider.snapshot()
        fetch.assert_not_called()
        self.assertEqual(snapshot["city"], "嘉兴")
        self.assertEqual(snapshot["country"], "中国")
        self.assertEqual(snapshot["location_source"], "config")
        self.assertEqual(snapshot["location_status"], "manual")

    def test_network_lookup_is_opt_in_and_disabled_cache_is_not_exposed(self):
        provider = RuntimeContextProvider({"local_context": {"city": "", "network_location_enabled": True}})
        with mock.patch.object(local_context, "_fetch_location", return_value={"city": "Jiaxing"}):
            provider.snapshot()
            provider._worker.join(1)
            self.assertEqual(provider.snapshot()["city"], "Jiaxing")
            provider._config["local_context"]["network_location_enabled"] = False
            disabled = provider.snapshot()
        self.assertIsNone(disabled["city"])
        self.assertEqual(disabled["location_status"], "disabled")

        implicit = RuntimeContextProvider({})
        with mock.patch.object(local_context, "_fetch_location") as fetch:
            self.assertEqual(implicit.snapshot()["location_status"], "disabled")
            fetch.assert_not_called()

    def test_initial_unknown_then_async_cache_and_stale_status(self):
        clock = [100.0]
        second_started = threading.Event()
        release_second = threading.Event()
        calls = []

        def fetch():
            calls.append(1)
            if len(calls) == 1:
                return {"city": "Jiaxing", "country": "China", "region": "Zhejiang"}
            second_started.set()
            release_second.wait(1)
            return {"city": "Jiaxing"}

        provider = RuntimeContextProvider({"local_context": {
            "network_location_enabled": True, "location_refresh_sec": 5,
        }})
        with mock.patch.object(local_context, "_fetch_location", side_effect=fetch), \
                mock.patch.object(local_context.time, "monotonic", side_effect=lambda: clock[0]):
            first = provider.snapshot()
            # The lookup may finish before snapshot takes its cache lock.
            self.assertIn(first["location_status"], ("unknown", "available"))
            if first["location_status"] == "available":
                self.assertEqual(first["city"], "Jiaxing")
            provider._worker.join(1)
            cached = provider.snapshot()
            self.assertEqual(cached["city"], "Jiaxing")
            self.assertEqual(cached["location_source"], "ip_estimate")
            self.assertTrue(cached["location_approximate"])
            self.assertFalse(cached["location_stale"])
            clock[0] = 105.0
            stale = provider.snapshot()
            self.assertTrue(second_started.wait(1))
            self.assertEqual(stale["location_status"], "stale")
            self.assertTrue(stale["location_stale"])
            release_second.set()
            provider._worker.join(1)
        self.assertEqual(len(calls), 2)

    def test_failure_backoff_prevents_per_snapshot_retry(self):
        clock = [200.0]
        provider = RuntimeContextProvider({"local_context": {"network_location_enabled": True}})
        with mock.patch.object(local_context, "_fetch_location", side_effect=ValueError("offline")) as fetch, \
                mock.patch.object(local_context.time, "monotonic", side_effect=lambda: clock[0]):
            provider.snapshot()
            provider._worker.join(1)
            for _ in range(5):
                self.assertEqual(provider.snapshot()["location_status"], "unknown")
            self.assertEqual(fetch.call_count, 1)
            clock[0] += 60
            provider.snapshot()
            provider._worker.join(1)
            self.assertEqual(fetch.call_count, 2)

    def test_concurrent_snapshots_share_single_background_request(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def fetch():
            calls.append(1)
            entered.set()
            release.wait(1)
            return {"city": "Jiaxing"}

        provider = RuntimeContextProvider({"local_context": {"network_location_enabled": True}})
        with mock.patch.object(local_context, "_fetch_location", side_effect=fetch):
            threads = [threading.Thread(target=provider.snapshot) for _ in range(12)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(1)
            self.assertTrue(entered.wait(1))
            self.assertEqual(len(calls), 1)
            release.set()
            provider._worker.join(1)

    def test_transport_is_https_direct_and_response_is_allowlisted(self):
        body = json.dumps({
            "success": True, "country": "China", "country_code": "CN",
            "region": "Zhejiang", "city": "Jiaxing", "ip": "203.0.113.7",
            "latitude": 30.0, "longitude": 120.0,
        }).encode("utf-8")

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit):
                return body[:limit]

        opener = mock.Mock()
        opener.open.return_value = Response()
        with mock.patch.object(local_context, "build_opener", return_value=opener) as build:
            result = local_context._fetch_location()
        opener_arg = build.call_args.args[0]
        self.assertIsInstance(opener_arg, local_context.ProxyHandler)
        self.assertEqual(opener_arg.proxies, {})
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.startswith("https://"))
        self.assertEqual(result, {
            "city": "Jiaxing", "country": "China", "country_code": "CN", "region": "Zhejiang",
        })

    def test_invalid_or_oversized_responses_fail_closed(self):
        class Response:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit):
                return self.body[:limit]

        for body in (b"not json", b'{"success":false,"city":"Jiaxing"}',
                     b'{"success":true,"city":""}', b"x" * (local_context._MAX_RESPONSE_BYTES + 1)):
            with self.subTest(size=len(body)):
                opener = mock.Mock()
                opener.open.return_value = Response(body)
                with mock.patch.object(local_context, "build_opener", return_value=opener):
                    with self.assertRaises((ValueError, UnicodeDecodeError, json.JSONDecodeError)):
                        local_context._fetch_location()

    def test_render_does_not_include_raw_network_identifiers(self):
        provider = RuntimeContextProvider({"local_context": {"network_location_enabled": True}})
        with mock.patch.object(local_context, "_fetch_location", return_value={
            "city": "Jiaxing", "country": "China", "ip": "203.0.113.7",
            "latitude": "30.0", "longitude": "120.0",
        }):
            provider.snapshot()
            provider._worker.join(1)
            rendered = provider.render()
            snapshot = provider.snapshot()
        self.assertIn("Jiaxing", rendered)
        self.assertNotIn("203.0.113.7", rendered)
        self.assertNotIn("203.0.113.7", repr(snapshot))
        self.assertNotIn("latitude", snapshot)
        self.assertNotIn("longitude", snapshot)

    def test_shared_factory_returns_same_provider_for_same_config_values(self):
        first = get_local_context({"local_context": {"city": "嘉兴", "network_location_enabled": False}})
        second = get_local_context({"local_context": {"city": "嘉兴", "network_location_enabled": False}})
        self.assertIs(first, second)


if __name__ == "__main__":
    unittest.main()
