"""Fresh memory namespace tests using only temporary synthetic data."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import agent_schema
import face_registry
import service


class FreshMemoryServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fresh-memory-service-")
        self.root = Path(self.temp.name)
        self.local_app_data = self.root / "local-app-data"
        self.local_app_data.mkdir()
        self.old_env = {
            name: os.environ.get(name)
            for name in ("LOCALAPPDATA", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")
        }
        os.environ["LOCALAPPDATA"] = str(self.local_app_data)
        os.environ["CLOUDFLARE_ACCOUNT_ID"] = "0123456789abcdef0123456789abcdef"
        os.environ["CLOUDFLARE_API_TOKEN"] = "synthetic-unused-token"
        self.legacy_db = self.root / "legacy-memory.db"
        conn = sqlite3.connect(self.legacy_db)
        try:
            conn.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
            conn.execute("INSERT INTO sentinel VALUES ('synthetic-legacy-sentinel')")
            conn.commit()
        finally:
            conn.close()
        self.legacy_hash = hashlib.sha256(self.legacy_db.read_bytes()).hexdigest()
        self.persona_path = self.root / "persona.local.json"
        self.persona_path.write_text(json.dumps({
            "text": "Synthetic persona for isolated tests.",
            "revision": 9,
            "updated_at": "2026-10-27T00:00:00+00:00",
        }), encoding="utf-8")

    def tearDown(self):
        for name, value in self.old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.temp.cleanup()

    def _config(self, *, memory_db_path=None, enable_memory=True, project_dir=None):
        project = Path(project_dir or self.root)
        return service.ServiceConfig(
            config_path=str(project / "synthetic-config.json"),
            project_dir=str(project), host="127.0.0.1", port=0,
            device_host="127.0.0.1", device_port=0,
            enable_face=False, enable_memory=enable_memory,
            memory_db_path=memory_db_path,
            model_base_url="http://127.0.0.1:1/v1",
            model_name="synthetic-unused-model",
            persona_file=str(self.persona_path),
            web_root=str(project / "web"),
        )

    def _config_data(self):
        return {
            "llm": {
                "api_key": "synthetic-unused-key",
                "base_url": "http://127.0.0.1:1/v1",
                "model": "synthetic-unused-model",
            },
            "device": {"host": "127.0.0.1", "port": 0},
            "memory": {"db_path": str(self.legacy_db)},
            "speech": {"conversation": {}},
            "agent": {"decision_timeout_sec": 0.2},
        }

    def _build(self, *, memory_db_path=None, enable_memory=True, project_dir=None):
        return service.build_service(
            self._config(memory_db_path=memory_db_path,
                         enable_memory=enable_memory, project_dir=project_dir),
            config_data=self._config_data(),
        )

    def _start_http_only(self, built):
        server = built.objects["server"]
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        return thread

    def _stop_http_only(self, built, thread):
        server = built.objects["server"]
        server.shutdown()
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())
        result = built.close()
        self.assertTrue(result.get("closed"))
        self.assertEqual(result.get("errors"), [])

    @staticmethod
    def _http_json(url, *, method="GET", payload=None, origin=None,
                   content_type="application/json"):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {}
        if data is not None:
            headers["Content-Type"] = content_type
        if origin is not None:
            headers["Origin"] = origin
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=2.0) as response:
                return response.status, json.loads(response.read(65536).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read(65536).decode("utf-8"))

    def test_default_namespace_is_empty_and_local_persona_remains_editable(self):
        built = self._build()
        thread = self._start_http_only(built)
        try:
            db_path = Path(built.config.memory_db_path)
            expected = self.local_app_data / "spheribot" / "agent-memory-v1" / "memory.db"
            self.assertEqual(db_path, expected.resolve())
            self.assertEqual(Path(built.objects["config"]["memory"]["db_path"]), db_path)
            self.assertTrue(built.get("memory").migrated)
            self.assertEqual(built.features.get("memory_namespace"), "fresh")
            self.assertIsNone(built.features.get("memory_backup"))
            persona = built.get("persona")
            self.assertEqual(str(persona.db_path.resolve()), str(db_path))
            snapshot = persona.snapshot()
            self.assertEqual(snapshot.source, "local_override")
            self.assertEqual(snapshot.revision, 9)
            self.assertEqual(snapshot.text, "Synthetic persona for isolated tests.")

            conn = sqlite3.connect(db_path)
            try:
                for table in ("memory", "conversation", "memory_proposal", "memory_provenance"):
                    count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    self.assertEqual(count, 0, table)
                self.assertEqual(agent_schema.current_revision(conn), 0)
            finally:
                conn.close()

            server = built.objects["server"]
            base = f"http://{server.server_address[0]}:{server.server_address[1]}"
            status, result = self._http_json(base + "/api/persona")
            self.assertEqual(status, 200)
            self.assertTrue(result["ok"])
            self.assertEqual(result["persona"]["source"], "local_override")
            self.assertEqual(result["persona"]["revision"], 9)

            status, saved = self._http_json(
                base + "/api/persona", method="POST",
                payload={"text": "Synthetic edited persona.", "expected_revision": 9},
                origin=base,
            )
            self.assertEqual(status, 200)
            self.assertEqual(saved["persona"]["revision"], 10)
            self.assertEqual(persona.snapshot().revision, 10)
            self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(),
                             self.legacy_hash)
        finally:
            self._stop_http_only(built, thread)

    def test_new_namespace_data_persists_and_is_retrievable_after_rebuild(self):
        built = self._build()
        thread = self._start_http_only(built)
        db_path = Path(built.config.memory_db_path)
        try:
            store = built.get("store")
            store.create_index("synthetic", "Synthetic", "Temporary isolated test data")
            store.create_memory(
                "synthetic", title="Synthetic comet location",
                keywords="fresh marker violet comet",
                reply_text="Synthetic comet fact 417 at observatory 17",
                notes="synthetic only",
            )
            backend = built.get("memory")
            token = backend.on_session_start("fresh-memory-test")
            first = backend.retrieve("fresh marker violet comet",
                                     session_token=token, turn_index=1)
            self.assertTrue(any("Synthetic comet fact 417" in item.text
                                for item in first.items))
            revision_before = first.revision
        finally:
            self._stop_http_only(built, thread)

        reopened = self._build(memory_db_path=str(db_path))
        reopened_thread = self._start_http_only(reopened)
        try:
            self.assertEqual(Path(reopened.objects["config"]["memory"]["db_path"]), db_path)
            backend = reopened.get("memory")
            token = backend.on_session_start("fresh-memory-restart-test")
            result = backend.retrieve("fresh marker violet comet",
                                      session_token=token, turn_index=1)
            self.assertTrue(any("Synthetic comet fact 417" in item.text
                                for item in result.items))
            self.assertGreaterEqual(result.revision, revision_before)
            self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(),
                             self.legacy_hash)
        finally:
            self._stop_http_only(reopened, reopened_thread)

    def test_no_memory_does_not_create_fresh_namespace(self):
        built = self._build(enable_memory=False)
        thread = self._start_http_only(built)
        try:
            db_path = Path(built.config.memory_db_path)
            self.assertIsNone(built.get("memory"))
            self.assertEqual(built.reasons.get("memory"), "disabled_by_flag")
            self.assertFalse(db_path.exists())
            self.assertEqual(str(built.get("persona").db_path.resolve()), str(db_path))
            self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(),
                             self.legacy_hash)
        finally:
            self._stop_http_only(built, thread)

    def test_known_legacy_override_is_refused_without_opening_either_path(self):
        fresh_default = (self.local_app_data / "spheribot" /
                         "agent-memory-v1" / "memory.db").resolve()
        with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            with self.assertRaisesRegex(ValueError, "^legacy_path_rejected$"):
                self._build(memory_db_path=str(self.legacy_db))
            connect.assert_not_called()
        self.assertFalse(fresh_default.exists())
        self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(),
                         self.legacy_hash)

    def test_default_path_is_refused_if_config_identifies_it_as_legacy(self):
        default_path = (self.local_app_data / "spheribot" /
                        "agent-memory-v1" / "memory.db").resolve()
        default_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(default_path)
        try:
            conn.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
            conn.execute("INSERT INTO sentinel VALUES ('synthetic-default-legacy')")
            conn.commit()
        finally:
            conn.close()
        default_hash = hashlib.sha256(default_path.read_bytes()).hexdigest()
        config_data = self._config_data()
        config_data["memory"]["db_path"] = str(default_path)
        with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            with self.assertRaisesRegex(ValueError, "^legacy_path_rejected$"):
                service.build_service(self._config(), config_data=config_data)
            connect.assert_not_called()
        self.assertEqual(hashlib.sha256(default_path.read_bytes()).hexdigest(), default_hash)
        self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(),
                         self.legacy_hash)

    def test_deployment_override_can_select_a_different_fresh_path(self):
        project = self.root / "deployment-project"
        project.mkdir()
        selected = self.root / "deployment-selected" / "memory.db"
        (project / "agent_runtime.local.json").write_text(json.dumps({
            "memory_mode": "fresh", "memory_db_path": str(selected),
        }), encoding="utf-8")
        built = self._build(project_dir=project)
        thread = self._start_http_only(built)
        try:
            self.assertEqual(Path(built.config.memory_db_path), selected.resolve())
            self.assertTrue(selected.is_file())
            self.assertTrue(built.get("memory").migrated)
            self.assertEqual(Path(built.objects["config"]["memory"]["db_path"]),
                             selected.resolve())
            self.assertEqual(hashlib.sha256(self.legacy_db.read_bytes()).hexdigest(),
                             self.legacy_hash)
        finally:
            self._stop_http_only(built, thread)

    def test_face_registry_creates_only_its_missing_parent(self):
        runtime_file = self.root / "face-runtime.json"
        model_root = self.root / "synthetic-face-models"
        model_root.mkdir()
        runtime_file.write_text(json.dumps({
            "python_exe": sys.executable,
            "model_root": str(model_root),
            "skip_hash": True,
            "intra_op_threads": 1,
            "inter_op_threads": 1,
        }), encoding="utf-8")
        registry_path = self.root / "nested-face" / "registry" / "faces.db"
        cfg = service.ServiceConfig(
            config_path=str(self.root / "synthetic-config.json"),
            project_dir=str(self.root), enable_face=True, enable_memory=False,
            face_runtime_file=str(runtime_file), face_db_path=str(registry_path),
        )
        built = service.Service(cfg)
        result = built._build_face({})
        self.assertTrue(registry_path.parent.is_dir())
        self.assertTrue(registry_path.is_file())
        worker = result["face_client"]
        self.assertIsNone(worker._proc)
        self.assertEqual(result["face_registry"].count_persons(), 0)
        result["face_registry"].close()
        worker.close()

        existing_path = self.root / "existing-face" / "registry.db"
        existing_path.parent.mkdir()
        existing = face_registry.FaceRegistry(str(existing_path))
        angles = face_registry.DEFAULT_REQUIRED_ANGLES
        samples = []
        for index, angle in enumerate(angles):
            vector = [0.0] * face_registry.DEFAULT_EMBEDDING_DIM
            vector[index] = 1.0
            samples.append(face_registry.EnrollmentSample(
                angle=angle, embedding=vector, captured_at=float(index + 1)))
        existing.enroll_person("Synthetic Registry Person", samples,
                               person_id="synthetic-person", created_at=1.0)
        existing.close()
        before = hashlib.sha256(existing_path.read_bytes()).hexdigest()
        cfg.face_db_path = str(existing_path)
        reopened = service.Service(cfg)._build_face({})
        self.assertEqual(reopened["face_registry"].count_persons(), 1)
        reopened["face_registry"].close()
        reopened["face_client"].close()
        self.assertEqual(hashlib.sha256(existing_path.read_bytes()).hexdigest(), before)

    def test_face_registry_parent_failure_is_fixed_and_nonfatal(self):
        runtime_file = self.root / "face-runtime.json"
        model_root = self.root / "synthetic-face-models"
        model_root.mkdir()
        runtime_file.write_text(json.dumps({
            "python_exe": sys.executable, "model_root": str(model_root),
            "skip_hash": True,
        }), encoding="utf-8")
        blocker = self.root / "not-a-directory"
        blocker.write_text("synthetic", encoding="utf-8")
        cfg = service.ServiceConfig(
            config_path=str(self.root / "synthetic-config.json"),
            project_dir=str(self.root), enable_face=True, enable_memory=False,
            face_runtime_file=str(runtime_file),
            face_db_path=str(blocker / "registry.db"),
        )
        built = service.Service(cfg)
        self.assertEqual(built._build_face({}), {})
        self.assertEqual(built.reasons.get("face"), "registry_parent_unavailable")


if __name__ == "__main__":
    unittest.main()
