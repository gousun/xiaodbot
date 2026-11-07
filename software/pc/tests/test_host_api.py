"""R13: the enrollment/agent API, the static page and the service mounting.

The router is exercised directly (no socket): the same ``handle`` signature the
production UI handler calls. Mounting is verified by patching the lazy module
loader with a fake ``ui_server`` so the handler/base wiring is still real code.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import final_api  # noqa: E402
import service as service_module  # noqa: E402

WEB = HERE.parent / "web"


class FakeRuntime:
    def presence_region(self):
        return {"text": "在场：张三", "names": ["张三"], "person_ids": ["p1"]}


class FakeWiring:
    def __init__(self) -> None:
        self.started = []
        self.names = []
        self.cancelled = []
        self.blocked = False
        self._runtime = FakeRuntime()

    def status(self):
        return {"agent": {"session": None, "turn_index": 0, "foreground": [],
                          "counters": {}, "enrollment": None},
                "wiring": {"frames_forwarded": 1}}

    def request_enrollment(self, source="ui", **details):
        self.started.append(source)
        if self.blocked:
            return {"started": False, "reason": "already_running"}
        return {"started": True, "status": "started", "source": source}

    def submit_name(self, name):
        self.names.append(name)
        return {"routed": True, "result": "accepted"}

    def cancel_enrollment(self, reason="user_cancel"):
        self.cancelled.append(reason)
        return {"cancelled": True, "result": {"state": "cancelled"}}


class FakeBaseRouter:
    def __init__(self) -> None:
        self.calls = []

    def handle(self, method, path, query, body, ctx):
        self.calls.append((method, path))
        return 200, {"ok": True, "delegated": path}


def body(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class RouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wiring = FakeWiring()
        self.base = FakeBaseRouter()
        self.router = final_api.FinalApiRouter(wiring=self.wiring, base=self.base)
        self.ctx = {}

    def test_status_route_requires_a_wiring(self) -> None:
        status, payload = self.router.handle("GET", "/api/agent/status", {}, None,
                                             self.ctx)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["wiring"]["frames_forwarded"], 1)
        lonely = final_api.FinalApiRouter(wiring=None, base=self.base)
        status, payload = lonely.handle("GET", "/api/agent/status", {}, None, {})
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "agent_unavailable")

    def test_enroll_name_cancel_round_trip(self) -> None:
        status, payload = self.router.handle("POST", "/api/face/enroll", {}, body({"source":"ui","name":"张三","relationship":"朋友"}),
                                             self.ctx)
        self.assertEqual((status, payload["started"]), (200, True))
        status, payload = self.router.handle("POST", "/api/face/enroll/name", {},
                                             body({"name": "张三"}), self.ctx)
        self.assertEqual((status, payload["error"]), (409, "use_console_start_with_details"))
        status, payload = self.router.handle("POST", "/api/face/enroll/cancel", {},
                                             body({"reason": "user_cancel"}), self.ctx)
        self.assertEqual((status, payload["cancelled"]), (200, True))
        self.assertEqual(self.wiring.started, ["ui"])
        self.assertEqual(self.wiring.names, [])
        self.assertEqual(self.wiring.cancelled, ["user_cancel"])

    def test_busy_enrollment_returns_conflict(self) -> None:
        self.wiring.blocked = True
        status, payload = self.router.handle(
            "POST", "/api/face/enroll", {}, body({"source":"ui","name":"张三","relationship":"朋友"}), self.ctx)
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "already_running")

    def test_invalid_bodies_are_rejected(self) -> None:
        cases = [
            (b"{", "invalid_json"),
            (b'{"name": "a", "name": "b"}', "invalid_json"),
            (b'"just a string"', "invalid_json"),
            (b"x" * (final_api.MAX_BODY_BYTES + 1), "request_too_large"),
        ]
        for raw, expected in cases:
            status, payload = self.router.handle(
                "POST", "/api/face/enroll/name", {}, raw, self.ctx)
            self.assertEqual(status, 400, raw[:20])
            self.assertEqual(payload["error"], expected)
        status, payload = self.router.handle(
            "POST", "/api/face/enroll/name", {}, body({"name": "  "}), self.ctx)
        self.assertEqual((status, payload["error"]), (409, "use_console_start_with_details"))
        status, payload = self.router.handle(
            "POST", "/api/face/enroll", {}, body({"source": "hacker"}), self.ctx)
        self.assertEqual((status, payload["error"]), (400, "console_details_required"))

    def test_other_routes_are_delegated_unchanged(self) -> None:
        status, payload = self.router.handle("GET", "/api/state", {}, None, self.ctx)
        self.assertEqual(status, 200)
        self.assertEqual(payload["delegated"], "/api/state")
        self.assertEqual(self.base.calls, [("GET", "/api/state")])

    def test_presence_route_exposes_only_the_region(self) -> None:
        status, payload = self.router.handle("GET", "/api/face/presence", {}, None,
                                             self.ctx)
        self.assertEqual(status, 200)
        self.assertEqual(payload["presence"]["names"], ["张三"])
        self.assertNotIn("embedding", json.dumps(payload))


class StaticPageTests(unittest.TestCase):
    def test_page_has_the_enrollment_controls(self) -> None:
        html = (WEB / "index.html").read_text(encoding="utf-8")
        for element in ("enroll-start", "enroll-cancel", "enroll-name",
                        "enroll-relationship", "owner-name", "owner-enroll-start", "face-persons", "enroll-state", "svc-state"):
            self.assertIn('id="%s"' % element, html)
        self.assertIn("agent_face.js", html)

    def test_script_calls_the_real_routes(self) -> None:
        script = (WEB / "agent_face.js").read_text(encoding="utf-8")
        for route in ("/api/agent/status", "/api/face/enroll",
                      "/api/face/enroll/owner", "/api/face/persons", "/api/face/person/update", "/api/face/enroll/cancel",
                      "/api/input"):
            self.assertIn(route, script)
        self.assertIn("user_cancel", script)
        self.assertNotIn("api_key", script)
        self.assertNotIn("embedding", script)


class MountingTests(unittest.TestCase):
    def test_service_mounts_the_final_router_on_the_ui_handler(self) -> None:
        created = {}

        class FakeHandler:
            router = None

        def make_server(host, port, ctx, web_root):
            created["server"] = type("Server", (), {
                "RequestHandlerClass": None, "ctx": ctx})()
            created["web_root"] = web_root
            return created["server"]

        class FakeMixin:
            def _handle(self, method):        # pragma: no cover - not called
                raise AssertionError("handler guard must not run here")

        fake_ui = type("FakeUiServer", (), {
            "UiRequestHandler": FakeHandler,
            "make_server": staticmethod(make_server)})
        fake_pipeline = type("FakePipelineModule", (), {
            "TrialRequestHandlerMixin": FakeMixin})

        def loader(name):
            return {"ui_server": fake_ui, "trial_pipeline": fake_pipeline}[name]

        built = service_module.Service(service_module.ServiceConfig(
            config_path="cfg.json", project_dir=".", port=0))
        built.objects["config"] = {}
        with mock.patch.object(service_module, "_load", side_effect=loader):
            router = final_api.FinalApiRouter(wiring=None)
            server = built._build_server(router, wiring=None)
        self.assertIs(server.RequestHandlerClass.router, router)
        self.assertTrue(str(created["web_root"]).endswith("web"))
        self.assertIn("agent_wiring", created["server"].ctx)


class MemoryWiringTests(unittest.TestCase):
    def test_maintenance_completion_is_structured_chat_and_reads_real_rows(self) -> None:
        captured = {}

        def fake_create_completion_fn(base_url, *, model, api_mode, **kwargs):
            captured["base_url"] = base_url
            captured["model"] = model
            captured["api_mode"] = api_mode

            def complete(prompt, **kwargs):
                return "{}"

            return complete

        class FakeBackend:
            def __init__(self, db_path, **kwargs):
                self.db_path = db_path
                self.store = None
                self.closed = 0
                self.migrated = False

            def initialize(self):
                return None

            def migrate(self):
                self.migrated = True

            def close(self):
                self.closed += 1

        backend_module = type("FakeMemoryModule", (), {
            "AgentMemoryBackend": FakeBackend})
        maintenance_module = type("FakeMaintenanceModule", (), {})

        created = {}

        class FakeMaintenance:
            def __init__(self, db_path, *, completion=None, revision_provider=None,
                         candidate_provider=None):
                created.update(db_path=db_path, completion=completion,
                               revision_provider=revision_provider,
                               candidate_provider=candidate_provider)

        maintenance_module.LocalMemoryMaintenance = FakeMaintenance
        client_module = type("FakeClientModule", (), {
            "create_completion_fn": staticmethod(fake_create_completion_fn)})

        def loader(name):
            return {"agent_memory": backend_module,
                    "local_memory_maintenance": maintenance_module,
                    "local_llm_client": client_module}[name]

        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "memory.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE agent_revision (id INTEGER PRIMARY KEY,"
                         " revision INTEGER NOT NULL DEFAULT 0)")
            conn.execute("INSERT INTO agent_revision (id, revision) VALUES (1, 9)")
            conn.execute("CREATE TABLE memory (id INTEGER PRIMARY KEY, title TEXT,"
                         " keywords TEXT, notes TEXT)")
            conn.executemany("INSERT INTO memory (id, title, keywords, notes)"
                             " VALUES (?, ?, ?, ?)",
                             [(5, "过敏", "花生", "对花生过敏"),
                              (6, "饮料", "茶", "喜欢喝绿茶")])
            conn.commit()
            conn.close()

            built = service_module.Service(service_module.ServiceConfig(
                config_path="cfg.json", project_dir=".", memory_db_path=str(db)))
            with mock.patch.object(service_module, "_load", side_effect=loader):
                memory = built._build_memory({}, {})
            self.assertTrue(memory["memory"] is not None)
            self.assertEqual(captured["api_mode"], "chat")
            self.assertTrue(captured["model"])
            self.assertEqual(created["revision_provider"](), 9)
            candidates = created["candidate_provider"]()
            self.assertEqual([item["id"] for item in candidates], [6, 5])
            self.assertEqual(candidates[0]["notes"], "喜欢喝绿茶")


if __name__ == "__main__":
    unittest.main()
