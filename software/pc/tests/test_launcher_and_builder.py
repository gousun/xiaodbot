"""R12: launcher behaviour (reuse/refuse/cleanup/env) and the final builder."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import one_click  # noqa: E402
import run_agent  # noqa: E402


class FakeChild:
    def __init__(self) -> None:
        self.terminated = 0
        self.killed = 0
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.returncode = 0

    def kill(self):
        self.killed += 1
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def spec(name="model", port=8081, alias="xiaod-action"):
    return one_click.ServiceSpec(name=name, argv=("python", "-c", "pass"),
                                 port=port, expect_alias=alias)


class LauncherTests(unittest.TestCase):
    def test_healthy_alias_is_reused_not_restarted(self) -> None:
        calls = []

        def probe(host, port, path):
            return {"data": [{"id": "xiaod-action"}]}

        launcher = one_click.Launcher(probe=probe,
                                      popen=lambda *a, **k: calls.append(a) or FakeChild())
        result = launcher.start([spec()])
        self.assertTrue(result["ok"])
        self.assertEqual(result["reused"], ["model"])
        self.assertEqual(calls, [], "a healthy model must not be spawned")

    def test_unknown_occupant_is_refused_not_killed(self) -> None:
        def probe(host, port, path):
            return {"data": [{"id": "other-model"}]}

        pops = []
        launcher = one_click.Launcher(probe=probe,
                                      popen=lambda *a, **k: pops.append(a) or FakeChild())
        result = launcher.start([spec()])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "port_conflict")
        self.assertEqual(pops, [])
        self.assertEqual(launcher.check([spec()])["services"][0]["state"],
                         "unknown_occupant")

    def test_partial_spawn_failure_cleans_up_started_children(self) -> None:
        children = []
        state = {"probe_calls": 0}

        def probe(host, port, path):
            return None                      # both ports look free

        def popen(argv, **kwargs):
            child = FakeChild()
            children.append(child)
            if len(children) == 2:
                raise OSError("spawn failed")
            return child

        launcher = one_click.Launcher(probe=probe, popen=popen)
        result = launcher.start([spec("a", 9001), spec("b", 9002)])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "spawn_failed")
        self.assertEqual(children[0].terminated, 1,
                         "already-started children are stopped on failure")

    def test_stop_touches_only_owned_children(self) -> None:
        child = FakeChild()
        started = {"value": False}

        def probe(host, port, path):
            if port == 8081:
                return {"data": [{"id": "xiaod-action"}]}
            return {"status": "ok"} if started["value"] else None

        def popen(argv, **kwargs):
            started["value"] = True
            return child

        launcher = one_click.Launcher(probe=probe, popen=popen,
                                      ready_timeout_s=1.0)
        result = launcher.start([spec("model", 8081), spec("service", 9003,
                                                           alias=None)])
        self.assertTrue(result["ok"], result)
        stopped = launcher.stop()
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["stopped"], ["service"])
        self.assertEqual(stopped["reused_survive"], True)
        self.assertEqual(child.terminated, 1)

    def test_dry_run_never_spawns(self) -> None:
        pops = []

        def probe(host, port, path):
            return None

        launcher = one_click.Launcher(probe=probe,
                                      popen=lambda *a, **k: pops.append(a) or FakeChild())
        result = launcher.start([spec("a", 9004)], dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["would_start"], ["a"])
        self.assertEqual(pops, [])

    def test_env_allowlist_strips_cloud_credentials(self) -> None:
        os.environ["CLOUDFLARE_API_TOKEN"] = "should-not-leak"
        try:
            env = one_click.sanitized_env({"EXTRA": "1",
                                           "CLOUDFLARE_ACCOUNT_ID": "leak"})
        finally:
            os.environ.pop("CLOUDFLARE_API_TOKEN", None)
        self.assertNotIn("CLOUDFLARE_API_TOKEN", env)
        self.assertNotIn("CLOUDFLARE_ACCOUNT_ID", env)
        self.assertEqual(env.get("EXTRA"), "1")


class BackupTests(unittest.TestCase):
    def test_backup_copies_rows_and_never_touches_the_source(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            db = tmp / "memory.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE memory (id INTEGER PRIMARY KEY, text TEXT)")
            conn.executemany("INSERT INTO memory (text) VALUES (?)",
                             [("a",), ("b",), ("c",)])
            conn.commit()
            conn.close()
            result = one_click.backup_sqlite(db, tmp / "backups")
            self.assertTrue(result.ok, result.error)
            self.assertTrue(Path(result.backup_path).is_file())
            self.assertEqual(result.source_rows["memory"], 3)
            self.assertEqual(result.backup_rows["memory"], 3)
            self.assertTrue(result.schema_match)
            self.assertEqual(one_click.backup_sqlite(tmp / "missing.sqlite3",
                                                     tmp / "backups").ok, False)


class BuilderTests(unittest.TestCase):
    def test_builder_wires_runtime_into_the_pipeline(self) -> None:
        class Pipeline:
            def __init__(self) -> None:
                self.hooks = None
                self.epoch_provider = None

            def bind_context_hooks(self, *, presence=None, retrieval=None):
                self.hooks = (presence, retrieval)

            def bind_session_epoch_provider(self, provider):
                self.epoch_provider = provider

        pipeline = Pipeline()
        host = run_agent.build_agent_host(pipeline=pipeline, enable_face=False,
                                          enable_memory=False)
        self.assertIsNotNone(host["runtime"])
        self.assertEqual(host["features"], {"face": False, "memory": False,
                                            "maintenance": False})
        self.assertIsNotNone(pipeline.hooks)
        binding = host["runtime"].start_session(epoch=2, connection_generation=4)
        self.assertEqual(pipeline.epoch_provider(), 2)
        self.assertEqual(binding.connection_generation, 4)
        host["runtime"].close(1.0)

    def test_flags_disable_features_explicitly(self) -> None:
        host = run_agent.build_agent_host(enable_face=False, enable_memory=False)
        self.assertFalse(host["features"]["face"])
        self.assertFalse(host["features"]["memory"])
        host["runtime"].close(0.5)

    def test_dry_run_plan_is_read_only(self) -> None:
        def probe(host, port, path):
            return None

        launcher = one_click.Launcher(probe=probe)
        specs = one_click.default_specs(".", python_exe="python", model_port=9101,
                                        api_port=9102)
        plan = launcher.check(specs)
        self.assertTrue(plan["ok"])
        self.assertEqual([entry["action"] for entry in plan["services"]],
                         ["start", "start"])


if __name__ == "__main__":
    unittest.main()
