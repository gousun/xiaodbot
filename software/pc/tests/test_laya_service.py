import json
import threading
import urllib.error
import urllib.request
import unittest

import laya_service


class Router:
    loaded = ["multilingual"]
    device = "cpu"

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def predict(self, state, questions, **kwargs):
        self.started.set()
        self.release.wait(2)
        return {"answers": {}, "routing": {}}


class LayaServiceTests(unittest.TestCase):
    def setUp(self):
        self.router = Router()
        self.server = laya_service.LayaService(("127.0.0.1", 0), self.router, None)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.router.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def post(self):
        request = urllib.request.Request(self.base + "/decide", data=json.dumps({
            "state": "test", "questions": {"q": {"type": "noul", "instructions": "test"}}
        }).encode(), headers={"Content-Type": "application/json"}, method="POST")
        return urllib.request.urlopen(request, timeout=2)

    def test_health_distinguishes_router_and_embed_readiness(self):
        self.server.ready = False
        self.server.warmup_status = "failed"
        self.server.warmup_error = "warmup error"
        with urllib.request.urlopen(self.base + "/health") as response:
            data = json.loads(response.read())
        self.assertFalse(data["ok"])
        self.assertFalse(data["ready"])
        self.assertFalse(data["embed_ready"])
        self.assertEqual(data["warmup_status"], "failed")
        self.assertEqual(data["warmup_error"], "warmup error")

    def test_concurrent_inference_gets_busy_response(self):
        first_errors = []

        def first():
            try:
                with self.post():
                    pass
            except Exception as exc:
                first_errors.append(exc)

        worker = threading.Thread(target=first)
        worker.start()
        self.assertTrue(self.router.started.wait(1))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post()
        self.assertEqual(caught.exception.code, 503)
        self.router.release.set()
        worker.join(timeout=2)
        self.assertEqual(first_errors, [])


if __name__ == "__main__":
    unittest.main()
