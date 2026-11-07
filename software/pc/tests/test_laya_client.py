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

from laya_client import (
    DEFAULT_CONFIG,
    LayaClient,
    LayaError,
    RouteResult,
    judge_hit,
    load_config,
    overlap_score,
)
from memory_store import MemoryStore


def laya_answer(
    choice: str | None = None,
    confidence: float = 0.9,
    probabilities: dict | None = None,
    need_agent: float = 0.0,
    omit_probabilities: bool = False,
    kind: str | None = None,
    kind_p1: float = 0.0,
) -> dict:
    """One /decide response body shaped like laya_service's.

    ``omit_probabilities=True`` builds a bucket WITHOUT the probabilities key
    to exercise the degraded gate path (design §4.6).  ``kind``/``kind_p1``
    是 0033 的前置分流判别（不给则答案里没有 kind 键）。
    """
    bucket = {"type": "choice", "choice": choice, "confidence": confidence}
    if not omit_probabilities:
        if probabilities is None:
            probabilities = {choice: round(confidence, 4)} if choice else {}
        bucket["probabilities"] = probabilities
    answers = {
        "bucket": bucket,
        "need_agent": {"type": "noul", "noul": need_agent},
    }
    if kind is not None:
        answers["kind"] = {
            "type": "choice",
            "choice": kind,
            "confidence": kind_p1,
            "probabilities": {kind: kind_p1},
        }
    return {
        "ok": True,
        "answers": answers,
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
        # 0030 起 HIT 前还有同义复核探针（脚本耗尽 → 容错放行），调用数 +1
        self.assertEqual(len(self.fake.calls), 2)

    def test_multi_level_hit_three_layers(self):
        self.store.create_index("a", "a", "第一层")
        self.store.create_index("a/b", "b", "第二层")
        self.store.create_index("a/b/c", "c", "第三层")
        self.store.create_memory("a/b/c", "深层记忆", reply_text="到了")
        # 0029 起无关输入会被交叉校验拦下，故用与记忆匹配的文本验证多层行走
        result = self.route([laya_answer("a"), laya_answer("b"), laya_answer("c")], text="深层记忆")
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "a/b/c")
        self.assertEqual(result.memory["title"], "深层记忆")
        self.assertEqual(len(self.fake.calls), 4)  # 3 层路由 + 0030 同义复核探针
        self.assertEqual([call["state"] for call in self.fake.calls][:3], ["深层记忆"] * 3)

    def test_best_memory_by_hit_count(self):
        build_tree(self.store)
        mid = self.store.create_memory("greeting/hello", "备用问好", reply_text="嗨")
        self.store.touch_memory(mid)
        self.store.touch_memory(mid)
        result = self.route([laya_answer("greeting"), laya_answer("hello")], text="嗨")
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
        result = self.route([laya_answer("opt07", 0.26, probabilities)], text="记忆")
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
        self.assertTrue(result.hit)  # 单候选：0.8 ≥ 0.55，且无逃生项概率（相对项按 0）
        self.assertTrue(result.trace[0]["two_way"])
        self.assertIsNone(result.trace[0]["p_none"])
        self.assertIsNone(result.trace[0]["p2"])
        self.assertEqual(result.trace[0]["n_options"], 2)  # 1 个子节点 + 逃生项
        # 0036 起 n=2 用相对占优（0.55 绝对 + 1.2×p_none）：0.6 在无逃生概率时通过
        #（旧 0.75 绝对门槛已移除；相对占优不足的例子见 TestTwoWayGate）
        result2 = self.route([laya_answer("hello", 0.6)])
        self.assertTrue(result2.hit)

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
                "miss_on_low_overlap": 0.34,  # 0029/0030：judge_hit 兜底 overlap 阈值
                "use_same_intent_check": True,  # 0030：Laya 同义二次复核
                "same_intent_min_prob": 0.6,
                "use_preroute": False,  # 0039：实测不可用，默认关闭（详见 laya_client 注释）
                "preroute_min_prob": 0.75,
                "none_override_min_prob": 0.9,  # 0034：逃生项两段判定阈值
                "none_fallback_min_prob": 0.25,  # 0035：改选落地的地板（防噪声瞎挑）
                "two_way_min_prob": 0.55,  # 0036：单候选（n=2）绝对门槛（原 0.75）
                "two_way_margin_ratio": 1.2,  # 0036：相对逃生项占优比例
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
        result = self.route([laya_answer("opt0", 0.25, probabilities)], text="记忆")
        self.assertTrue(result.hit)
        probabilities["opt0"] = 0.24
        result = self.route([laya_answer("opt0", 0.24, probabilities)], text="记忆")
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
        self.assertEqual(
            [f.name for f in RouteResult.__dataclass_fields__.values()],
            ["hit", "path", "memory", "confidence", "need_agent", "trace", "reason",
             "kind", "kind_p1"],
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


# ---- 0028：空 description 的路由兜底 ----

def build_tree_with_empty_root(store: MemoryStore) -> None:
    """用户现场形态：空描述根节点 movement + 3 个有描述的兄弟根 + 记忆。"""
    store.create_index("movement", "movement", "")
    store.create_index("movement/forward", "forward", "用户让机器人向前走的移动指令")
    store.create_memory("movement/forward", "向前走", reply_text="好，我往前走")
    store.create_index("action", "action", "动作指令类")
    store.create_index("chat", "chat", "闲聊类")
    store.create_index("command", "command", "指令类")


class TestEmptyDescriptionFallback(StoreTestCase):
    def test_empty_root_gets_nonempty_fallback_with_label(self):
        build_tree_with_empty_root(self.store)
        result = self.route([laya_answer("movement"), laya_answer("forward")], text="向前走")
        self.assertTrue(result.hit)
        desc = self.fake.calls[0]["questions"]["bucket"]["criteria"]["movement"]
        self.assertTrue(desc.strip())          # 绝不给 Laya 空字符串
        self.assertIn("movement", desc)        # 兜底里含 label

    def test_fallback_includes_children_and_memory_titles(self):
        build_tree_with_empty_root(self.store)
        self.route([laya_answer("movement"), laya_answer("forward")])
        desc = self.fake.calls[0]["questions"]["bucket"]["criteria"]["movement"]
        self.assertIn("涉及：forward", desc)
        self.assertIn("相关记忆：向前走", desc)

    def test_fallback_does_not_write_store(self):
        build_tree_with_empty_root(self.store)
        self.route([laya_answer("movement"), laya_answer("forward")])
        self.assertEqual(self.store.get_index("movement")["description"], "")  # 读时兜底，不写库

    def test_all_empty_node_still_gets_nonempty_description(self):
        self.store.create_index("top", "top", "顶层")
        self.store.create_index("top/misc", "misc", "")   # 无子节点也无记忆
        self.store.create_index("top/other", "other", "其它类")
        self.store.create_memory("top/other", "别的东西", reply_text="好")
        self.route([laya_answer("top"), laya_answer("other")])
        criteria = self.fake.calls[1]["questions"]["bucket"]["criteria"]
        self.assertEqual(criteria["misc"], "与 misc 相关的内容")

    def test_trace_records_desc_fallbacks(self):
        build_tree_with_empty_root(self.store)
        result = self.route([laya_answer("movement"), laya_answer("forward")])
        self.assertEqual(result.trace[0]["desc_fallbacks"], ["movement"])
        self.assertEqual(result.trace[1]["desc_fallbacks"], [])

    def test_regression_busy_tree_still_hits_empty_root(self):
        # 关键回归：空描述根节点在 4 分支树里不许再把路由逼到 __none__/MISS
        build_tree_with_empty_root(self.store)
        result = self.route([laya_answer("movement"), laya_answer("forward")], text="向前走")
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "movement/forward")
        self.assertEqual(result.memory["title"], "向前走")


# ---- 0029：命中后交叉校验（防错命中） ----

class TestOverlapScore(unittest.TestCase):
    def test_keyword_substring_gives_high_score(self):
        memory = {"keywords": "向前走,往前走,前进", "title": "向前走"}
        self.assertGreaterEqual(overlap_score("向前走", memory), 0.8)

    def test_close_chinese_is_mid(self):
        score = overlap_score("向前走", {"title": "往前走"})
        self.assertGreaterEqual(score, 0.3)
        self.assertLess(score, 0.8)

    def test_unrelated_is_low(self):
        self.assertLess(overlap_score("左转", {"title": "向前走"}), 0.2)

    def test_empty_comparable_text_is_zero(self):
        self.assertEqual(overlap_score("你好", {"keywords": "", "title": "", "reply_text": ""}), 0.0)
        self.assertEqual(overlap_score("你好", {}), 0.0)
        self.assertEqual(overlap_score("", {"title": "你好"}), 0.0)


def build_forward_tree(store: MemoryStore) -> None:
    """用户实测形态：motion/forward 记忆 keywords=向前走,往前走,前进。"""
    store.create_index("motion", "motion", "移动指令")
    store.create_index("motion/forward", "forward", "用户让机器人向前走/往前走/前进 时选这个")
    store.create_memory("motion/forward", "向前走", reply_text="好，我往前走",
                        keywords="向前走,往前走,前进")


class TestHitCrossCheck(StoreTestCase):
    def test_leaf_relevance_beats_hit_count(self):
        self.store.create_index("motion", "motion", "移动指令")
        self.store.create_index("motion/all", "all", "各种移动")
        self.store.create_memory("motion/all", "天气怎么样", keywords="天气,气温")
        self.store.create_memory("motion/all", "往前走", keywords="往前走,前进")
        rows = self.store.find_memories("motion/all")
        for _ in range(20):
            self.store.touch_memory(rows[0]["id"])
        self.assertGreater(self.store.find_memories("motion/all")[0]["hit_count"],
                           self.store.find_memories("motion/all")[1]["hit_count"])
        result = self.route([laya_answer("motion"), laya_answer("all")], text="往前走",
                            config={"use_same_intent_check": False})
        self.assertTrue(result.hit)
        self.assertEqual(result.memory["title"], "往前走")

    def test_leaf_with_only_unrelated_memories_is_miss(self):
        self.store.create_index("motion", "motion", "移动指令")
        self.store.create_index("motion/all", "all", "各种移动")
        self.store.create_memory("motion/all", "天气怎么样", keywords="天气,气温")
        result = self.route([laya_answer("motion"), laya_answer("all")], text="往前走")
        self.assertFalse(result.hit)

    def test_wrong_input_misses_even_when_laya_picks_forward(self):
        # 关键回归：输入「左转」，即使 Laya 误选 motion/forward 也必须降级 MISS
        #（0030 起「左转」命中方向互斥组守卫，理由从 low_overlap 变为 reverse_coverage_miss）
        build_forward_tree(self.store)
        result = self.route([laya_answer("motion"), laya_answer("forward")], text="左转")
        self.assertFalse(result.hit)
        self.assertIn("防错命中", result.reason)
        self.assertIn("reverse_coverage_miss", result.reason)
        self.assertEqual(result.trace[-1]["judge_reason"], "reverse_coverage_miss")

    def test_right_input_still_hits(self):
        build_forward_tree(self.store)
        result = self.route([laya_answer("motion"), laya_answer("forward")], text="向前走")
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "motion/forward")
        self.assertEqual(result.trace[-1]["judge_reason"], "keyword_substring")

    def test_threshold_configurable(self):
        build_forward_tree(self.store)
        # 「朝前走」无 keyword 子串（互斥组 A 被记忆覆盖 → 走兜底 overlap≈0.5）：
        # 默认阈值放行，调高后 MISS
        result = self.route([laya_answer("motion"), laya_answer("forward")], text="朝前走")
        self.assertTrue(result.hit)
        self.assertEqual(result.trace[-1]["judge_reason"], "overlap_pass")
        result = self.route(
            [laya_answer("motion"), laya_answer("forward")],
            text="朝前走",
            config={"miss_on_low_overlap": 0.95},
        )
        self.assertFalse(result.hit)
        self.assertIn("防错命中", result.reason)
        self.assertEqual(result.trace[-1]["judge_reason"], "low_overlap")

    def test_memory_without_keywords_falls_back_not_reverse_rejected(self):
        # keywords 为空：不因反向覆盖拒绝（退回 overlap 兜底，仍可能因低重合 MISS）
        build_forward_tree(self.store)
        original_find = self.store.find_memories

        def find_without_keywords(path, include_descendants=False):
            return [
                {**row, "keywords": ""}
                for row in original_find(path, include_descendants=include_descendants)
            ]

        self.store.find_memories = find_without_keywords  # type: ignore[method-assign]
        result = self.route([laya_answer("motion"), laya_answer("forward")], text="左转")
        self.assertFalse(result.hit)
        self.assertNotIn("reverse_coverage_miss", result.reason)
        self.assertIn("重合度过低", result.reason)
        self.assertEqual(result.trace[-1]["judge_reason"], "low_overlap")

    def test_trace_records_judge_reason(self):
        build_forward_tree(self.store)
        result = self.route([laya_answer("motion"), laya_answer("forward")], text="左转")
        self.assertIn("judge_reason", result.trace[-1])
        self.assertEqual(result.trace[-1]["judge_reason"], "reverse_coverage_miss")


# ---- 0030：命中判别升级（双向覆盖 + 互斥守卫 + 同义复核） ----

class TestJudgeHit(unittest.TestCase):
    FORWARD_MEMORY = {"keywords": "向前走,往前走,前进", "title": "向前走", "reply_text": "好，我往前走"}

    def test_forward_keyword_substring_passes(self):
        self.assertEqual(judge_hit("向前走", self.FORWARD_MEMORY), (True, "keyword_substring"))

    def test_left_turn_rejected_by_direction_group(self):
        passed, reason = judge_hit("左转", self.FORWARD_MEMORY)
        self.assertFalse(passed)
        self.assertEqual(reason, "reverse_coverage_miss")

    def test_backward_group_pass_and_reject(self):
        self.assertEqual(judge_hit("往后退", {"keywords": "后退,向后"}), (True, "keyword_substring"))
        passed, reason = judge_hit("往后退", {"keywords": "前进,向前走", "title": "向前走"})
        self.assertFalse(passed)
        self.assertEqual(reason, "reverse_coverage_miss")

    def test_body_part_group_rejects(self):
        # 部位互斥：输入含「头」而记忆只谈「手」→ 拒绝
        passed, reason = judge_hit("把头抬起来", {"keywords": "抬手,举手", "title": "举手"})
        self.assertFalse(passed)
        self.assertEqual(reason, "reverse_coverage_miss")

    def test_wave_input_not_rejected(self):
        # 0029 误伤回归：「跟我挥挥手」必须命中（挥挥手里有「挥手」子串）
        self.assertEqual(judge_hit("跟我挥挥手", {"keywords": "挥手,招手"}), (True, "keyword_substring"))

    def test_no_known_action_word_falls_back_to_overlap(self):
        memory = {"keywords": "", "title": "问好", "reply_text": "你好呀"}
        self.assertEqual(judge_hit("你好呀", memory), (True, "overlap_pass"))

    def test_empty_keywords_falls_back_not_reverse_rejected(self):
        # keywords 为空：不因反向覆盖拒绝，退回兜底（低重合 → low_overlap）
        passed, reason = judge_hit("左转", {"keywords": "", "title": "向前走"})
        self.assertFalse(passed)
        self.assertEqual(reason, "low_overlap")

    def test_stop_group_rejects(self):
        passed, reason = judge_hit("停下", {"keywords": "前进,向前走"})
        self.assertFalse(passed)
        self.assertEqual(reason, "reverse_coverage_miss")

    def test_empty_input_passes(self):
        self.assertEqual(judge_hit("", self.FORWARD_MEMORY), (True, "empty_input"))


def same_intent_answer(choice: str, confidence: float = 0.9) -> dict:
    same = confidence if choice == "same" else round(1 - confidence, 4)
    not_same = confidence if choice == "not_same" else round(1 - confidence, 4)
    return {
        "ok": True,
        "answers": {
            "same_intent": {
                "type": "choice",
                "choice": choice,
                "confidence": confidence,
                "probabilities": {"same": same, "not_same": not_same},
            },
        },
        "routing": {"model": "multilingual", "reason": "test"},
        "shortlist": None,
        "latency_ms": 1,
    }


class TestSameIntentProbe(StoreTestCase):
    def test_same_high_prob_hits(self):
        build_forward_tree(self.store)
        result = self.route(
            [laya_answer("motion"), laya_answer("forward"), same_intent_answer("same", 0.9)],
            text="往前走",
        )
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "motion/forward")
        self.assertEqual(result.trace[-1]["same_intent_p1"], 0.9)

    def test_not_same_high_prob_misses(self):
        build_forward_tree(self.store)
        result = self.route(
            [laya_answer("motion"), laya_answer("forward"), same_intent_answer("not_same", 0.85)],
            text="往前走",
        )
        self.assertFalse(result.hit)
        self.assertEqual(result.reason, "laya_same_intent_reject")

    def test_laya_error_passes(self):
        build_forward_tree(self.store)
        result = self.route(
            [laya_answer("motion"), laya_answer("forward"), LayaError("复核服务挂了")],
            text="往前走",
        )
        self.assertTrue(result.hit)  # 复核不可用 → 按放行，不把命中废掉

    def test_disabled_skips_probe(self):
        build_forward_tree(self.store)
        result = self.route(
            [laya_answer("motion"), laya_answer("forward")],
            text="向前走",
            config={"use_same_intent_check": False},
        )
        self.assertTrue(result.hit)
        self.assertEqual(len(self.fake.calls), 2)  # 只有 2 层路由，无复核调用
        self.assertNotIn("same_intent_p1", result.trace[-1])

    def test_probe_state_carries_memory_context(self):
        build_forward_tree(self.store)
        self.route(
            [laya_answer("motion"), laya_answer("forward"), same_intent_answer("same", 0.9)],
            text="往前走",
        )
        state = self.fake.calls[-1]["state"]
        self.assertIn("用户这句话：往前走", state)
        self.assertIn("记忆标题：向前走", state)
        self.assertIn("记忆关键词：向前走", state)

    def test_unclear_answer_passes(self):
        # 判不出（choices/概率缺失）→ 容错放行
        build_forward_tree(self.store)
        unclear = {"ok": True, "answers": {"same_intent": {"type": "choice", "choice": None}},
                   "routing": {}, "shortlist": None, "latency_ms": 1}
        result = self.route(
            [laya_answer("motion"), laya_answer("forward"), unclear],
            text="往前走",
        )
        self.assertTrue(result.hit)


# ---- 0033：前置分流（kind 判别随批带回） ----

class TestPreRoute(StoreTestCase):
    def test_kind_question_in_same_batch_no_extra_call(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", kind="answer_only", kind_p1=0.9),
             laya_answer("hello", kind="answer_only", kind_p1=0.9)],
        )
        self.assertTrue(result.hit)
        # 3 次调用 = 2 层路由（greeting→hello）+ 1 次 0030 同义复核探针。
        # kind 与 bucket/need_agent 在同一次 decide 里发送（见实现：同一个 questions
        # dict 一次 self.decide），没有因 kind 增加任何额外路由调用。
        self.assertEqual(len(self.fake.calls), 3)
        for call in self.fake.calls[:2]:  # 两层路由调用都同时携带三个问题
            questions = call["questions"]
            self.assertIn("bucket", questions)
            self.assertIn("need_agent", questions)
            self.assertIn("kind", questions)
        probe_questions = self.fake.calls[2]["questions"]
        self.assertIn("same_intent", probe_questions)     # 第 3 次是同义复核探针
        self.assertNotIn("kind", probe_questions)
        questions = self.fake.calls[0]["questions"]
        self.assertEqual(questions["kind"]["type"], "choice")
        self.assertEqual(
            set(questions["kind"]["criteria"]),
            {"answer_only", "action", "remember", "other"},
        )

    def test_kind_and_p1_carried_on_hit(self):
        build_tree(self.store)
        result = self.route(
            [laya_answer("greeting", kind="answer_only", kind_p1=0.9),
             laya_answer("hello", kind="answer_only", kind_p1=0.9)],
        )
        self.assertTrue(result.hit)
        self.assertEqual(result.kind, "answer_only")
        self.assertEqual(result.kind_p1, 0.9)
        self.assertEqual(result.trace[0]["kind"], "answer_only")
        self.assertEqual(result.trace[0]["kind_p1"], 0.9)

    def test_kind_carried_on_miss(self):
        build_tree(self.store)
        result = self.route([laya_answer("greeting", 0.2, kind="action", kind_p1=0.8)])
        self.assertFalse(result.hit)
        self.assertEqual(result.kind, "action")
        self.assertEqual(result.kind_p1, 0.8)

    def test_route_result_kind_defaults(self):
        result = RouteResult(hit=False, path=None, memory=None, confidence=0.0, need_agent=False)
        self.assertEqual(result.kind, "")
        self.assertEqual(result.kind_p1, 0.0)

    def test_kind_defaults_empty_without_answer(self):
        build_tree(self.store)
        result = self.route([laya_answer("hello")])  # 答案里没有 kind 键
        self.assertEqual(result.kind, "")
        self.assertEqual(result.kind_p1, 0.0)


# ---- 0034：逃生项两段判定（none_override_min_prob） ----

def escape_answer(probabilities: dict, confidence: float = 0.9) -> dict:
    return laya_answer("__none__", confidence, probabilities)


def build_override_tree(store: MemoryStore) -> None:
    store.create_index("motion", "motion", "移动指令")
    store.create_index("motion/forward", "forward", "用户让机器人向前走/往前走/前进 时选这个")
    store.create_memory("motion/forward", "向前走", reply_text="好，我往前走",
                        keywords="向前走,往前走,前进")


class TestNoneOverride(StoreTestCase):
    def test_none_above_threshold_still_miss(self):
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.95, "forward": 0.05})],
            text="讲个笑话",
        )
        self.assertFalse(result.hit)  # 阈值以上不推翻：确信不属于
        self.assertIn("选择了逃生项", result.reason)

    def test_none_below_threshold_overridden_with_trace(self):
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好，我往前走", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.81, "forward": 0.30})],
            text="向前走",
        )
        self.assertTrue(result.hit)  # 0.81 < 0.9 → 改选真实节点（0.30 ≥ 0.25 地板）继续走
        self.assertEqual(result.trace[0]["none_overridden"], True)
        self.assertEqual(result.trace[0]["none_p1"], 0.81)

    def test_overridden_entry_still_guarded_by_judge(self):
        # 入口放宽 ≠ 绕过守卫：改选后下游 judge_hit 不过 → 仍 MISS
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好，我往前走", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.81, "forward": 0.30})],
            text="左转",
        )
        self.assertFalse(result.hit)
        self.assertIn("reverse_coverage_miss", result.reason)
        self.assertEqual(result.trace[0]["none_overridden"], True)

    def test_none_only_option_still_miss(self):
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.81})],
            text="向前走",
        )
        self.assertFalse(result.hit)  # 没有真实节点有概率 → 保持 MISS（安全）
        # 0035 文案：无高置信真实节点 → 保守 MISS
        self.assertIn("保守 MISS", result.reason)
        self.assertIn("无高置信节点", result.reason)

    def test_threshold_configurable(self):
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.81, "forward": 0.15})],
            text="向前走",
            config={"none_override_min_prob": 0.5},
        )
        self.assertFalse(result.hit)  # 阈值调低到 0.5 → 0.81 也算"确信不属于"
        self.assertIn("选择了逃生项", result.reason)

    def test_key_regression_paraphrase_now_hits(self):
        # 关键回归：「再往前走一次」曾被 __none__ 0.81 抢走判 MISS → 现在改选 motion → HIT
        build_override_tree(self.store)
        result = self.route(
            [escape_answer({"__none__": 0.81, "motion": 0.30}),
             laya_answer("forward", 0.9)],
            text="再往前走一次",
        )
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "motion/forward")
        self.assertEqual(result.trace[0]["none_overridden"], True)
        self.assertEqual(result.trace[0]["none_p1"], 0.81)

    def test_normal_choice_trace_has_no_override(self):
        build_override_tree(self.store)
        result = self.route([laya_answer("motion", 0.9), laya_answer("forward", 0.9)], text="向前走")
        self.assertTrue(result.hit)
        self.assertFalse(result.trace[0]["none_overridden"])
        self.assertIsNone(result.trace[0]["none_p1"])


# ---- 0035：改选落地地板 + 兜底描述含 keywords（根因修复） ----

class TestNoneFloor(StoreTestCase):
    def test_noise_real_node_still_miss(self):
        # 0035：最佳真实节点 p1=0.18 < 0.25 地板 → 是噪声，保守 MISS
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好，我往前走", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.81, "forward": 0.18})],
            text="向前走",
        )
        self.assertFalse(result.hit)
        self.assertIn("保守 MISS", result.reason)
        self.assertIn("无高置信节点", result.reason)

    def test_floor_configurable(self):
        self.store.create_index("forward", "forward", "向前走")
        self.store.create_memory("forward", "向前走", reply_text="好，我往前走", keywords="向前走")
        result = self.route(
            [escape_answer({"__none__": 0.81, "forward": 0.18})],
            text="向前走",
            config={"none_fallback_min_prob": 0.15},
        )
        self.assertTrue(result.hit)  # 地板调低到 0.15 → 0.18 落地


class TestFallbackKeywords(StoreTestCase):
    def test_fallback_includes_keywords_from_descendants(self):
        # movement 节点故意空描述 → 走兜底；criteria 的 key 是 label（"motion"）
        self.store.create_index("motion", "motion", "")
        self.store.create_index("motion/forward", "forward", "用户让机器人向前走时选这个")
        self.store.create_memory("motion/forward", "向前走", keywords="向前走,往前走,前进")
        self.route([laya_answer("motion", 0.9), laya_answer("forward", 0.9)], text="向前走")
        desc = self.fake.calls[0]["questions"]["bucket"]["criteria"]["motion"]
        self.assertIn("用户说法：向前走, 往前走, 前进", desc)  # 子孙记忆的 keywords 拼进来
        self.assertIn("涉及：forward", desc)

    def test_fallback_keywords_dedup_and_cap(self):
        self.store.create_index("top", "top", "")
        self.store.create_memory("top", "m1", keywords="向前走")
        self.store.create_memory("top", "m2", keywords="向前走,后退")
        long_keywords = ",".join(f"词{i}" for i in range(1, 14))  # 13 条
        self.store.create_memory("top", "m3", keywords=long_keywords)
        self.route([laya_answer("top", 0.9)], text="你好")
        desc = self.fake.calls[0]["questions"]["bucket"]["criteria"]["top"]
        self.assertIn("用户说法：向前走, 后退", desc)  # 去重、保持首见顺序
        # cap=12：向前走 + 后退 + 词1..词10，词11 及之后被截掉
        user_says = desc.split("用户说法：", 1)[1].split("）", 1)[0]
        self.assertEqual(len(user_says.split(", ")), 12)
        self.assertIn("词10", desc)
        self.assertNotIn("词11", desc)
        self.assertNotIn("词13", desc)                # 最多 12 条

    def test_fallback_keyword_truncated_to_12_chars(self):
        self.store.create_index("top", "top", "")
        self.store.create_memory("top", "m", keywords="这是一个超过十二个字的很长关键词啊")
        self.route([laya_answer("top", 0.9)], text="你好")
        desc = self.fake.calls[0]["questions"]["bucket"]["criteria"]["top"]
        self.assertIn("这是一个超过十二个字的很", desc)  # 前 12 字
        self.assertNotIn("长关键词啊", desc)             # 截断掉的部分

    def test_fallback_empty_keywords_still_works(self):
        self.store.create_index("top", "top", "")
        self.store.create_memory("top", "m1", reply_text="没有关键词的记忆")
        self.route([laya_answer("top", 0.9)], text="你好")
        desc = self.fake.calls[0]["questions"]["bucket"]["criteria"]["top"]
        self.assertNotIn("用户说法", desc)            # 空 keywords 不报错、不出该段
        self.assertIn("相关记忆：m1", desc)

    def test_fallback_with_keywords_does_not_write_store(self):
        # fixture 同上：movement 节点空描述、label 是 "motion"
        self.store.create_index("motion", "motion", "")
        self.store.create_index("motion/forward", "forward", "用户让机器人向前走时选这个")
        self.store.create_memory("motion/forward", "向前走", keywords="向前走,往前走,前进")
        self.route([laya_answer("motion", 0.9), laya_answer("forward", 0.9)], text="向前走")
        self.assertEqual(self.store.get_index("motion")["description"], "")  # 读时兜底不写库

    def test_root_cause_regression_paraphrase_hits_with_keyword_desc(self):
        # 关键回归（0035 根因）：root=motion 空描述、下有 forward、记忆 keywords 含
        # 向前走；Laya 在 motion 与 __none__ 之间选了 motion → 两层门后最终 HIT，
        # 且传给 Laya 的 criteria 里 motion 的描述含真实说法「向前走」。
        # 注：单真实候选层的门槛是 0.75（p_min 公式），故 motion 的 p1 用 0.85。
        self.store.create_index("motion", "motion", "")
        self.store.create_index("motion/forward", "forward", "用户让机器人向前走时选这个")
        self.store.create_memory("motion/forward", "向前走", keywords="向前走,往前走,前进")
        result = self.route(
            [laya_answer("motion", 0.85, probabilities={"motion": 0.85, "__none__": 0.15}),
             laya_answer("forward", 0.9)],
            text="再往前走一次",
        )
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "motion/forward")
        criteria = self.fake.calls[0]["questions"]["bucket"]["criteria"]
        self.assertIn("向前走", criteria["motion"])  # 传给 Laya 的描述含真实说法


# ---- 0036：单候选（n=2）相对逃生项占优 ----

def build_single_child_tree(store: MemoryStore) -> None:
    store.create_index("motion", "motion", "移动指令")
    store.create_index("motion/forward", "forward", "用户让机器人向前走时选这个")
    store.create_memory("motion/forward", "向前走", reply_text="好，我往前走",
                        keywords="向前走,往前走,前进")


class TestTwoWayGate(StoreTestCase):
    def test_pass_when_relative_dominant(self):
        # p1=0.60 ≥ 0.55 且 0.60 ≥ 1.2×0.40=0.48 → 通过
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.60, probabilities={"motion": 0.60, "__none__": 0.40}),
             laya_answer("forward", 0.60, probabilities={"forward": 0.60, "__none__": 0.40})],
            text="向前走",
        )
        self.assertTrue(result.hit)
        self.assertEqual(result.path, "motion/forward")
        self.assertTrue(result.trace[0]["two_way"])
        self.assertEqual(result.trace[0]["p_none"], 0.40)

    def test_fail_below_absolute_floor(self):
        # p1=0.50 < 0.55 → 不通过
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.50, probabilities={"motion": 0.50, "__none__": 0.45})],
            text="向前走",
        )
        self.assertFalse(result.hit)
        self.assertIn("相对逃生项占优不足", result.reason)

    def test_fail_relative_dominance_insufficient(self):
        # p1=0.60 ≥ 0.55 但 0.60 < 1.2×0.55=0.66 → 相对占优不足
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.60, probabilities={"motion": 0.60, "__none__": 0.55})],
            text="向前走",
        )
        self.assertFalse(result.hit)
        self.assertIn("相对逃生项占优不足", result.reason)

    def test_no_escape_prob_only_absolute_floor(self):
        # 逃生项取不到概率 → 相对项按 0，只看 0.55 绝对门槛（树两层，脚本补足）
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.60), laya_answer("forward", 0.60)],
            text="向前走",
        )
        self.assertTrue(result.hit)
        self.assertIsNone(result.trace[0]["p_none"])

    def test_thresholds_configurable(self):
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.60, probabilities={"motion": 0.60, "__none__": 0.40})],
            text="向前走",
            config={"two_way_min_prob": 0.9},
        )
        self.assertFalse(result.hit)  # 绝对门槛调高 → 同样输入不通过

    def test_multi_candidate_unaffected(self):
        # n>2 维持 p_min + 差距检查逻辑，two_way 不触发。
        # 注意树有两层：第 1 层 root→top 是单候选（n=2，two_way），第 2 层 top→a/b/c
        # 才是 3 个真实候选（n=4，走原 p_min + margin 逻辑）。
        self.store.create_index("top", "top", "顶层")
        self.store.create_index("top/a", "a", "A 类")
        self.store.create_index("top/b", "b", "B 类")
        self.store.create_index("top/c", "c", "C 类")
        self.store.create_memory("top/a", "A 记忆", reply_text="好")
        result = self.route(
            [laya_answer("top", 0.9, probabilities={"top": 0.9, "__none__": 0.1}),
             laya_answer("a", 0.40, probabilities={"a": 0.40, "b": 0.35, "c": 0.25})],
            text="A 记忆",
        )
        self.assertFalse(result.hit)  # 0.40 ≥ 0.375 过 floor，但 0.40 < 1.5×0.35 差距不足
        self.assertIn("差距不够", result.reason)
        self.assertTrue(result.trace[0]["two_way"])    # 第 1 层单候选 n=2
        self.assertFalse(result.trace[1]["two_way"])   # 第 2 层 3 真实候选 n=4 → 原逻辑

    def test_trace_has_two_way_and_p_none(self):
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.63, probabilities={"motion": 0.63, "__none__": 0.30}),
             laya_answer("forward", 0.63, probabilities={"forward": 0.63, "__none__": 0.30})],
            text="向前走",
        )
        self.assertIn("two_way", result.trace[0])
        self.assertIn("p_none", result.trace[0])
        self.assertEqual(result.trace[0]["p_none"], 0.30)

    def test_key_regression_forward_hit_at_063(self):
        # 关键回归：1 真实候选 + 逃生项，p1=0.63 / p_none=0.30，输入「向前走」→ HIT
        build_single_child_tree(self.store)
        result = self.route(
            [laya_answer("motion", 0.63, probabilities={"motion": 0.63, "__none__": 0.30}),
             laya_answer("forward", 0.63, probabilities={"forward": 0.63, "__none__": 0.30})],
            text="向前走",
        )
        self.assertTrue(result.hit)  # 0.63 ≥ 0.55 且 0.63 ≥ 0.36（修复前被 0.75 拦死）
        self.assertEqual(result.path, "motion/forward")


# ---- 0039 B：语义初筛召回（shortlist_memories） ----

class TestShortlistRecall(StoreTestCase):
    def seed_two_memories(self) -> None:
        self.store.ensure_path("motion", description="移动指令")
        self.store.ensure_path("motion/forward", description="向前走")
        self.store.create_memory("motion/forward", "向前走", reply_text="好，我往前走",
                                 keywords="向前走,往前走,前进")
        self.store.ensure_path("greeting", description="打招呼")
        self.store.create_memory("greeting", "问好", reply_text="你好呀")

    def test_similar_ranks_above_unrelated_with_dice_fallback(self):
        # /embed 不可用（连接拒绝）→ 自动退回 2-gram Dice，仍能排序：
        # m1 与输入同文（dice 1.0），m2 共享「往前」一个 2-gram（dice 0.5）
        self.store.ensure_path("motion", description="移动指令")
        self.store.create_memory("motion", "往前走", reply_text="往前走", keywords="往前走")
        self.store.ensure_path("play", description="玩耍")
        self.store.create_memory("play", "往前跳", reply_text="往前跳", keywords="往前跳")
        client = LayaClient(base_url="http://127.0.0.1:1")
        result = client.shortlist_memories("往前走", self.store)
        self.assertGreaterEqual(len(result), 2)  # 两条都过 min_score=0.45
        self.assertEqual(result[0]["memory"]["title"], "往前走")
        self.assertEqual(result[1]["memory"]["title"], "往前跳")
        self.assertGreater(result[0]["score"], result[1]["score"])

    def test_embed_available_uses_cosine(self):
        self.seed_two_memories()
        client = LayaClient(base_url="http://127.0.0.1:1")

        # 0039 修复：候选顺序由 index_path 决定（greeting 排在 motion 前），
        # 不能再假设第 2 个向量一定是「向前走」。改为**按文本内容**给向量，与顺序无关。
        def fake_request(path, payload=None, **kwargs):
            vectors = []
            for value in list((payload or {}).get("texts") or []):
                if "问好" in value or "你好" in value:
                    vectors.append([0.0, 1.0])       # 与输入正交
                else:
                    vectors.append([1.0, 0.0])       # 向前走 / 往前走：与输入同向
            return {"ok": True, "dim": 2, "vectors": vectors}

        with mock.patch.object(client, "_request", side_effect=fake_request):
            result = client.shortlist_memories("往前走", self.store)
        self.assertTrue(result)
        self.assertEqual(result[0]["memory"]["title"], "向前走")
        self.assertGreaterEqual(result[0]["score"], 0.86)  # 余弦 ~0.998
        self.assertTrue(all(item["memory"]["title"] != "问好" for item in result))

    def test_min_score_filter(self):
        self.seed_two_memories()
        client = LayaClient(base_url="http://127.0.0.1:1")
        result = client.shortlist_memories("完全无关的话题", self.store, min_score=0.9)
        self.assertEqual(result, [])  # 都低于 0.9

    def test_k_truncates(self):
        self.store.ensure_path("fruit", description="水果")
        for name in ("苹果", "苹果汁", "苹果树"):
            self.store.create_memory("fruit", name, reply_text=name, keywords=name)
        client = LayaClient(base_url="http://127.0.0.1:1")
        result = client.shortlist_memories("苹果", self.store, k=2)
        self.assertLessEqual(len(result), 2)  # k 截断（三条都在 0.45 以上）

    def test_empty_store_returns_empty(self):
        client = LayaClient(base_url="http://127.0.0.1:1")
        self.assertEqual(client.shortlist_memories("苹果", self.store), [])

    def test_store_error_returns_empty_not_raise(self):
        self.store.ensure_path("greeting", description="打招呼")
        self.store.create_memory("greeting", "问好", reply_text="你好呀")
        client = LayaClient(base_url="http://127.0.0.1:1")
        with mock.patch.object(self.store, "find_memories", side_effect=RuntimeError("boom")):
            self.assertEqual(client.shortlist_memories("你好", self.store), [])  # 不抛


if __name__ == "__main__":
    unittest.main()


class TestPartMismatchGuard(unittest.TestCase):
    """0039b：部位互斥按**动作实际驱动的关节**判，而不是看关键词里有没有那个字。

    回归场景（实测）：agent 把「抬头」也写进了抬手记忆的 keywords，旧逻辑下
    「把头抬起来」命中了关键词子串、互斥组又因为记忆里含"头"字而放行，
    两层守卫同时失效 → 机器人抬手而不是抬头。
    """

    ARM_ACTION = {
        "name": "both_arms_raise", "label": "抬起双手", "duration_ms": 900,
        "keyframes": [
            {"t": 0, "joints": {"left_arm_lift": 90, "right_arm_lift": 90}},
            {"t": 900, "joints": {"left_arm_lift": 150, "right_arm_lift": 150}},
        ],
    }
    HEAD_ACTION = {
        "name": "head_up", "label": "抬头", "duration_ms": 800,
        "keyframes": [
            {"t": 0, "joints": {"head_lift": 90}},
            {"t": 800, "joints": {"head_lift": 145}},
        ],
    }
    ARM_MEMORY = {
        "title": "抬抬手",
        "keywords": "抬手,举手,抬手臂,抬胳膊,抬头,举起手来",  # 故意含「抬头」
        "reply_text": "好，我把手抬起来",
        "action": ARM_ACTION,
    }
    HEAD_MEMORY = {
        "title": "把头抬起来",
        "keywords": "抬头,仰头,抬起头,把头抬起来",
        "reply_text": "好，我把头抬起来",
        "action": HEAD_ACTION,
    }

    def test_head_request_rejected_by_arm_memory(self):
        passed, reason = judge_hit("把头抬起来", self.ARM_MEMORY)
        self.assertFalse(passed)
        self.assertEqual(reason, "part_mismatch_head")

    def test_head_request_passes_head_memory(self):
        passed, reason = judge_hit("把头抬起来", self.HEAD_MEMORY)
        self.assertTrue(passed)
        self.assertEqual(reason, "keyword_substring")

    def test_arm_request_rejected_by_head_memory(self):
        passed, reason = judge_hit("抬抬手", self.HEAD_MEMORY)
        self.assertFalse(passed)
        self.assertEqual(reason, "part_mismatch_arm")

    def test_arm_request_passes_arm_memory(self):
        passed, reason = judge_hit("抬抬手", self.ARM_MEMORY)
        self.assertTrue(passed)
        self.assertEqual(reason, "keyword_substring")

    def test_wave_drives_both_parts_so_head_request_allowed(self):
        wave = {"name": "wave", "keyframes": [{"t": 0, "joints": {"right_arm_lift": 90, "head_lift": 45}}]}
        memory = {"title": "挥挥手", "keywords": "挥手,招手", "reply_text": "好", "action": wave}
        passed, reason = judge_hit("把头抬起来", memory)
        # 挥手同时驱动头与手臂 → **部位守卫不该触发**（reason 不能是 part_mismatch_*）。
        # 注意：这条记忆仍可能被更早的互斥组以"方向/部位不符"拦下，那是另一条正确规则，
        # 所以这里只断言「不是部位否决」，不断言最终放行。
        self.assertNotIn(reason, ("part_mismatch_head", "part_mismatch_arm"))

    def test_action_as_json_string_is_parsed(self):
        memory = dict(self.ARM_MEMORY)
        memory["action"] = json.dumps(self.ARM_ACTION, ensure_ascii=False)
        passed, reason = judge_hit("把头抬起来", memory)
        self.assertFalse(passed)
        self.assertEqual(reason, "part_mismatch_head")

    def test_unknown_action_structure_does_not_reject(self):
        memory = dict(self.ARM_MEMORY)
        memory["action"] = {"name": "mystery"}
        passed, _ = judge_hit("把头抬起来", memory)
        self.assertTrue(passed)  # 认不出关节就不做部位否决，避免误伤

    def test_memory_without_action_unaffected(self):
        memory = {"title": "抬抬手", "keywords": "抬手,举手", "reply_text": "好"}
        passed, _ = judge_hit("抬抬手", memory)
        self.assertTrue(passed)
