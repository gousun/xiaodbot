import json
import os
import tempfile
import unittest
from unittest import mock

import pipeline as pipeline_module
import run_robot
from laya_client_config import laya_client_flag_kwargs
from memory_store import MemoryStore


class TestLayaClientConfig(unittest.TestCase):
    def test_missing_flags_preserve_cache_default_and_keep_ranking_opt_in(self):
        self.assertEqual(laya_client_flag_kwargs(None), {
            "embedding_cache_enabled": True,
            "candidate_ranking_enabled": False,
        })
        self.assertEqual(laya_client_flag_kwargs({}), {
            "embedding_cache_enabled": True,
            "candidate_ranking_enabled": False,
        })

    def test_only_json_true_enables_either_flag(self):
        for invalid in ("true", "false", 1, 0, None):
            with self.subTest(value=invalid):
                self.assertEqual(laya_client_flag_kwargs({
                    "embedding_cache_enabled": invalid,
                    "candidate_ranking_enabled": invalid,
                }), {
                    "embedding_cache_enabled": False,
                    "candidate_ranking_enabled": False,
                })
        self.assertEqual(laya_client_flag_kwargs({
            "embedding_cache_enabled": True,
            "candidate_ranking_enabled": True,
        }), {
            "embedding_cache_enabled": True,
            "candidate_ranking_enabled": True,
        })

    def test_main_build_context_passes_only_routing_flags(self):
        captured = {}

        class FakeLayaClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        with tempfile.TemporaryDirectory() as tempdir:
            store = MemoryStore(os.path.join(tempdir, "memory.sqlite3"))
            cfg = {
                "memory": {"db_path": store.db_path},
                "laya": {
                    "base_url": "http://127.0.0.1:7861",
                    "timeout": 7,
                    "embedding_cache_enabled": False,
                    "candidate_ranking_enabled": True,
                },
            }
            with mock.patch.object(run_robot, "LayaClient", FakeLayaClient):
                ctx = run_robot.build_context(cfg, store=store, reply=object(), agent=object())
            self.assertEqual(captured, {
                "base_url": "http://127.0.0.1:7861",
                "timeout": 7.0,
                "embedding_cache_enabled": False,
                "candidate_ranking_enabled": True,
            })
            self.assertIs(ctx["laya"].__class__, FakeLayaClient)
            store.close()

    def test_lazy_pipeline_client_uses_same_strict_flags(self):
        captured = {}

        class FakeLayaClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        pipeline = object.__new__(pipeline_module.ProcessingPipeline)
        pipeline._laya = None
        pipeline._config = {"laya": {
            "base_url": "http://127.0.0.1:8123",
            "timeout": 4,
            "embedding_cache_enabled": "false",
            "candidate_ranking_enabled": True,
        }}
        with mock.patch.object(pipeline_module, "LayaClient", FakeLayaClient):
            client = pipeline._ensure_laya()
        self.assertIs(client.__class__, FakeLayaClient)
        self.assertEqual(captured, {
            "base_url": "http://127.0.0.1:8123",
            "timeout": 4.0,
            "embedding_cache_enabled": False,
            "candidate_ranking_enabled": True,
        })

    def test_example_config_places_flags_under_laya_and_preserves_guards(self):
        config_path = os.path.join(os.path.dirname(__file__), "..", "config.example.json")
        with open(config_path, encoding="utf-8") as handle:
            example = json.load(handle)
        laya = example["laya"]
        self.assertIs(laya["embedding_cache_enabled"], True)
        self.assertIs(laya["candidate_ranking_enabled"], False)
        memory_cfg = example["memory"]
        self.assertEqual(memory_cfg["semantic_hit_score"], 1.01)
        self.assertIs(laya["use_preroute"], False)


if __name__ == "__main__":
    unittest.main()
