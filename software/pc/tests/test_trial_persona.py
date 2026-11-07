from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from trial_persona import MAX_PERSONA_CHARS, TrialPersonaService
from trial_pipeline import TrialApiRouter, TrialPipeline, TrialRequestHandlerMixin
from ui_server import UiRequestHandler, make_server


class _Stream:
    response = type("Response", (), {"status_code": 200})()

    def __iter__(self):
        yield type("Chunk", (), {"choices": [type("Choice", (), {
            "delta": type("Delta", (), {"content": "你好。"})(),
        })()], "usage": None})()

    def close(self):
        pass


class _Cloud:
    def __init__(self):
        self.calls = []
        self.chat = type("Chat", (), {"completions": type("Completions", (), {
            "create": self.create,
        })()})()

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _Stream()


class _TrialHttpHandler(TrialRequestHandlerMixin, UiRequestHandler):
    router = TrialApiRouter()


class TrialPersonaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "memory.db"
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("CREATE TABLE persona (id INTEGER PRIMARY KEY, text TEXT, revision INTEGER, updated_at TEXT)")
            conn.execute("INSERT INTO persona VALUES (1, ?, 4, ?)", ("原始人格\n第二行", "2026-10-26T00:00:00+00:00"))
            conn.execute("CREATE TABLE protected_data (value TEXT)")
            conn.execute("INSERT INTO protected_data VALUES ('unchanged')")
            conn.commit()
        finally:
            conn.close()
        self.local = self.root / "persona.local.json"

    def tearDown(self):
        self.temp.cleanup()

    def _db_hash(self):
        return hashlib.sha256(self.db.read_bytes()).hexdigest()

    def test_readonly_source_and_atomic_override_survive_restart(self):
        before = self._db_hash()
        service = TrialPersonaService(self.db, self.local)
        status, payload = service.get_status()
        self.assertEqual(status, 200)
        self.assertEqual(payload["persona"]["revision"], 4)
        self.assertEqual(payload["persona"]["source"], "sqlite_readonly")
        self.assertFalse(self.local.exists())  # GET never creates an override.

        status, saved = service.save("新的人格\n保留换行", 4)
        self.assertEqual(status, 200)
        self.assertEqual(saved["persona"]["revision"], 5)
        self.assertEqual(saved["persona"]["source"], "local_override")
        reloaded = TrialPersonaService(self.db, self.local)
        self.assertEqual(reloaded.snapshot().text, "新的人格\n保留换行")
        self.assertEqual(reloaded.snapshot().revision, 5)
        self.assertEqual(self._db_hash(), before)

    def test_compare_and_swap_validation_and_strict_payload(self):
        service = TrialPersonaService(self.db, self.local)
        self.assertEqual(service.save("保存一次", 4)[0], 200)
        code, conflict = service.save("覆盖旧值", 4)
        self.assertEqual(code, 409)
        self.assertEqual(conflict, {"ok": False, "error": "persona_conflict", "current_revision": 5})
        self.assertEqual(service.save("  \n", 5)[0], 400)
        self.assertEqual(service.save("x" * (MAX_PERSONA_CHARS + 1), 5)[0], 400)
        router = TrialApiRouter()
        body = json.dumps({"text": "ok", "expected_revision": 5, "extra": 1}).encode()
        self.assertEqual(router.handle("POST", "/api/persona", None, body,
                                       {"persona_service": service})[0], 400)
        duplicate = b'{"text":"a","text":"b","expected_revision":5}'
        self.assertEqual(router.handle("POST", "/api/persona", None, duplicate,
                                       {"persona_service": service})[0], 400)
        self.assertEqual(router.handle("GET", "/api/persona", None, None, {})[0], 403)

    def test_corrupt_override_is_reported_and_never_overwritten(self):
        self.local.write_text('{"text":"broken",', encoding="utf-8")
        before = self.local.read_bytes()
        service = TrialPersonaService(self.db, self.local)
        self.assertEqual(service.get_status(), (503, {"ok": False, "error": "persona_storage_unavailable"}))
        self.assertEqual(service.save("replacement", 4)[0], 503)
        self.assertEqual(self.local.read_bytes(), before)

    def test_oversized_override_and_failed_atomic_replace_preserve_state(self):
        self.local.write_bytes(b"x" * 65537)
        service = TrialPersonaService(self.db, self.local)
        before = self.local.read_bytes()
        self.assertEqual(service.get_status()[0], 503)
        self.assertEqual(service.local_path.read_bytes(), before)

        self.local.unlink()
        service = TrialPersonaService(self.db, self.local)
        self.assertEqual(service.save("valid", 4)[0], 200)
        before = self.local.read_bytes()
        before_snapshot = service.snapshot()
        with patch("trial_persona.os.replace", side_effect=OSError("simulated")):
            status, result = service.save("new text", 5)
        self.assertEqual(status, 503)
        self.assertEqual(result, {"ok": False, "error": "persona_storage_unavailable"})
        self.assertEqual(service.snapshot(), before_snapshot)
        self.assertEqual(self.local.read_bytes(), before)
        self.assertEqual(service.save("bad surrogate \ud800", 5)[0], 400)

    def test_real_http_persona_post_requires_json_size_and_same_origin(self):
        service = TrialPersonaService(self.db, self.local)
        server = make_server("127.0.0.1", 0, {"persona_service": service}, web_root=str(self.root))
        server.RequestHandlerClass = _TrialHttpHandler
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/api/persona"
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        db_before = self._db_hash()

        def post(data: bytes, *, content_type="application/json", request_origin=origin):
            headers = {"Content-Type": content_type}
            if request_origin is not None:
                headers["Origin"] = request_origin
            request = Request(url, data=data, headers=headers, method="POST")
            try:
                with urlopen(request, timeout=3) as response:
                    return response.status, response.headers, json.loads(response.read())
            except HTTPError as error:
                return error.code, error.headers, json.loads(error.read())

        try:
            payload = json.dumps({"text": "HTTP保存", "expected_revision": 4}, ensure_ascii=False).encode()
            status, headers, saved = post(payload)
            self.assertEqual(status, 200)
            self.assertEqual(saved["persona"]["revision"], 5)
            self.assertEqual(headers.get("Cache-Control"), "no-store")

            payload = json.dumps({"text": "跨站", "expected_revision": 5}, ensure_ascii=False).encode()
            status, _headers, denied = post(payload, request_origin="http://evil.example")
            self.assertEqual((status, denied["error"]), (403, "persona_origin_denied"))

            status, _headers, denied = post(payload, content_type="text/plain")
            self.assertEqual((status, denied["error"]), (415, "persona_json_required"))

            oversized = b"{" + b" " * 65536
            status, _headers, denied = post(oversized)
            self.assertEqual((status, denied["error"]), (413, "persona_invalid_request"))
            self.assertEqual(service.snapshot().revision, 5)
            self.assertEqual(self._db_hash(), db_before)
        finally:
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()
            server.watchdog.stop()

    def test_trial_router_persona_get_and_save(self):
        service = TrialPersonaService(self.db, self.local)
        router = TrialApiRouter()
        status, result = router.handle("GET", "/api/persona", None, None,
                                       {"persona_service": service})
        self.assertEqual(status, 200)
        self.assertEqual(result["persona"]["max_chars"], 8000)
        body = json.dumps({"text": "编辑后的风格", "expected_revision": 4}, ensure_ascii=False).encode()
        status, result = router.handle("POST", "/api/persona", None, body,
                                       {"persona_service": service})
        self.assertEqual(status, 200)
        self.assertEqual(result["persona"]["revision"], 5)

    def test_cloud_gets_turn_snapshot_but_local_action_only_gets_user_text(self):
        service = TrialPersonaService(self.db, self.local)
        self.assertEqual(service.save("保存后的人格风格", 4)[0], 200)
        cloud = _Cloud()
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:1", cloud_client=cloud)
        pipeline.bind_persona(service)
        local_inputs = []
        pipeline._local_action = lambda user_text, _cancel: local_inputs.append(user_text) or None
        result = pipeline.process("你好")
        system = cloud.calls[0]["messages"][0]["content"]
        self.assertIn("保存后的人格风格", system)
        self.assertNotIn("原始人格", system)
        self.assertIn("不是动作或安全授权", system)
        self.assertEqual(local_inputs, ["你好"])
        self.assertEqual(result.metrics["persona_revision"], 5)
        self.assertEqual(result.metrics["persona_source"], "local_override")
        self.assertNotIn("保存后的人格风格", json.dumps(result.metrics, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
