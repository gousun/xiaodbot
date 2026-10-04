"""Tests for laya_client (HTTP client + multi-level index routing).

No real network and no laya import anywhere: the HTTP layer is tested against
a patched ``urllib.request.urlopen``, the multi-level walk against a
hand-rolled fake ``decide`` plus a real :class:`memory_store.MemoryStore`
inside a ``tempfile.TemporaryDirectory``.
"""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import unittest
import urllib.error
from unittest import mock

from laya_client import DEFAULT_CONFIG, LayaClient, LayaError, RouteResult, load_config
from memory_store import MemoryStore


def laya_answer(
    choice: str | None = None,
    confidence: float = 0.9,
    probabilities: dict | None = None,
    need_agent: float = 0.0,
    omit_probabilities: bool = False,
    trivial: float = 0.0,
) -> dict:
    """One /decide response body shaped like laya_service's.

    ``omit_probabilities=True`` builds a bucket WITHOUT the probabilities key
    to exercise the degraded gate path (design §4.6).  ``trivial`` is the
    0019 (R3) noul probability for the same-batch trivial question.
    """
    bucket = {"type": "choice", "choice": choice, "confidence": confidence}
    if not omit_probabilities:
        if probabilities is None:
            probabilities = {choice: round(confidence, 4)} if choice else {}
        bucket["probabilities"] = probabilities
    return {
        "ok": True,
        "answers": {
            "bucket": bucket,
            "need_agent": {"type": "noul", "noul": need_agent},
            "trivial": {"type": "noul", "noul": trivial},
        },
        "routing": {"model": "multilingual", "reason": "test"},
        "shortlist": None,
        "latency_ms": 1,
    }


class FakeDecide:
    """Stands in for ``LayaClient.decide`` with a scripted list of results.

    A scripted entry that is an Exception instance is raised instead of
    returned.  Every call is recorded (state/questions/shortlist/model).
    """

    def __init__(self, results: list) -> None:
        self.results = list(results)
        self.calls: list[dict] = []

    def __call__(self, state, questions, shortlist=None, model=None):
        self.calls.append(
            {"state": state, "questions": questions, "shortlist": shortlist, "model": model}
        )
        if not self.results:
            raise AssertionError("FakeDecide ran out of scripted results")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class _FakeResponse:
    """Context-manager response standing in for urllib's."""

    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://test", code, "err", None, io.BytesIO(body))


# --- HTTP layer -----------------------------------------------------------

class ClientTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.client = LayaClient(base_url="http://127.0.0.1:7861", timeout=0.5)


class TestHealth(ClientTestCase):
    def test_health_returns_payload(self):
        payload = {"ok": True, "loaded": ["english", "multilingual"], "device": "cuda", "pid": 42}
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(payload)) as mocked:
            result = self.client.health()
        self.assertEqual(result, payload)
        request = mocked.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertTrue(request.full_url.endswith("/health"))

    def test_health_network_error_raises_laya_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            with self.assertRaises(LayaError):
                self.client.health()

    def test_health_http_error_raises_laya_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=http_error(503, b"")):
            with self.assertRaises(LayaError) as caught:
                self.client.health()
        self.assertIn("503", str(caught.exception))


class TestDecide(ClientTestCase):
    def test_decide_returns_response_payload(self):
        body = laya_answer(choice="greeting", confidence=0.9)
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(body)):
            result = self.client.decide("你好", {"bucket": {"type": "noul", "instructions": "x"}})
        self.assertTrue(result["ok"])
        self.assertEqual(result["answers"]["bucket"]["choice"], "greeting")
        self.assertEqual(result["routing"]["model"], "multilingual")
        self.assertEqual(result["latency_ms"], 1)

    def test_decide_timeout_raises_laya_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
            with self.assertRaises(LayaError):
                self.client.decide("你好", {"q": {"type": "noul", "instructions": "x"}})

    def test_decide_ok_false_raises_laya_error(self):
        body = {"ok": False, "error": "questions must be a non-empty object", "error_type": "ValueError"}
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(body)):
            with self.assertRaises(LayaError) as caught:
                self.client.decide("你好", {})
        self.assertIn("questions must be a non-empty object", str(caught.exception))

    def test_decide_http_400_carries_service_error_message(self):
        body = json.dumps({"ok": False, "error": "bad questions", "error_type": "ValueError"}).encode()
        with mock.patch("urllib.request.urlopen", side_effect=http_error(400, body)):
            with self.assertRaises(LayaError) as caught:
                self.client.decide("你好", {})
        self.assertIn("400", str(caught.exception))
        self.assertIn("bad questions", str(caught.exception))

    def test_decide_sends_expected_body(self):
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(laya_answer())) as mocked:
            self.client.decide("你好", {"bucket": {"type": "noul", "instructions": "x"}}, model=None)
        request = mocked.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/decide"))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        sent = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent["state"], "你好")
        self.assertEqual(sent["model"], None)
        self.assertIsNone(sent["shortlist"])
        self.assertIn("bucket", sent["questions"])


# --- multi-level routing --------------------------------------------------

class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self._tmp.name, "memory.db"))
        self.client = LayaClient()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def route(self, results: list, text: str = "你好呀", config: dict | None = None):
        """Attach a FakeDecide to the client and run one route_text walk."""
        fake = FakeDecide(results)
        self.client.decide = fake  # type: ignore[method-assign]
        self.fake = fake
        return self.client.route_text(text, self.store, config=config)


def build_tree(store: MemoryStore) -> None:
    """Two branches; 'motion/back' is deliberately a leaf without memories."""
    store.create_index("greeting", "greeting", "打招呼类")
    store.create_index("greeting/hello", "hello", "说你好")
    store.create_index("greeting/bye", "bye", "说再见")
    store.create_index("motion", "motion", "运动指令")
    store.create_index("motion/forward", "forward", "往前开")
    store.create_index("motion/back", "back", "往后退")
    store.create_memory("greeting/hello", "问好", reply_text="你好呀")
    store.create_memory("greeting/bye", "道别", reply_text="再见啦")
    store.create_memory("motion/forward", "前进", reply_text="好，我往前开")


class TestRouteHit(StoreTestCase):
    def test_single_level_hit(self):
        self.store.create_index("hello", "hello", "说你好")
        self.store.create_memory("hello", "问好", reply_text="你好呀")
        result = self.route([laya_answer("hello", 0.92)])
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "hello")
        self.assertEqual(result.memory["title"], "问好")
        self.assertEqual(result.confidence, 0.92)
        self.assertEqual(result.reason, "命中记忆「问好」")
        self.assertEqual(len(self.fake.calls), 1)

    def test_multi_level_hit_three_layers(self):
        self.store.create_index("a", "a", "第一层")
        self.store.create_index("a/b", "b", "第二层")
        self.store.create_index("a/b/c", "c", "第三层")
        self.store.create_memory("a/b/c", "深层记忆", reply_text="到了")
        result = self.route([laya_answer("a"), laya_answer("b"), laya_answer("c")])
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "a/b/c")
        self.assertEqual(result.memory["title"], "深层记忆")
        self.assertEqual(len(self.fake.calls), 3)
        self.assertEqual([call["state"] for call in self.fake.calls], ["你好呀"] * 3)

    def test_best_memory_by_hit_count(self):
        build_tree(self.store)
        mid = self.store.create_memory("greeting/hello", "备用问好", reply_text="嗨")
        self.store.touch_memory(mid)
        self.store.touch_memory(mid)
        result = self.route([laya_answer("greeting"), laya_answer("hello")])
        self.assertTrue(result.hit)
        self.assertEqual(result.memory["id"], mid)


class TestRouteMiss(StoreTestCase):
    def test_empty_index_misses_without_calling_laya(self):
        result = self.route([laya_answer("x")])
        self.assertFalse(result.hit)
        self.assertIsNone(result.path)
        self.assertIsNone(result.memory)
        self.assertEqual(result.reason, "索引为空")
        self.assertEqual(len(self.fake.calls), 0)

    def test_top_prob_below_floor_misses(self):
        build_tree(self.store)
        result = self.route([laya_answer("greeting", 0.2)])
        self.assertFalse(result.hit)
        self.assertIn("第 1 层", result.reason)
        self.assertIn("概率不足", result.reason)
        self.assertEqual(result.confidence, 0.2)

    def test_leaf_without_memory_misses(self):
        build_tree(self.store)
        result = self.route([laya_answer("motion"), laya_answer("back")])
        self.assertFalse(result.hit)
        self.assertEqual(result.reason, "叶子下没有记忆")
        self.assertEqual(len(self.fake.calls), 2)

    def test_max_depth_exceeded_misses(self):
        for path in ("a", "a/b", "a/b/c", "a/b/c/d", "a/b/c/d/e"):
            self.store.create_index(path, path.rsplit("/", 1)[-1], f"描述 {path}")
        result = self.route(
            [laya_answer("a"), laya_answer("b"), laya_answer("c"), laya_answer("d")]
        )
        self.assertFalse(result.hit)
        self.assertEqual(result.reason, "超过最大深度")
        self.assertEqual(len(self.fake.calls), 4)  # depth 5 never reaches Laya
        self.assertEqual(len(result.trace), 4)

    def test_invalid_choice_misses(self):
        build_tree(self.store)
        result = self.route([laya_answer("nope", 0.99)])
        self.assertFalse(result.hit)
        self.assertEqual(result.reason, "第 1 层未能选出有效子节点")

    def test_miss_result_has_no_path_or_memory(self):
        build_tree(self.store)
        result = self.route([laya_answer("greeting", 0.1)])
        self.assertFalse(result.hit)
        self.assertIsNone(result.path)
        self.assertIsNone(result.memory)


class TestNeedAgent(StoreTestCase):
    def test_need_agent_set_even_on_hit(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", need_agent=0.8), laya_answer("hello")]
        )
        self.assertTrue(result.hit)
        self.assertTrue(result.need_agent)

    def test_need_agent_not_set_when_below_threshold(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", need_agent=0.2), laya_answer("hello")]
        )
        self.assertTrue(result.hit)
        self.assertFalse(result.need_agent)


class TestTrace(StoreTestCase):
    def test_trace_structure_and_length(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", 0.7, {"greeting": 0.8, "motion": 0.2}),
             laya_answer("hello", 0.8, {"hello": 0.85, "bye": 0.15})]
        )
        self.assertEqual(len(result.trace), 2)
        first, second = result.trace
        for entry in result.trace:
            for key in ("level", "parent", "criteria", "choice", "confidence", "probabilities"):
                self.assertIn(key, entry)
        self.assertEqual(first["level"], 1)
        self.assertEqual(first["parent"], "")
        self.assertEqual(first["choice"], "greeting")
        self.assertEqual(first["criteria"], ["greeting", "motion"])
        self.assertEqual(second["level"], 2)
        self.assertEqual(second["parent"], "greeting")
        self.assertEqual(second["choice"], "hello")
        self.assertEqual(second["probabilities"], {"hello": 0.85, "bye": 0.15})

    def test_questions_carry_children_descriptions(self):
        build_tree(self.store)
        self.route([laya_answer("greeting"), laya_answer("hello")])
        first = self.fake.calls[0]["questions"]
        first_criteria = first["bucket"]["criteria"]
        # 子节点描述照旧，另加固定的逃生项 __none__（0016：防止树小就乱命中）
        self.assertEqual(first_criteria["greeting"], "打招呼类")
        self.assertEqual(first_criteria["motion"], "运动指令")
        self.assertIn("__none__", first_criteria)
        self.assertEqual(len(first_criteria), 3)
        self.assertEqual(first["bucket"]["type"], "choice")
        self.assertEqual(first["need_agent"]["type"], "noul")
        second = self.fake.calls[1]["questions"]
        second_criteria = second["bucket"]["criteria"]
        self.assertEqual(second_criteria["hello"], "说你好")
        self.assertEqual(second_criteria["bye"], "说再见")
        self.assertIn("__none__", second_criteria)  # 每一层都有逃生项
        self.assertEqual(len(second_criteria), 3)


class TestShortlist(StoreTestCase):
    def test_shortlist_enabled_when_children_exceed_k(self):
        build_tree(self.store)
        self.route(
            [laya_answer("greeting"), laya_answer("hello")],
            config={"shortlist_k": 1, "use_shortlist": True},
        )
        self.assertEqual(self.fake.calls[0]["shortlist"], {"enabled": True, "k": 1})
        # level 2 also has 2 children > k=1, so it shortlists too
        self.assertEqual(self.fake.calls[1]["shortlist"], {"enabled": True, "k": 1})

    def test_shortlist_not_used_when_children_within_k(self):
        build_tree(self.store)
        self.route([laya_answer("greeting"), laya_answer("hello")])
        self.assertIsNone(self.fake.calls[0]["shortlist"])
        self.assertIsNone(self.fake.calls[1]["shortlist"])

    def test_shortlist_disabled_by_config(self):
        build_tree(self.store)
        self.route(
            [laya_answer("greeting"), laya_answer("hello")],
            config={"shortlist_k": 1, "use_shortlist": False},
        )
        self.assertIsNone(self.fake.calls[0]["shortlist"])


class TestTopProbGate(StoreTestCase):
    """Design §4.6: gate on the raw top probability (floor scales with
    n_options, margin against the runner-up); Laya's `confidence` is
    display-only and gates only in degraded mode."""

    def test_three_options_p1_06_passes(self):
        build_tree(self.store)
        self.store.create_index("chat", "chat", "闲聊类")
        result = self.route(
            [
                laya_answer("greeting", 0.55, {"greeting": 0.6, "motion": 0.3, "chat": 0.1}),
                laya_answer("hello", 0.9),
            ]
        )
        self.assertTrue(result.hit)  # p_min = max(0.25, 1.5/3) = 0.5 <= 0.6
        self.assertTrue(result.trace[0]["pass"])

    def test_three_options_p1_04_misses(self):
        build_tree(self.store)
        self.store.create_index("chat", "chat", "闲聊类")
        result = self.route(
            # 3 个真实子节点 + 逃生项 → n=4 → p_min = max(0.25, 1.5/4) = 0.375
            [laya_answer("greeting", 0.30, {"greeting": 0.30, "motion": 0.25, "chat": 0.20})]
        )
        self.assertFalse(result.hit)
        self.assertIn("第 1 层", result.reason)
        self.assertIn("概率不足", result.reason)

    def test_twenty_options_p1_026_passes(self):
        labels = [f"opt{i:02d}" for i in range(20)]
        for label in labels:
            self.store.create_index(label, label, f"描述 {label}")
        self.store.create_memory("opt07", "记忆", reply_text="好")
        probabilities = {label: 0.04 for label in labels}
        probabilities["opt07"] = 0.26
        result = self.route([laya_answer("opt07", 0.26, probabilities)])
        self.assertTrue(result.hit)  # floor stays min_top_prob=0.25 despite 20 options
        self.assertEqual(result.trace[0]["n_options"], 21)  # 20 个子节点 + 逃生项

    def test_margin_fail_misses(self):
        build_tree(self.store)
        self.store.create_index("chat", "chat", "闲聊类")
        result = self.route(
            [laya_answer("greeting", 0.55, {"greeting": 0.5, "motion": 0.45, "chat": 0.05})]
        )
        self.assertFalse(result.hit)  # floor 0.5 passes, but 0.5 < 1.5 * 0.45
        self.assertIn("差距不够", result.reason)

    def test_single_option_skips_margin_check(self):
        self.store.create_index("hello", "hello", "说你好")
        self.store.create_memory("hello", "问好", reply_text="你好呀")
        result = self.route([laya_answer("hello", 0.8)])
        self.assertTrue(result.hit)  # no runner-up -> margin check skipped；0.8 也过了 0.75 的单候选门槛
        self.assertIsNone(result.trace[0]["p2"])
        self.assertEqual(result.trace[0]["n_options"], 2)  # 1 个子节点 + 逃生项
        # 只有一个真实候选时门槛收紧到 0.75：0.6 判 MISS
        result2 = self.route([laya_answer("hello", 0.6)])
        self.assertFalse(result2.hit)
        # n=2 时 p_min 本身就是 max(0.25, 1.5/2)=0.75，所以先命中"概率不足"分支；
        # TWO_WAY_MIN_PROB 是同一门槛的显式兜底（min_top_prob 被调高时才会走到）。
        self.assertIn("概率不足", result2.reason)
        self.assertIn("0.75", result2.reason)

    def test_missing_probabilities_degrades_without_raising(self):
        build_tree(self.store)
        result = self.route(
            [
                laya_answer("greeting", 0.9, omit_probabilities=True),
                laya_answer("hello", 0.9, omit_probabilities=True),
            ]
        )
        self.assertTrue(result.hit)
        self.assertTrue(all(entry["degraded"] for entry in result.trace))
        result = self.route([laya_answer("greeting", 0.1, omit_probabilities=True)])
        self.assertFalse(result.hit)
        self.assertIn("概率不足", result.reason)
        self.assertTrue(result.trace[0]["degraded"])

    def test_trace_records_new_fields(self):
        build_tree(self.store)
        result = self.route(
            [
                laya_answer("greeting", 0.7, {"greeting": 0.8, "motion": 0.2}),
                laya_answer("hello", 0.8, {"hello": 0.85, "bye": 0.15}),
            ]
        )
        for entry in result.trace:
            for key in ("p1", "p2", "n_options", "pass", "reason", "degraded"):
                self.assertIn(key, entry)
        first = result.trace[0]
        self.assertEqual(first["p1"], 0.8)
        self.assertEqual(first["p2"], 0.2)
        self.assertEqual(first["n_options"], 3)  # 2 个子节点 + 逃生项
        self.assertTrue(first["pass"])
        self.assertEqual(first["reason"], "")

    def test_legacy_confidence_threshold_still_readable(self):
        self.assertIn("confidence_threshold", DEFAULT_CONFIG)
        build_tree(self.store)
        result = self.route(
            [
                laya_answer("greeting", 0.6, {"greeting": 0.8, "motion": 0.2}),
                laya_answer("hello", 0.6, {"hello": 0.9, "bye": 0.1}),
            ],
            config={"confidence_threshold": 0.99},  # legacy key must not gate
        )
        self.assertTrue(result.hit)

    def test_shortlist_reduces_effective_n_options(self):
        labels = [f"opt{i}" for i in range(5)]
        for label in labels:
            self.store.create_index(label, label, f"描述 {label}")
        self.store.create_memory("opt3", "记忆", reply_text="好")
        response = laya_answer("opt3", 0.55, {"opt3": 0.55, "opt1": 0.2})
        response["shortlist"] = {
            "bucket": {
                "labels": ["opt1", "opt3"],
                "scores": [0.1, 0.55],
                "k": 2,
                "n": 5,
                "passthrough": False,
            }
        }
        result = self.route([response], config={"shortlist_k": 2})
        # Laya only scored the 2 kept labels -> floor 0.75, so p1=0.55 misses
        # (with the raw n=5 the floor would be 0.25 and this would pass).
        self.assertEqual(result.trace[0]["n_options"], 2)
        self.assertFalse(result.hit)
        self.assertIn("概率不足", result.reason)


class TestConfig(StoreTestCase):
    def test_default_config_values(self):
        self.assertEqual(
            DEFAULT_CONFIG,
            {
                "max_depth": 4,
                "min_top_prob": 0.25,
                "min_margin_ratio": 1.5,
                "need_agent_threshold": 0.5,
                "trivial_llm_threshold": 0.5,  # 0019 (R3)
                "use_laya_trivial": False,  # 0022 (R3 修正)：noul 寒暄判定默认关闭
                "shortlist_k": 20,
                "use_shortlist": True,
                "confidence_threshold": 0.45,  # legacy, readable, unused in gating
            },
        )

    def test_min_top_prob_boundary(self):
        labels = [f"opt{i}" for i in range(6)]
        for label in labels:
            self.store.create_index(label, label, f"描述 {label}")
        self.store.create_memory("opt0", "记忆", reply_text="好")
        probabilities = {label: 0.15 for label in labels}
        probabilities["opt0"] = 0.25  # p_min = max(0.25, 1.5/6) = 0.25 -> passes
        result = self.route([laya_answer("opt0", 0.25, probabilities)])
        self.assertTrue(result.hit)
        probabilities["opt0"] = 0.24
        result = self.route([laya_answer("opt0", 0.24, probabilities)])
        self.assertFalse(result.hit)
        self.assertIn("概率不足", result.reason)

    def test_config_overrides_apply(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting"), laya_answer("hello")],
            config={"max_depth": 1},
        )
        self.assertEqual(result.reason, "超过最大深度")
        result = self.route([laya_answer("greeting", 0.9)], config={"min_top_prob": 0.95})
        self.assertIn("概率不足", result.reason)

    def test_unknown_config_keys_fall_back_to_defaults(self):
        for path in ("a", "a/b", "a/b/c", "a/b/c/d", "a/b/c/d/e"):
            self.store.create_index(path, path.rsplit("/", 1)[-1], f"描述 {path}")
        result = self.route(
            [laya_answer("a"), laya_answer("b"), laya_answer("c"), laya_answer("d")],
            config={"maxdepth": 10},  # typo must NOT apply
        )
        self.assertEqual(result.reason, "超过最大深度")  # default max_depth=4 still active


class TestErrorPropagation(StoreTestCase):
    def test_laya_error_is_not_swallowed(self):
        build_tree(self.store)
        with self.assertRaises(LayaError):
            self.route([LayaError("laya service unreachable: refused")])

    def test_route_result_type_is_dataclass_fields(self):
        # 0019 (R3)：新增 trivial 字段（末尾，默认 False），字段清单同步扩展
        self.assertEqual(
            [f.name for f in RouteResult.__dataclass_fields__.values()],
            ["hit", "path", "memory", "confidence", "need_agent", "trace", "reason", "trivial"],
        )


class TestLoadConfig(unittest.TestCase):
    def test_load_config_reads_laya_section(self):
        payload = {
            "server": {"port": 8765},
            "laya": {"max_depth": 6, "base_url": "http://127.0.0.1:9999"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            config = load_config(path)
        self.assertEqual(config["max_depth"], 6)
        self.assertEqual(config["base_url"], "http://127.0.0.1:9999")
        self.assertEqual(config["confidence_threshold"], DEFAULT_CONFIG["confidence_threshold"])

    def test_load_config_missing_section_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"server": {}}, fh)
            config = load_config(path)
        self.assertEqual(config, DEFAULT_CONFIG)


class TestTrivial(StoreTestCase):
    """0022 (R3 修正)：Laya 的 noul 寒暄判定默认关闭；use_laya_trivial=true 时
    才随同一批发问（无额外调用），供 pipeline 作二次确认。"""

    LAYA_TRIVIAL_ON = {"use_laya_trivial": True}

    def test_laya_trivial_disabled_by_default(self):
        build_tree(self.store)
        result = self.route([laya_answer("greeting", 0.2, trivial=0.9)])
        self.assertFalse(result.hit)
        self.assertFalse(result.trivial)  # 恒为 False，哪怕答案里给了 0.9
        questions = self.fake.calls[0]["questions"]
        self.assertNotIn("trivial", questions)  # 默认不发 trivial 问题
        self.assertIn("bucket", questions)
        self.assertIn("need_agent", questions)
        self.assertEqual(result.trace[0]["trivial_prob"], 0.0)

    def test_trivial_question_in_same_batch_no_extra_call(self):
        self.store.create_index("hello", "hello", "说你好")
        self.store.create_memory("hello", "问好", reply_text="你好呀")
        result = self.route([laya_answer("hello", 0.9, trivial=0.9)], config=self.LAYA_TRIVIAL_ON)
        self.assertTrue(result.hit)
        self.assertEqual(len(self.fake.calls), 1)  # 单层仍只有一次 /decide
        questions = self.fake.calls[0]["questions"]
        self.assertIn("bucket", questions)
        self.assertIn("need_agent", questions)
        self.assertEqual(questions["trivial"]["type"], "noul")
        self.assertIn("寒暄", questions["trivial"]["instructions"])

    def test_trivial_true_when_prob_meets_threshold(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", 0.2, trivial=0.9)], config=self.LAYA_TRIVIAL_ON
        )
        self.assertFalse(result.hit)  # 低概率路由 → MISS
        self.assertTrue(result.trivial is True)  # MISS 也把 trivial 带出

    def test_trivial_boundary_equals_threshold_is_true(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", 0.2, trivial=0.5)], config=self.LAYA_TRIVIAL_ON
        )
        self.assertFalse(result.hit)
        self.assertTrue(result.trivial)  # >= 阈值即算

    def test_trivial_false_below_threshold(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", 0.2, trivial=0.3)], config=self.LAYA_TRIVIAL_ON
        )
        self.assertFalse(result.hit)
        self.assertFalse(result.trivial)

    def test_trivial_threshold_configurable(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", 0.2, trivial=0.9)],
            config={"trivial_llm_threshold": 0.95, "use_laya_trivial": True},
        )
        self.assertFalse(result.hit)
        self.assertFalse(result.trivial)  # 0.9 < 0.95

    def test_trivial_carried_on_leaf_without_memory_miss(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.9, trivial=0.8), laya_answer("back", 0.9, trivial=0.8)],
            config=self.LAYA_TRIVIAL_ON,
        )
        self.assertFalse(result.hit)
        self.assertEqual(result.reason, "叶子下没有记忆")
        self.assertTrue(result.trivial)

    def test_trace_carries_trivial_prob(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", 0.2, trivial=0.77)], config=self.LAYA_TRIVIAL_ON
        )
        self.assertEqual(result.trace[0]["trivial_prob"], 0.77)

    def test_route_result_trivial_defaults_false(self):
        result = RouteResult(hit=False, path=None, memory=None, confidence=0.0, need_agent=False)
        self.assertIs(result.trivial, False)


if __name__ == "__main__":
    unittest.main()
