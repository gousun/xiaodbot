from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import unittest

import one_click


class PropsScenario:
    mode = "disconnect"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            body = json.dumps({"data": [{"id": "xiaod-action"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/props" and self.server.scenario.mode == "disconnect":
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection.close()
            return
        if self.path == "/props":
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)


class ModelPropsUnavailableHttpTests(unittest.TestCase):
    def _run_scenario(self, mode: str) -> None:
        scenario = PropsScenario()
        scenario.mode = mode
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.scenario = scenario
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        spawned = []
        spec = one_click.ServiceSpec(
            name="local_model", argv=("synthetic-child",),
            host="127.0.0.1", port=server.server_port,
            health_path="/v1/models", expect_alias="xiaod-action",
            expect_model_path="C:/synthetic/model.gguf", props_path="/props")
        launcher = one_click.Launcher(
            popen=lambda *args, **kwargs: spawned.append(args) or object())
        try:
            status = launcher.probe_service(spec)
            self.assertEqual(status["state"], "unknown_occupant")
            self.assertFalse(status["reuse"])
            self.assertEqual(status["reason"], "model_identity_unavailable")
            result = launcher.start([spec])
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "port_conflict")
            self.assertEqual(spawned, [], "unknown occupant must not be launched over")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1.0)

    def test_matching_alias_with_props_disconnect_is_refused(self) -> None:
        self._run_scenario("disconnect")

    def test_matching_alias_with_props_http_unavailable_is_refused(self) -> None:
        self._run_scenario("http_unavailable")

    def test_non_mapping_props_result_is_refused(self) -> None:
        def probe(_host, _port, path):
            if path == "/v1/models":
                return {"data": [{"id": "xiaod-action"}]}
            return []

        spec = one_click.ServiceSpec(
            name="local_model", argv=("synthetic-child",), port=12345,
            health_path="/v1/models", expect_alias="xiaod-action",
            expect_model_path="C:/synthetic/model.gguf")
        status = one_click.Launcher(probe=probe).probe_service(spec)
        self.assertEqual(status["state"], "unknown_occupant")
        self.assertFalse(status["reuse"])
        self.assertEqual(status["reason"], "model_identity_unavailable")


if __name__ == "__main__":
    unittest.main(verbosity=2)
