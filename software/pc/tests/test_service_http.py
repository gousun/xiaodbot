"""R14-7: real HTTP server assembly — persona provider and write guards.

Everything here goes through a real ``ThreadingHTTPServer`` on a random
localhost port with a synthetic persona/config; no real config, persona file or
database is read. Three contracts:

* the served ctx keeps the constructed persona provider (GET/POST works, not
  403 "trial_route_disabled");
* persona writes keep the stock same-origin / JSON / length guards;
* the new enrollment writes get the same guards (415/403/413) and a real
  router answer (409 without a live session) for valid requests.
"""
from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import service as service_module  # noqa: E402


def request(base: str, path: str, *, method: str = "GET",
            payload: dict | None = None, content_type: str = "application/json",
            origin: str | None = None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {}
    if data is not None:
        headers["Content-Type"] = content_type
    if origin is not None:
        headers["Origin"] = origin
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=3.0) as response:
            return response.status, json.loads(response.read(65536) or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read(65536)
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {}
        return exc.code, body


class RealHttpServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="r14-http-")
        root = Path(cls._tmp.name)
        cls.persona_path = root / "persona.local.json"
        config_path = root / "synthetic-config.json"
        config_path.write_text(json.dumps({
            "llm": {"api_key": "synthetic-unused", "base_url": "http://127.0.0.1:1/v1",
                    "model": "synthetic-unused"},
            "device": {"host": "127.0.0.1", "port": 0},
            "memory": {"db_path": str(root / "absent-memory.db")},
            "speech": {"conversation": {}},
            "agent": {"decision_timeout_sec": 0.2},
        }), encoding="utf-8")
        cfg = service_module.ServiceConfig(
            config_path=str(config_path), project_dir=str(root),
            host="127.0.0.1", port=0, device_host="127.0.0.1", device_port=0,
            enable_face=False, enable_memory=False,
            model_base_url="http://127.0.0.1:1/v1",
            model_name="synthetic-unused-model",
            # Rotation needs Pillow, which this offline test venv does not ship;
            # the HTTP/route assembly under test does not depend on it.
            camera_rotation=0,
            persona_file=str(cls.persona_path))
        cls.service = service_module.build_service(cfg)
        cls.server = cls.service.get("server")
        cls.thread = threading.Thread(
            target=lambda: cls.service.run(install_signals=False),
            name="r14-http-service", daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address[:2]
        cls.base = "http://%s:%d" % (host, port)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                status, _ = request(cls.base, "/api/state")
                if status == 200:
                    break
            except OSError:
                time.sleep(0.03)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.server.shutdown()
        except Exception:
            pass
        cls.thread.join(timeout=8.0)
        cls.service.close()
        cls._tmp.cleanup()

    # ------------------------------------------------------------- persona

    def test_persona_provider_survives_assembly(self) -> None:
        self.assertIsNotNone(self.service.get("persona"),
                             "the constructed provider must stay in the ctx")
        ctx = getattr(self.server, "ctx", {})
        self.assertIsNotNone(ctx.get("persona_service"))
        status, body = request(self.base, "/api/persona")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertIn("revision", body.get("persona", {}),
                      "GET /api/persona returns the real provider status")

    def test_persona_write_keeps_the_guards(self) -> None:
        payload = {"text": "synthetic persona probe", "expected_revision": 0}
        # Rejected writes never reach the provider (no file, no mutation).
        status, _ = request(self.base, "/api/persona", method="POST",
                            payload=payload, content_type="text/plain",
                            origin=self.base)
        self.assertEqual(status, 415)
        status, _ = request(self.base, "/api/persona", method="POST",
                            payload=payload, origin="http://localhost:1")
        self.assertEqual(status, 403)
        self.assertFalse(self.persona_path.exists(),
                         "a rejected write must not create the override file")
        # A same-origin JSON write does reach the real provider.
        status, _ = request(self.base, "/api/persona", method="POST",
                            payload=payload, origin=self.base)
        self.assertIn(status, (200, 409), "same-origin JSON reaches the provider")
        self.assertTrue(self.persona_path.exists(),
                        "the accepted write persists the override")

    # ---------------------------------------------------------- enrollment

    def test_enrollment_status_and_valid_start(self) -> None:
        status, body = request(self.base, "/api/agent/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, body = request(self.base, "/api/face/enroll", method="POST",
                               payload={"source":"ui","name":"Test","relationship":"朋友"}, origin=self.base)
        # No live voice session in this probe: the router still answers honestly.
        self.assertEqual(status, 409)
        self.assertFalse(body["ok"])
        self.assertIn(body.get("reason"), ("no_session", "not_available", "voice_unavailable"))

    def test_enrollment_writes_keep_the_guards(self) -> None:
        status, body = request(self.base, "/api/face/enroll", method="POST",
                               payload={}, content_type="text/plain",
                               origin=self.base)
        self.assertEqual(status, 415)
        self.assertEqual(body["error"], "enroll_json_required")
        status, body = request(self.base, "/api/face/enroll", method="POST",
                               payload={}, origin="http://localhost:1")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "enroll_origin_denied")
        big = {"name": "x" * 8000}
        status, body = request(self.base, "/api/face/enroll/name", method="POST",
                               payload=big, origin=self.base)
        self.assertEqual(status, 413)
        self.assertEqual(body["error"], "enroll_invalid_request")

    def test_state_route_still_served(self) -> None:
        status, body = request(self.base, "/api/state")
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body.get("mode"), "agent_continuous")
        self.assertEqual(body.get("memory"), {"enabled": False, "namespace": None})
        self.assertEqual(body.get("face"), {"enabled": False, "status": "disabled"})
        self.assertEqual(body.get("maintenance"), {"enabled": False})

    def test_original_ui_assets_are_served(self) -> None:
        conn = http.client.HTTPConnection(*self.server.server_address[:2],
                                          timeout=3.0)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            html = response.read(200000).decode("utf-8", "replace")
        finally:
            conn.close()
        self.assertEqual(response.status, 200)
        for element in ("enroll-start", "enroll-name", "persona-panel",
                        "device-voice-conversation", "manual-panel"):
            self.assertIn('id="%s"' % element, html,
                          "the original UI plus the enrollment panel is served")
        self.assertIn("agent_face.js", html)


class RealHttpFreshMemoryStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="fresh-agent-http-")
        root = Path(cls._tmp.name)
        config_path = root / "synthetic-config.json"
        cls.memory_path = root / "fresh-memory.db"
        config_path.write_text(json.dumps({
            "llm": {"api_key": "synthetic-unused", "base_url": "http://127.0.0.1:1/v1",
                    "model": "synthetic-unused"},
            "device": {"host": "127.0.0.1", "port": 0},
            "memory": {"db_path": str(root / "legacy-memory-reference.db")},
            "speech": {"conversation": {}},
            "agent": {"decision_timeout_sec": 0.2},
        }), encoding="utf-8")
        cfg = service_module.ServiceConfig(
            config_path=str(config_path), project_dir=str(root),
            host="127.0.0.1", port=0, device_host="127.0.0.1", device_port=0,
            enable_face=False, enable_memory=True, memory_db_path=str(cls.memory_path),
            model_base_url="http://127.0.0.1:1/v1",
            model_name="synthetic-unused-model", camera_rotation=0,
            persona_file=str(root / "persona.local.json"),
            backup_dir=str(root / "backup"))
        cls.service = service_module.build_service(cfg)
        cls.server = cls.service.get("server")
        cls.thread = threading.Thread(
            target=lambda: cls.service.run(install_signals=False),
            name="fresh-memory-http-service", daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address[:2]
        cls.base = "http://%s:%d" % (host, port)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                status, _ = request(cls.base, "/api/state")
                if status == 200:
                    break
            except OSError:
                time.sleep(0.03)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.server.shutdown()
        except Exception:
            pass
        cls.thread.join(timeout=8.0)
        cls.service.close()
        cls._tmp.cleanup()

    def test_http_state_identifies_fresh_memory_without_raw_store_data(self) -> None:
        status, body = request(self.base, "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(body.get("mode"), "agent_continuous")
        self.assertEqual(body.get("memory"), {"enabled": True, "namespace": "fresh"})
        self.assertFalse(Path(self.memory_path).stat().st_size == 0)
        serialized = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(str(self.memory_path), serialized)
        self.assertNotIn("memory_text", body)

if __name__ == "__main__":
    unittest.main()
