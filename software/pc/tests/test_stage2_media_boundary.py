import base64
import json
import unittest

from decision_cloudflare import CloudflareClefAdapter
from run_trial import BudgetedClefAdapter


class _Response:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self._payload


class _FakeOpener:
    def __init__(self):
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        response = {
            "success": True,
            "result": {
                "model": "clef-flash",
                "answers": {
                    "route": {
                        "type": "choice",
                        "choice": "use_camera",
                        "probabilities": {"chat": 0.1, "use_camera": 0.9},
                        "confidence": 0.8,
                    }
                },
                "usage": {"input_tokens": 3, "output_tokens": 0},
            },
            "errors": [],
            "messages": [],
        }
        return _Response(json.dumps(response).encode("utf-8"))


class MediaBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.opener = _FakeOpener()
        self.questions = {
            "route": {
                "type": "choice",
                "instructions": "Choose a route.",
                "criteria": {"chat": "Conversation", "use_camera": "Visual answer"},
            }
        }

        def factory(timeout):
            return CloudflareClefAdapter(
                "0123456789abcdef0123456789abcdef",
                timeout_sec=timeout,
                opener=self.opener,
                token_provider=lambda: "synthetic-token",
            )

        self.adapter = BudgetedClefAdapter(
            "0123456789abcdef0123456789abcdef",
            token_provider=lambda: "synthetic-token",
            inner_factory=factory,
        )

    def _request_body(self):
        request, _timeout = self.opener.requests[-1]
        return json.loads(request.data.decode("utf-8"))

    def test_frame_bytes_become_cloudflare_jpeg_mapping(self):
        image = b"\xff\xd8synthetic-jpeg\xff\xd9"
        result = self.adapter.decide(
            {"awake": True}, self.questions, images=[image], timeout=1.0
        )
        self.assertEqual(result.answers["route"]["choice"], "use_camera")
        self.assertEqual(
            self._request_body()["images"],
            [{"content_type": "image/jpeg", "base64": base64.b64encode(image).decode("ascii")}],
        )

    def test_existing_data_uri_is_preserved(self):
        image = b"\xff\xd8synthetic-jpeg\xff\xd9"
        uri = "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii")
        self.adapter.decide({"awake": True}, self.questions, images=[uri])
        self.assertEqual(self._request_body()["images"], [uri])

    def test_existing_mapping_is_preserved(self):
        image = b"\xff\xd8synthetic-jpeg\xff\xd9"
        item = {"content_type": "image/jpeg", "base64": base64.b64encode(image).decode("ascii")}
        self.adapter.decide({"awake": True}, self.questions, images=[item])
        self.assertEqual(self._request_body()["images"], [item])


if __name__ == "__main__":
    unittest.main()
