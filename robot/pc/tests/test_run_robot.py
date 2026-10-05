"""Tests for run_robot's Laya lifecycle hardening (briefing 0046).

Pure decision table (:func:`run_robot.decide_laya_action`) plus the
side-effect wrapper around it: the port/process probes, the killer and
``subprocess.Popen`` are all patched, and time comes from a fake clock —
no real process, port or wait is ever involved.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import run_robot
from laya_client import LayaError
from run_robot import (ACTION_RECYCLE, ACTION_SPAWN, ACTION_USE, ACTION_WAIT,
                       decide_laya_action, ensure_laya_service, parse_args)


class FakeClock:
    """``clock()`` reads, ``sleep(s)`` advances — deterministic, no waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeProc:
    def __init__(self) -> None:
        self.pid = 4242
        self.returncode = None

    def poll(self):
        return self.returncode


def laya_cls(failures: int):
    """Fake LayaClient: the first ``failures`` health() calls raise."""

    class _FakeLaya:
        calls = 0

        def __init__(self, base_url="", timeout=0.0) -> None:
            pass

        def health(self):
            if type(self).calls < failures:
                type(self).calls += 1
                raise LayaError("down")
            type(self).calls += 1
            return {"ok": True}

    return _FakeLaya


class TestDecideLayaAction(unittest.TestCase):
    """简报要求的判定表（纯函数，不需要真进程）。"""

    def test_quiet_machine_spawns(self):
        # 端口不在听 + 无进程 → 拉起
        self.assertEqual(
            decide_laya_action(port_listening=False, health_ok=False, laya_pids=[]),
            ACTION_SPAWN)

    def test_single_process_cold_loading_waits(self):
        # 端口不在听 + 1 个进程 → 只等待（不 spawn）
        self.assertEqual(
            decide_laya_action(port_listening=False, health_ok=False, laya_pids=[111]),
            ACTION_WAIT)

    def test_healthy_instance_is_reused(self):
        # 端口在听 + health ok → 直接用
        self.assertEqual(
            decide_laya_action(port_listening=True, health_ok=True, laya_pids=[111]),
            ACTION_USE)

    def test_port_listening_without_health_is_stale(self):
        # 端口在听 + health 失败 → 清理并重拉（僵死）
        self.assertEqual(
            decide_laya_action(port_listening=True, health_ok=False, laya_pids=[111]),
            ACTION_RECYCLE)

    def test_multiple_processes_converge(self):
        # ≥2 个 laya 进程 → 收敛到一个（全清后重拉）
        self.assertEqual(
            decide_laya_action(port_listening=False, health_ok=False, laya_pids=[1, 2, 3]),
            ACTION_RECYCLE)

    def test_force_restart_recycles_even_healthy(self):
        # --restart-laya → 无条件清理并重拉
        self.assertEqual(
            decide_laya_action(port_listening=True, health_ok=True, laya_pids=[1],
                               force_restart=True),
            ACTION_RECYCLE)


class TestEnsureLayaLifecycle(unittest.TestCase):
    """集成路径：所有副作用打桩，日志捕获后断言。"""

    def setUp(self) -> None:
        self.logs: list[str] = []

    def run_ensure(self, *, failures, port_results, pids, kill_result=True,
                   config=None, force_restart=False):
        """Drive ensure_laya_service with every side effect faked.

        port_results is the sequence _port_listening returns (initial probe,
        then the post-cleanup recheck).  Returns the result dict plus the
        mocks and the fake client class (for call counting).
        """
        clock = FakeClock()
        proc = FakeProc()
        client_cls = laya_cls(failures)
        with mock.patch.object(run_robot, "LayaClient", client_cls), \
                mock.patch.object(run_robot.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(run_robot, "_port_listening",
                                  side_effect=list(port_results)) as port_mock, \
                mock.patch.object(run_robot, "_find_laya_processes", return_value=list(pids)), \
                mock.patch.object(run_robot, "_kill_laya_processes",
                                  return_value=kill_result) as kill_mock:
            result = ensure_laya_service(config or {}, force_restart=force_restart,
                                         clock=clock, sleep=clock.sleep,
                                         log_fn=self.logs.append)
        return {"result": result, "popen": popen, "kill": kill_mock,
                "port": port_mock, "proc": proc, "client_cls": client_cls}

    def test_stale_instance_is_killed_and_respawned(self):
        out = self.run_ensure(failures=1, port_results=[True, False], pids=[7, 9])
        self.assertTrue(out["result"]["ok"])
        self.assertTrue(out["result"]["started"])
        out["kill"].assert_called_once()
        self.assertEqual(out["kill"].call_args.args[0], [7, 9])
        self.assertEqual(out["popen"].call_count, 1)
        self.assertTrue(any("清理" in line for line in self.logs))

    def test_cold_loading_instance_waits_without_spawning(self):
        out = self.run_ensure(failures=1, port_results=[False], pids=[111])
        self.assertTrue(out["result"]["ok"])
        self.assertFalse(out["result"]["started"])  # 不是本次拉起的
        out["popen"].assert_not_called()
        self.assertTrue(any("不重复拉起" in line for line in self.logs))

    def test_cleanup_failure_is_a_hard_stop(self):
        out = self.run_ensure(failures=999, port_results=[True], pids=[7],
                              kill_result=False)
        self.assertFalse(out["result"]["ok"])
        self.assertFalse(out["result"]["started"])
        out["popen"].assert_not_called()
        self.assertIn("清理僵死 laya_service 进程失败", out["result"]["detail"])

    def test_port_still_busy_after_cleanup_aborts(self):
        out = self.run_ensure(failures=999, port_results=[True, True], pids=[7])
        self.assertFalse(out["result"]["ok"])
        out["popen"].assert_not_called()
        self.assertIn("仍被占用", out["result"]["detail"])

    def test_force_restart_skips_probe_and_recycles(self):
        out = self.run_ensure(failures=0, port_results=[True, False], pids=[5],
                              force_restart=True)
        self.assertTrue(out["result"]["ok"])
        self.assertTrue(out["result"]["started"])
        out["kill"].assert_called_once()
        self.assertEqual(out["popen"].call_count, 1)
        # 探测被跳过：唯一一次 health 调用来自 spawn 之后的等待轮询
        self.assertEqual(out["client_cls"].calls, 1)

    def test_wait_times_out_with_advice_and_progress(self):
        cfg = {"laya": {"health_timeout_s": 35}}
        out = self.run_ensure(failures=999, port_results=[False], pids=[], config=cfg)
        self.assertFalse(out["result"]["ok"])
        self.assertTrue(out["result"]["started"])
        detail = out["result"]["detail"]
        self.assertIn("超时", detail)
        self.assertIn("--restart-laya", detail)  # 可操作的建议
        progress = [line for line in self.logs if "已等待" in line]
        # 每 10s 一条：35s 里正好 10/20/30 三条，且带最近一次错误原因
        self.assertEqual(len(progress), 3)
        self.assertIn("LayaError: down", progress[0])
        self.assertIn("最近一次 health 错误", progress[0])

    def test_health_timeout_is_configurable(self):
        cfg = {"laya": {"health_timeout_s": 4}}
        out = self.run_ensure(failures=999, port_results=[False], pids=[], config=cfg)
        self.assertFalse(out["result"]["ok"])
        self.assertIn("4s", out["result"]["detail"])

    def test_quiet_machine_spawns_and_gets_healthy(self):
        out = self.run_ensure(failures=1, port_results=[False], pids=[])
        self.assertTrue(out["result"]["ok"])
        self.assertTrue(out["result"]["started"])
        out["popen"].assert_called_once()
        out["kill"].assert_not_called()


class TestRestartLayaSwitch(unittest.TestCase):
    def test_flag_defaults_off_and_parses_on(self):
        self.assertFalse(parse_args([]).restart_laya)
        self.assertTrue(parse_args(["--restart-laya"]).restart_laya)

    def test_main_forwards_force_restart(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = os.path.join(tmp.name, "memory.db")
            cfg_path = os.path.join(tmp.name, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"memory": {"db_path": db_path},
                           "ui": {"host": "127.0.0.1", "port": 8080,
                                  "open_browser": False}}, fh)

            class FakeServer:
                server_address = ("127.0.0.1", 8080)

                def serve_forever(self):
                    raise KeyboardInterrupt()

                def server_close(self):
                    pass

            old_cwd = os.getcwd()
            os.chdir(tmp.name)
            try:
                with mock.patch.object(run_robot, "ensure_laya_service",
                                       return_value={"ok": True, "started": False,
                                                     "detail": "test"}) as ensure, \
                        mock.patch.object(run_robot, "make_server",
                                          return_value=FakeServer()):
                    code = run_robot.main(["--config", cfg_path, "--restart-laya"])
                self.assertEqual(code, 0)
                self.assertTrue(ensure.call_args.kwargs.get("force_restart"))
            finally:
                os.chdir(old_cwd)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
