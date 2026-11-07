import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from laya_client import LayaClient
from vector_embedding_cache import EmbeddingVectorCache, GLOBAL_EMBEDDING_CACHE


class TestEmbeddingVectorCache(unittest.TestCase):
    def test_cache_limits_require_strict_positive_integers(self):
        for value in (True, 2.5, math.nan, 0, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                EmbeddingVectorCache(max_entries=value)
        for value in (False, 2.5, math.nan, 0, -1):
            with self.subTest(max_floats=value), self.assertRaises(ValueError):
                EmbeddingVectorCache(max_floats=value)

    def test_lru_is_bounded_and_namespaced_by_full_text_hash(self):
        cache = EmbeddingVectorCache(max_entries=2, max_floats=4)
        cache.put_many("service-a", [("text", (1.0, 0.0)), ("other", (0.0, 1.0))])
        self.assertEqual(cache.get("service-a", "text"), (1.0, 0.0))
        cache.put_many("service-a", [("third", (1.0, 1.0))])
        self.assertIsNone(cache.get("service-a", "other"))
        self.assertEqual(cache.get("service-b", "text"), None)
        self.assertEqual(cache.stats()["size"], 2)
        self.assertEqual(cache.stats()["evictions"], 1)
        self.assertLessEqual(cache.stats()["float_count"], 4)

    def test_dimension_metadata_is_removed_with_evicted_namespace(self):
        cache = EmbeddingVectorCache(max_entries=2, max_floats=8)
        for namespace in ("service-1", "service-2", "service-3"):
            cache.put_many(namespace, [(namespace, (1.0, 0.0))])
        self.assertIsNone(cache.dimension("service-1"))
        self.assertLessEqual(len(cache._dimensions), cache.max_entries)
        self.assertEqual(cache.stats()["size"], 2)

    def test_concurrent_reads_and_writes_remain_bounded(self):
        cache = EmbeddingVectorCache(max_entries=32, max_floats=64)

        def write(index):
            cache.put_many("shared", [(f"text-{index}", (1.0, 0.0))])
            return cache.get("shared", f"text-{index}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(write, range(200)))
        self.assertTrue(all(vector == (1.0, 0.0) for vector in results))
        self.assertLessEqual(cache.stats()["size"], 32)
        self.assertLessEqual(cache.stats()["float_count"], 64)

    def test_concurrent_namespace_clear_and_put_get_are_safe(self):
        cache = EmbeddingVectorCache(max_entries=32, max_floats=64)

        def race(index):
            namespace = f"service-{index % 4}"
            cache.put_many(namespace, [(f"text-{index}", (1.0, 0.0))])
            cache.get(namespace, f"text-{index}")
            if index % 3 == 0:
                cache.clear_namespace(namespace)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(race, range(300)))
        self.assertLessEqual(cache.stats()["size"], 32)
        self.assertLessEqual(cache.stats()["float_count"], 64)
        self.assertLessEqual(len(cache._dimensions), cache.max_entries)

    def test_shortlist_reuses_valid_candidate_vectors_and_query_is_reencoded(self):
        url = "http://cache-contract.invalid"
        GLOBAL_EMBEDDING_CACHE.clear_namespace(f"{url}|laya-embed-v1")
        client = LayaClient(base_url=url)
        calls = []
        client.health = lambda: {"embed_ready": True, "pid": 100, "device": "cpu", "loaded": ["model"]}

        def embed(texts):
            calls.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

        with mock.patch.object(client, "_embed_texts", side_effect=embed):
            first = client._embed_texts_with_cache("q1", ["memory raw"])
            second = client._embed_texts_with_cache("q2", ["memory raw"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ["q1", "memory raw"])
        self.assertEqual(calls[1], ["q2"])
        self.assertEqual(first[1], second[1])

    def test_pid_restart_invalidates_old_namespace(self):
        url = "http://restart-cache.invalid"
        client = LayaClient(base_url=url)
        process = [100]
        client.health = lambda: {"embed_ready": True, "pid": process[0], "device": "cpu", "loaded": ["model"]}
        calls = []

        def embed(texts):
            calls.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

        with mock.patch.object(client, "_embed_texts", side_effect=embed):
            client._embed_texts_with_cache("q1", ["same candidate"])
            process[0] = 101
            client._embed_texts_with_cache("q2", ["same candidate"])
        self.assertEqual(calls, [["q1", "same candidate"], ["q2", "same candidate"]])

    def test_restart_between_health_and_embed_discards_mixed_batch(self):
        url = "http://mid-request-restart.invalid"
        client = LayaClient(base_url=url)
        process_sequence = iter((100, 100, 100, 101))
        client.health = lambda: {
            "embed_ready": True, "pid": next(process_sequence),
            "device": "cpu", "loaded": ["model"],
        }
        calls = []

        def embed(texts):
            calls.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

        with mock.patch.object(client, "_embed_texts", side_effect=embed):
            client._embed_texts_with_cache("q1", ["same candidate"])
            # The old cache hit is followed by an embed served by a new PID.
            result = client._embed_texts_with_cache("q2", ["same candidate"])
        self.assertIsNone(result)
        self.assertEqual(calls, [["q1", "same candidate"], ["q2"]])

    def test_invalid_vectors_are_rejected_and_never_cached(self):
        client = LayaClient(base_url="http://invalid-vectors.invalid")
        for vector in ([0.0, 0.0], [1.0, math.nan], [1.0, math.inf]):
            with mock.patch.object(client, "_request", return_value={"vectors": [vector]}):
                self.assertIsNone(client._embed_texts(["x"]))

    def test_failed_miss_keeps_fallback_available_and_does_not_cache(self):
        url = "http://failed-cache.invalid"
        namespace = f"{url}|laya-embed-v1"
        GLOBAL_EMBEDDING_CACHE.clear_namespace(namespace)
        client = LayaClient(base_url=url)
        client.health = lambda: {"embed_ready": True, "pid": 200, "device": "cpu", "loaded": []}
        with mock.patch.object(client, "_embed_texts", return_value=None):
            self.assertIsNone(client._embed_texts_with_cache("query", ["candidate"]))
        self.assertIsNone(GLOBAL_EMBEDDING_CACHE.get(namespace, "candidate"))

    def test_cache_can_be_disabled_for_baseline_comparison(self):
        client = LayaClient(base_url="http://disabled-cache.invalid", embedding_cache_enabled=False)
        with mock.patch.object(client, "_embed_texts", return_value=[[1.0], [1.0]]) as embed:
            client._embed_texts_with_cache("query", ["candidate"])
        embed.assert_called_once_with(["query", "candidate"])

    def test_invalid_cache_flag_selects_legacy_path(self):
        for value in ("false", 1, None):
            client = LayaClient(base_url=f"http://invalid-flag-{value}.invalid", embedding_cache_enabled=value)
            self.assertFalse(client.embedding_cache_enabled)
            client.health = mock.Mock(side_effect=AssertionError("legacy path must skip health"))
            with mock.patch.object(client, "_embed_texts", return_value=[[1.0], [1.0]]) as embed:
                client._embed_texts_with_cache("query", ["candidate"])
            embed.assert_called_once_with(["query", "candidate"])

    def test_hybrid_candidate_ranking_is_explicitly_opt_in_and_preserves_score(self):
        class Store:
            def all_paths(self):
                return ["p"]

            def find_memories(self, path):
                return [
                    {"id": 1, "title": "完全不同", "keywords": "完全不同", "reply_text": ""},
                    {"id": 2, "title": "往前走", "keywords": "往前走", "reply_text": ""},
                ]

        client = LayaClient(base_url="http://ranking-opt-in.invalid")
        client._embed_texts_with_cache = lambda _query, _texts: [
            [1.0, 0.0], [0.8, 0.6], [0.6, 0.8]
        ]
        baseline = client.shortlist_memories("往前走", Store(), k=1, min_score=0.0)
        self.assertFalse(any("ranking_score" in item for item in baseline))
        self.assertEqual(baseline[0]["memory"]["id"], 1)
        client.candidate_ranking_enabled = True
        ranked = client.shortlist_memories("往前走", Store(), k=1, min_score=0.0)
        self.assertTrue(all("ranking_score" in item for item in ranked))
        self.assertEqual(ranked[0]["memory"]["id"], 2)
        self.assertAlmostEqual(ranked[0]["score"], 0.6)

    def test_health_failure_bypasses_cache_and_preserves_batch_call(self):
        client = LayaClient(base_url="http://health-down.invalid")
        client.health = mock.Mock(side_effect=RuntimeError("offline"))
        with mock.patch.object(client, "_embed_texts", return_value=[[1.0], [1.0]]) as embed:
            client._embed_texts_with_cache("query", ["candidate"])
        embed.assert_called_once_with(["query", "candidate"])

    def test_malformed_health_bypasses_cache(self):
        client = LayaClient(base_url="http://malformed-health.invalid")
        client.health = lambda: {"embed_ready": True, "pid": "unknown"}
        with mock.patch.object(client, "_embed_texts", return_value=[[1.0], [1.0]]) as embed:
            client._embed_texts_with_cache("query", ["candidate"])
        embed.assert_called_once_with(["query", "candidate"])


if __name__ == "__main__":
    unittest.main()
