"""Regressions for startup-failure cleanup and injected store ownership.

Run from software/pc with:
  python3 -m unittest tests.test_startup_cleanup
No server, API, real config, or persistent DB is used.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run_robot as robot


class Store(robot.MemoryStore):
    def __init__(self):
        self.was_closed = False

    def close(self):
        self.was_closed = True


class Runtime:
    def __init__(self, pipeline, *, fail_close=False):
        self.pipeline = pipeline
        self.fail_close = fail_close
        self.closed = False

    def close(self):
        if self.fail_close:
            raise TimeoutError("worker still alive")
        self.closed = True


class Server:
    def __init__(self, *, interrupt=True):
        self.server_address = ("127.0.0.1", 12345)
        self.closed = False
        self.interrupt = interrupt

    def serve_forever(self):
        if self.interrupt:
            raise KeyboardInterrupt

    def server_close(self):
        self.closed = True


class Coordinator:
    def __init__(self, *args, fail_start=False, **kwargs):
        self.fail_start = fail_start
        self.closed = False

    def start(self):
        if self.fail_start:
            raise RuntimeError("coordinator startup failed")

    def close(self):
        self.closed = True


class StartupCleanupTests(unittest.TestCase):
    def config(self):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "config.json"
        path.write_text(json.dumps({"ui": {"open_browser": False, "port": 0}}), encoding="utf-8")
        self.addCleanup(tmp.cleanup)
        return str(path)

    def context(self):
        store = Store()
        return {"pipeline": object(), "store": store, "auto_shutdown_on_close": False}, store

    def test_server_factory_failure_closes_runtime_and_store_and_preserves_original(self):
        ctx, store = self.context()
        runtimes = []

        def runtime_factory(pipeline):
            runtime = Runtime(pipeline)
            runtimes.append(runtime)
            return runtime

        original = OSError("address already in use")
        with mock.patch.object(robot, "build_context", return_value=ctx), \
             mock.patch.object(robot, "AppRuntime", side_effect=runtime_factory), \
             mock.patch.object(robot, "make_server", side_effect=original):
            with self.assertRaises(OSError) as raised:
                robot.main(["--config", self.config(), "--no-laya", "--no-browser"])
        self.assertIs(raised.exception, original)
        self.assertTrue(runtimes[0].closed)
        self.assertTrue(store.was_closed)

    def test_coordinator_start_failure_closes_runtime_and_store(self):
        ctx, store = self.context()
        runtimes = []
        coordinators = []

        def runtime_factory(pipeline):
            runtime = Runtime(pipeline)
            runtimes.append(runtime)
            return runtime

        def coordinator_factory(*args, **kwargs):
            coordinator = Coordinator(*args, fail_start=True, **kwargs)
            coordinators.append(coordinator)
            return coordinator

        with mock.patch.object(robot, "build_context", return_value=ctx), \
             mock.patch.object(robot, "AppRuntime", side_effect=runtime_factory), \
             mock.patch.object(robot, "IdleCoordinator", side_effect=coordinator_factory):
            with self.assertRaisesRegex(RuntimeError, "coordinator startup failed"):
                robot.main(["--config", self.config(), "--no-laya", "--no-browser"])
        self.assertTrue(coordinators[0].closed)
        self.assertTrue(runtimes[0].closed)
        self.assertTrue(store.was_closed)

    def test_runtime_close_failure_preserves_open_store(self):
        ctx, store = self.context()
        server = Server()
        runtime = Runtime(ctx["pipeline"], fail_close=True)
        coordinator = Coordinator()
        with mock.patch.object(robot, "build_context", return_value=ctx), \
             mock.patch.object(robot, "AppRuntime", return_value=runtime), \
             mock.patch.object(robot, "make_server", return_value=server), \
             mock.patch.object(robot, "IdleCoordinator", return_value=coordinator):
            self.assertEqual(robot.main(["--config", self.config(), "--no-laya", "--no-browser"]), 0)
        self.assertTrue(coordinator.closed)
        self.assertTrue(server.closed)
        self.assertFalse(store.was_closed)

    def test_build_context_does_not_close_injected_store_if_later_construction_fails(self):
        store = Store()
        with mock.patch.object(robot, "ProcessingPipeline", side_effect=RuntimeError("pipeline construction failed")):
            with self.assertRaisesRegex(RuntimeError, "pipeline construction failed"):
                robot.build_context({"memory": {"db_path": ":memory:"}}, store=store,
                                    laya=object(), reply=object(), agent=object())
        self.assertFalse(store.was_closed)

    def test_build_context_closes_owned_store_if_later_construction_fails(self):
        stores = []

        class OwnedStore(Store):
            def __init__(self, db_path):
                super().__init__()
                stores.append(self)

        with mock.patch.object(robot, "MemoryStore", OwnedStore), \
             mock.patch.object(robot, "LayaClient", side_effect=RuntimeError("laya construction failed")):
            with self.assertRaisesRegex(RuntimeError, "laya construction failed"):
                robot.build_context({"memory": {"db_path": ":memory:"}})
        self.assertTrue(stores[0].was_closed)


if __name__ == "__main__":
    unittest.main()
