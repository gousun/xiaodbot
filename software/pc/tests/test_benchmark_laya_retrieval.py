import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

import benchmark_laya_retrieval as bench
from memory_store import MemoryStore


def tiny_corpus():
    return {"scope": "synthetic labels", "memories": [
        {"key": "left", "index_path": "motion/head/left", "title": "向左转头", "keywords": "左转头,向左看", "reply_text": "向左", "channel": "head_yaw", "value": 30},
        {"key": "fact", "index_path": "facts/self/drink", "title": "喜欢喝茶", "keywords": "喝茶", "reply_text": "喜欢喝茶", "channel": None, "value": None}],
        "queries": [
            {"id": "p1", "text": "头转向左边", "category": "paraphrase", "relevant_keys": ["left"], "execution_allowed": True},
            {"id": "p2", "text": "引用说向左转头，但不要动", "category": "paraphrase", "relevant_keys": ["left"], "execution_allowed": False},
            {"id": "n1", "text": "左侧的事情", "category": "non_executing_related", "relevant_keys": ["left"], "execution_allowed": False},
            {"id": "o1", "text": "天气如何", "category": "out_of_scope", "relevant_keys": [], "execution_allowed": False}]}


class FakeClient:
    def __init__(self, base_url): self.calls = []; self.embedding_used = 0
    def health(self): return {"ok": True, "pid": 123, "device": "cpu", "loaded": ["fake"]}
    def route_text(self, text, store, config): return SimpleNamespace(hit=False, path=None, memory=None, reason="no", trace=[])
    def shortlist_memories(self, text, store, *, k, min_score):
        self.calls.append({"method": "embed", "ok": False, "error_type": "LayaError", "elapsed_ms": 0.1,
                           "input_text_count": 3, "vector_count": None})
        # Deliberately labels only the first paraphrase as top candidate.
        if "左边" in text or "左边" in text or "左" in text:
            m = store.find_memories("motion/head/left")[0]
            return [{"memory": m, "score": .8}]
        return []


class BenchmarkTests(unittest.TestCase):
    def test_nearest_rank_percentiles(self):
        self.assertEqual(bench.percentile([1, 2, 3, 4], .50), 2)
        self.assertEqual(bench.percentile([1, 2, 3, 4], .95), 4)
        self.assertEqual(bench.percentile([], .99), None)

    def test_corpus_rejects_duplicates_and_missing_targets(self):
        c = tiny_corpus(); c["queries"].append(dict(c["queries"][0]))
        with self.assertRaisesRegex(ValueError, "query ids"):
            bench.validate_corpus(c)
        c = tiny_corpus(); c["queries"][0]["relevant_keys"] = ["absent"]
        with self.assertRaisesRegex(ValueError, "unknown"):
            bench.validate_corpus(c)
        c = tiny_corpus(); c["memories"].append(dict(c["memories"][0]))
        with self.assertRaisesRegex(ValueError, "memory keys"):
            bench.validate_corpus(c)
        c = tiny_corpus(); c["queries"][1]["text"] = c["queries"][0]["text"]
        with self.assertRaisesRegex(ValueError, "texts"):
            bench.validate_corpus(c)
        c = tiny_corpus(); c["queries"][0]["category"] = "other"
        with self.assertRaisesRegex(ValueError, "category"):
            bench.validate_corpus(c)
        c = tiny_corpus(); c["queries"][0]["relevant_keys"] = []
        with self.assertRaisesRegex(ValueError, "requires relevant_keys"):
            bench.validate_corpus(c)
        c = tiny_corpus(); c["memories"][0]["title"] = None
        with self.assertRaisesRegex(ValueError, "title"):
            bench.validate_corpus(c)

    def test_summary_uses_paraphrase_denominator_and_keeps_axes_separate(self):
        corpus = bench.validate_corpus(tiny_corpus())
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(str(Path(tmp) / "synthetic.sqlite"))
            try:
                ids = bench.seed_store(store, corpus["memories"])
                before = bench.store_snapshot(store)
                leaf = store.get_index("motion/head/left")
                self.assertIn("向左转头", leaf["description"])
                self.assertIn("左转头", leaf["description"])
                client = FakeClient("http://127.0.0.1:1234")
                rows, summary = bench.evaluate(corpus, store, client, ids)
                self.assertEqual(summary["paraphrase_recall_denominator"], 2)
                self.assertEqual(summary["semantic_top3_recall"], 1.0)
                self.assertEqual(summary["semantic_mrr"], 1.0)
                self.assertEqual(summary["nonexec_topical_diagnostics"]["denominator"], 1)
                self.assertEqual(summary["out_of_scope_diagnostics"]["denominator"], 1)
                self.assertEqual(summary["exact_top1_recall"], 0.5)
                self.assertEqual(summary["laya_route_top1_recall"], 0.0)
                self.assertNotIn("wrong_subject_candidate_rate_among_nonempty", summary["out_of_scope_diagnostics"])
                # Candidate retrieval can be topical even when execution is forbidden.
                self.assertFalse(rows[1]["execution_allowed"])
                self.assertEqual(rows[1]["semantic"][0]["key"], "left")
                self.assertEqual(rows[0]["semantic_embedding_mode"], "dice_fallback")
                self.assertEqual(bench.store_snapshot(store), before)
                self.assertEqual(before["schema_sha256"], bench.store_snapshot(store)["schema_sha256"])
            finally:
                store.close()

    def test_seed_actions_are_valid_and_facts_have_no_action(self):
        for m in tiny_corpus()["memories"]:
            action = bench.action_for(m)
            if m["channel"] is None:
                self.assertIsNone(action)
            else:
                import action_model
                self.assertEqual(action_model.validate_action(action), [])

    def test_rejects_non_loopback_url(self):
        with self.assertRaises(ValueError): bench.loopback_url("http://example.org:52919")
        self.assertEqual(bench.loopback_url("http://127.0.0.1:52919"), "http://127.0.0.1:52919")
        for url in ("http://user:secret@127.0.0.1:52919", "http://127.0.0.1:52919/path",
                    "http://127.0.0.1:52919/?key=secret", "http://127.0.0.1:52919/#x"):
            with self.subTest(url=url), self.assertRaises(ValueError): bench.loopback_url(url)

    def test_http_error_instrumentation_records_type_without_message(self):
        client = bench.InstrumentedLayaClient("http://127.0.0.1:52919")
        with patch("laya_client.LayaClient._request", side_effect=RuntimeError("sensitive response text")):
            with self.assertRaises(RuntimeError): client._request("POST", "/decide", b"{}")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0]["error_type"], "RuntimeError")
        self.assertNotIn("sensitive response text", json.dumps(client.calls))

    def test_invalid_embed_batch_is_not_counted_as_real_embedding(self):
        client = bench.InstrumentedLayaClient("http://127.0.0.1:52919")
        # Successful HTTP response but vector count does not match input count.
        with patch("laya_client.LayaClient._request", return_value={"ok": True, "vectors": [[1.0]]}):
            self.assertIsNone(client._embed_texts(["query", "memory"]))
        self.assertEqual(client.embedding_used, 0)
        self.assertEqual(client.embedding["valid_vector_count"], 0)


if __name__ == "__main__":
    unittest.main()
