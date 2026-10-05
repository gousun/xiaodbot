"""Tests for run_robot wiring + session.py pipeline integration.

No network, no real Laya spawn: Popen / LayaClient / make_server /
ensure_laya_service / webbrowser.open are all replaced with fakes; stores go
into TemporaryDirectories.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import protocol
import run_robot
from run_robot import IdleScheduler, build_context, ensure_laya_service, main
from agent_brain import AgentBrain
from laya_client import LayaClient, LayaError
from llm_reply import ReplyGenerator
from memory_store import MemoryStore
from pipeline import ProcessingPipeline
from session import DeviceSession


class FakeProc:
    def __init__(self, returncode=None) -> None:
        self.pid = 4242
        self._rc = returncode
        # 真 subprocess.Popen 一定有 returncode 属性（未结束时为 None），
        # run_robot.ensure_laya_service 在进程提前退出时会读它。
        self.returncode = returncode

    def poll(self):
        return self._rc


def make_laya_cls(fail_times: int = 0):
    """Fake LayaClient whose health() fails the first ``fail_times`` calls."""

    class FakeSpawnLaya:
        calls = 0

        def __init__(self, base_url="http://127.0.0.1:7861", timeout=10.0) -> None:
            self.base_url = base_url
            self.timeout = timeout

        def health(self):
            if type(self).calls < fail_times:
                type(self).calls += 1
                raise LayaError("down")
            type(self).calls += 1
            return {"ok": True, "loaded": ["english"]}

    return FakeSpawnLaya


class TestBuildContext(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "memory.db")
        self.config = {"memory": {"db_path": self.db_path}}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_assembles_all_components(self):
        ctx = build_context(self.config)
        self.assertIsInstance(ctx["store"], MemoryStore)
        self.assertIsInstance(ctx["laya"], LayaClient)
        self.assertIsInstance(ctx["reply"], ReplyGenerator)
        self.assertIsInstance(ctx["agent"], AgentBrain)
        self.assertIsInstance(ctx["pipeline"], ProcessingPipeline)
        self.assertEqual(ctx["config"], self.config)
        # 同一批装配对象确实被管线引用
        self.assertIs(ctx["pipeline"]._store, ctx["store"])
        self.assertIs(ctx["pipeline"]._laya, ctx["laya"])
        self.assertIs(ctx["pipeline"]._reply, ctx["reply"])
        self.assertIs(ctx["pipeline"]._agent, ctx["agent"])
        ctx["store"].close()

    def test_injections_are_not_overwritten(self):
        store = MemoryStore(os.path.join(self._tmp.name, "other.db"))
        laya = object()
        reply = object()
        agent = object()
        ctx = build_context(self.config, store=store, laya=laya, reply=reply, agent=agent)
        self.assertIs(ctx["store"], store)
        self.assertIs(ctx["laya"], laya)
        self.assertIs(ctx["reply"], reply)
        self.assertIs(ctx["agent"], agent)
        store.close()

    def test_config_none_uses_defaults(self):
        old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        try:
            ctx = build_context()  # 无 config.json、无注入 → 全默认仍能装配
            self.assertIsInstance(ctx["pipeline"], ProcessingPipeline)
            self.assertTrue(os.path.isfile(os.path.join(self._tmp.name, "memory.db")))
        finally:
            ctx["store"].close()
            os.chdir(old_cwd)

    def test_config_read_from_file(self):
        cfg_path = os.path.join(self._tmp.name, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"memory": {"db_path": self.db_path}, "laya": {"timeout": 3}}, fh)
        old_cwd = os.getcwd()
        os.chdir(self._tmp.name)
        try:
            ctx = build_context()  # 从 cwd 的 config.json 读
            self.assertEqual(ctx["store"].db_path, self.db_path)
            self.assertEqual(ctx["config"]["laya"]["timeout"], 3)
        finally:
            ctx["store"].close()
            os.chdir(old_cwd)


class TestEnsureLayaService(unittest.TestCase):
    def test_already_running_is_idempotent(self):
        laya_cls = make_laya_cls(fail_times=0)
        with mock.patch.object(run_robot, "LayaClient", laya_cls), \
                mock.patch.object(run_robot.subprocess, "Popen") as popen:
            result = ensure_laya_service({})
        self.assertTrue(result["ok"])
        self.assertFalse(result["started"])
        popen.assert_not_called()

    def test_down_and_no_spawn_returns_not_ok(self):
        laya_cls = make_laya_cls(fail_times=999)
        with mock.patch.object(run_robot, "LayaClient", laya_cls), \
                mock.patch.object(run_robot.subprocess, "Popen") as popen:
            result = ensure_laya_service({}, spawn=False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["started"])
        popen.assert_not_called()

    def test_down_and_spawn_popens_with_env(self):
        laya_cls = make_laya_cls(fail_times=999)  # 一直不通 → 进程提前退出分支
        proc = FakeProc(returncode=1)
        with mock.patch.object(run_robot, "LayaClient", laya_cls), \
                mock.patch.object(run_robot.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(run_robot, "_port_listening", return_value=False), \
                mock.patch.object(run_robot, "_find_laya_processes", return_value=[]):
            result = ensure_laya_service({})
        self.assertFalse(result["ok"])
        self.assertTrue(result["started"])
        self.assertIn("提前退出", result["detail"])
        self.assertEqual(popen.call_count, 1)
        args = popen.call_args.args[0]
        self.assertTrue(args[0].endswith("python.exe"))
        self.assertTrue(args[1].endswith("laya_service.py"))
        self.assertIn("--warmup", args)
        self.assertIn("--port", args)
        env = popen.call_args.kwargs["env"]
        self.assertIn("HF_HOME", env)
        self.assertIn("HF_ENDPOINT", env)
        self.assertIn("PYTHONUTF8", env)
        self.assertEqual(os.path.basename(os.path.normpath(popen.call_args.kwargs["cwd"])), "pc")

    def test_spawn_waits_until_healthy(self):
        laya_cls = make_laya_cls(fail_times=1)  # 第一次 health 失败，第二次就绪
        proc = FakeProc(returncode=None)
        with mock.patch.object(run_robot, "LayaClient", laya_cls), \
                mock.patch.object(run_robot.subprocess, "Popen", return_value=proc), \
                mock.patch.object(run_robot, "_port_listening", return_value=False), \
                mock.patch.object(run_robot, "_find_laya_processes", return_value=[]), \
                mock.patch.object(run_robot, "HEALTH_POLL_INTERVAL_S", 0.01):
            result = ensure_laya_service({})
        self.assertTrue(result["ok"])
        self.assertTrue(result["started"])

    def test_spawn_timeout_reports_not_ok(self):
        laya_cls = make_laya_cls(fail_times=999)
        proc = FakeProc(returncode=None)
        with mock.patch.object(run_robot, "LayaClient", laya_cls), \
                mock.patch.object(run_robot.subprocess, "Popen", return_value=proc), \
                mock.patch.object(run_robot, "_port_listening", return_value=False), \
                mock.patch.object(run_robot, "_find_laya_processes", return_value=[]), \
                mock.patch.object(run_robot, "HEALTH_TIMEOUT_S", 0.05), \
                mock.patch.object(run_robot, "HEALTH_POLL_INTERVAL_S", 0.01):
            result = ensure_laya_service({})
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["detail"])


class FakeIdlePipeline:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.runs = 0
        self._lock = threading.Lock()

    def maybe_run_idle(self, now=None):
        if self.error is not None:
            raise self.error
        with self._lock:
            self.runs += 1
        return None


class TestIdleScheduler(unittest.TestCase):
    def test_ticks_then_stops_cleanly(self):
        pipeline = FakeIdlePipeline()
        scheduler = IdleScheduler(pipeline, tick_sec=0.05)
        scheduler.start()
        deadline = time.monotonic() + 2.0
        while pipeline.runs < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(pipeline.runs, 2)
        scheduler.stop()
        self.assertIsNone(scheduler._thread)
        runs_at_stop = pipeline.runs
        time.sleep(0.15)
        self.assertEqual(pipeline.runs, runs_at_stop)  # stop 后不再被调用

    def test_scheduler_survives_pipeline_errors(self):
        pipeline = FakeIdlePipeline(error=RuntimeError("bad tick"))
        scheduler = IdleScheduler(pipeline, tick_sec=0.05)
        scheduler.start()
        time.sleep(0.2)
        scheduler.stop()
        self.assertEqual(pipeline.runs, 0)  # 出错也被吞掉，线程照常起停


# ---- session 集成 ------------------------------------------------------------

class FakeTts:
    async def __call__(self, text: str):
        for _ in range(3):
            yield b"\x01\x02"


def make_session(pipeline=None):
    sent: list = []
    llm_calls: list[str] = []

    async def send_text(raw: str) -> None:
        sent.append(raw)

    async def send_binary(data: bytes) -> None:
        sent.append(data)

    def llm(text: str):
        llm_calls.append(text)

        async def gen():
            yield "旧链路回复"

        return gen()

    session = DeviceSession(
        send_text=send_text,
        send_binary=send_binary,
        asr=lambda audio: "你好",
        llm=llm,
        tts=FakeTts(),
        device_id="dev-1",
        pipeline=pipeline,
    )
    return session, sent, llm_calls


class FakeSessionPipeline:
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result or SimpleNamespace(
            reply_text="记忆回复",
            package={"type": "reply.package", "proto": 1, "text": "记忆回复"},
            memory_id=42,
            used_agent=False,
        )
        self.error = error
        self.calls: list[dict] = []

    def process(self, text, *, history=None, force_agent=False):
        self.calls.append({"text": text})
        if self.error is not None:
            raise self.error
        return self.result


def frame_types(sent: list) -> list[str]:
    return [json.loads(raw)["type"] for raw in sent if isinstance(raw, str)]


def frames_of_type(sent: list, msg_type: str) -> list[dict]:
    return [json.loads(raw) for raw in sent
            if isinstance(raw, str) and json.loads(raw)["type"] == msg_type]


def ready_session(pipeline=None):
    session, sent, llm_calls = make_session(pipeline=pipeline)
    asyncio.run(session.on_text(protocol.make_hello("dev-1")))
    return session, sent, llm_calls


class TestSessionIntegration(unittest.TestCase):
    def test_without_pipeline_uses_llm_branch(self):
        session, sent, llm_calls = ready_session(pipeline=None)
        asyncio.run(session.inject_text("你好"))
        types = frame_types(sent)
        self.assertNotIn("reply.package", types)
        self.assertEqual(llm_calls, ["你好"])
        self.assertIn("llm.delta", types)
        self.assertEqual(frames_of_type(sent, "llm.done")[0]["text"], "旧链路回复")

    def test_with_pipeline_replaces_llm(self):
        pipeline = FakeSessionPipeline()
        session, sent, llm_calls = ready_session(pipeline=pipeline)
        asyncio.run(session.inject_text("你好"))
        self.assertEqual(pipeline.calls[0]["text"], "你好")
        self.assertEqual(llm_calls, [])  # 旧 LLM 不再被调用
        types = frame_types(sent)
        self.assertIn("reply.package", types)
        self.assertIn("tts.start", types)
        self.assertIn("tts.end", types)
        self.assertEqual(frames_of_type(sent, "llm.done")[0]["text"], "记忆回复")

    def test_reply_package_precedes_tts_start(self):
        pipeline = FakeSessionPipeline()
        session, sent, _ = ready_session(pipeline=pipeline)
        asyncio.run(session.inject_text("你好"))
        types = frame_types(sent)
        self.assertLess(types.index("reply.package"), types.index("tts.start"))
        package = frames_of_type(sent, "reply.package")[0]
        self.assertEqual(package["text"], "记忆回复")
        self.assertEqual(package["proto"], 1)

    def test_pipeline_error_falls_back_to_llm(self):
        pipeline = FakeSessionPipeline(error=RuntimeError("pipeline down"))
        session, sent, llm_calls = ready_session(pipeline=pipeline)
        asyncio.run(session.inject_text("你好"))
        types = frame_types(sent)
        self.assertNotIn("reply.package", types)
        self.assertEqual(llm_calls, ["你好"])  # 回退到旧链路
        self.assertIn("tts.start", types)

    def test_stt_frame_still_sent_with_pipeline(self):
        pipeline = FakeSessionPipeline()
        session, sent, _ = ready_session(pipeline=pipeline)
        asyncio.run(session.inject_text("你好"))
        types = frame_types(sent)
        # sent[0] 是 hello 握手后的 ready 帧，不属于本轮对话；
        # "既有行为不变" 的准确含义是：本轮仍然先发 stt，再发 tts。
        self.assertIn("stt", types)
        self.assertLess(types.index("stt"), types.index("tts.start"))


# ---- main 装配路径 ------------------------------------------------------------

class TestMain(unittest.TestCase):
    def test_main_runs_with_fake_deps(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = os.path.join(tmp.name, "memory.db")
            cfg_path = os.path.join(tmp.name, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"memory": {"db_path": db_path},
                           "ui": {"host": "127.0.0.1", "port": 8080, "open_browser": True}}, fh)

            class FakeServer:
                def __init__(self):
                    self.serve_calls = 0
                    self.closed = False
                    self.server_address = ("127.0.0.1", 8080)

                def serve_forever(self):
                    self.serve_calls += 1
                    raise KeyboardInterrupt()

                def server_close(self):
                    self.closed = True

            made: dict = {}

            def fake_make_server(host, port, ctx, web_root=None):
                made["ctx"] = ctx
                return FakeServer()

            old_cwd = os.getcwd()
            os.chdir(tmp.name)
            try:
                with mock.patch.object(run_robot, "ensure_laya_service",
                                       return_value={"ok": True, "started": False, "detail": "test"}), \
                        mock.patch.object(run_robot, "make_server", side_effect=fake_make_server), \
                        mock.patch.object(run_robot.webbrowser, "open") as browser:
                    code = main(["--config", cfg_path])
                self.assertEqual(code, 0)
                self.assertEqual(made["ctx"]["store"].db_path, db_path)
                self.assertTrue(made["ctx"]["store"].closed)  # 退出时关掉了记忆库
                browser.assert_called_once_with("http://127.0.0.1:8080")
            finally:
                os.chdir(old_cwd)
        finally:
            tmp.cleanup()


# ---- 0012b：reply.package 的 expression 透传 ---------------------------------

def happy_package_expression() -> dict:
    return {
        "name": "happy", "label": "开心",
        "eyes": {"openness": 0.65, "width": 1.0, "squint": 0.35, "shape": "arc_up"},
        "mouth": {"curve": 0.9, "open": 0.2}, "color": "#7CE0FF", "ttl_ms": 2500,
    }


def frame_of_type(sent: list, msg_type: str) -> dict:
    return [json.loads(raw) for raw in sent
            if isinstance(raw, str) and json.loads(raw)["type"] == msg_type][0]


class TestSessionExpressionWiring(unittest.TestCase):
    def test_package_without_expression_keeps_frame_unchanged(self):
        pipeline = FakeSessionPipeline()  # 默认 package 不含 expression 键
        session, sent, _ = ready_session(pipeline=pipeline)
        asyncio.run(session.inject_text("你好"))
        package = frame_of_type(sent, "reply.package")
        self.assertNotIn("expression", package)  # 既有路径不变

    def test_package_expression_flows_to_frame(self):
        expression = happy_package_expression()
        pipeline = FakeSessionPipeline(result=SimpleNamespace(
            reply_text="看我的",
            package={"type": "reply.package", "proto": 1, "text": "看我的", "expression": expression},
            memory_id=42, used_agent=False,
        ))
        session, sent, _ = ready_session(pipeline=pipeline)
        asyncio.run(session.inject_text("你好"))
        frame = frame_of_type(sent, "reply.package")
        self.assertEqual(frame["expression"]["name"], "happy")
        self.assertLess(frame_types(sent).index("reply.package"), frame_types(sent).index("tts.start"))


if __name__ == "__main__":
    unittest.main()
