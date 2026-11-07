from __future__ import annotations

import base64
import io
import json
import os
import urllib.error
import unittest
from unittest.mock import patch

from decision_cloudflare import (
    ACCOUNT_ENV,
    TOKEN_ENV,
    CloudflareClefAdapter,
    DecisionCloudflareError,
    _NoRedirect,
    build_choice_question,
    build_future_route_questions,
    build_noul_question,
    build_score_question,
)


class _Response:
    def __init__(self, payload, status=200):
        self._payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.status = status
        self.read_limit = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit):
        self.read_limit = limit
        return self._payload[:limit]


class _Opener:
    def __init__(self, response):
        self.response = response
        self.request = None
        self.timeout = None

    def open(self, request, timeout):
        self.request, self.timeout = request, timeout
        return self.response


class CloudflareClefAdapterTests(unittest.TestCase):
    account_id = "0123456789abcdef0123456789abcdef"

    def setUp(self):
        self.questions = {
            "camera": build_noul_question("Is a fresh camera image needed?"),
            "route": build_choice_question("Choose a suggested route.", {
                "camera": "Use camera context", "chat": "Reply without action",
                "motion": "Ask a separate policy to consider motion",
            }),
            "urgency": build_score_question("Rate urgency.", [
                "Unneeded", "Optional", "Required",
            ]),
        }
        self.envelope = {
            "result": {
                "model": "clef-flash",
                "answers": {
                    "camera": {"type": "noul", "noul": 0.8806},
                    "route": {"type": "choice", "choice": "camera",
                              "probabilities": {"camera": 0.9533, "chat": 0.036,
                                                "motion": 0.0107},
                              "confidence": 0.8652},
                    "urgency": {"type": "score", "score": 1.8173,
                                "legend": {"0": "Unneeded", "1": "Optional",
                                           "2": "Required"},
                                "probabilities": {"0": 0.0565, "1": 0.0698,
                                                  "2": 0.8737},
                                "confidence": 0.6572},
                },
                "usage": {"input_tokens": 332, "output_tokens": 0},
            },
            "success": True,
            "errors": [],
            "messages": [],
        }

    def _invoke(self, envelope=None, *, state="synthetic state", questions=None):
        response = _Response(self.envelope if envelope is None else envelope)
        opener = _Opener(response)
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
            adapter = CloudflareClefAdapter(self.account_id, timeout_sec=99, opener=opener)
            result = adapter.decide(state, self.questions if questions is None else questions)
        return result, opener, response

    def test_realistic_typed_response_validates_without_assuming_confidence_is_max(self):
        result, opener, response = self._invoke()
        self.assertEqual(result.model, "clef-flash")
        self.assertAlmostEqual(result.answers["camera"]["noul"], 0.8806)
        self.assertEqual(result.answers["route"]["choice"], "camera")
        self.assertAlmostEqual(result.answers["route"]["confidence"], 0.8652)
        self.assertNotEqual(result.answers["route"]["confidence"],
                            max(result.answers["route"]["probabilities"].values()))
        self.assertAlmostEqual(result.answers["urgency"]["score"], 1.8173)
        self.assertEqual(result.usage, {"input_tokens": 332, "output_tokens": 0})
        self.assertEqual(opener.timeout, 30.0)
        self.assertEqual(response.read_limit, 1024 * 1024 + 1)

    def test_request_uses_model_endpoint_env_token_and_typed_payload(self):
        _result, opener, _response = self._invoke()
        self.assertEqual(opener.request.full_url,
                         "https://api.cloudflare.com/client/v4/accounts/"
                         f"{self.account_id}/ai/run/@cf/cloudflare/clef-flash")
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer synthetic-token")
        body = json.loads(opener.request.data)
        self.assertEqual(body["model"], "clef-flash")
        self.assertEqual(body["state"], "synthetic state")
        self.assertEqual(body["questions"], self.questions)
        self.assertNotIn("images", body)

    def test_from_env_reads_account_and_missing_token_is_safe(self):
        with patch.dict(os.environ, {ACCOUNT_ENV: self.account_id}, clear=False):
            adapter = CloudflareClefAdapter.from_env(opener=_Opener(_Response(self.envelope)))
        with patch.dict(os.environ, {ACCOUNT_ENV: self.account_id}, clear=False):
            os.environ.pop(TOKEN_ENV, None)
            with self.assertRaises(DecisionCloudflareError) as caught:
                adapter.decide("synthetic", self.questions)
        self.assertEqual(str(caught.exception), "cloudflare_not_configured")
        self.assertNotIn("synthetic-token", repr(adapter))

    def test_no_redirect_handler_rejects_redirects(self):
        handler = _NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {},
                                                   "https://attacker.invalid/"))

    def test_typed_question_validation_and_future_builder(self):
        self.assertEqual(build_noul_question("yes?"), {"type": "noul", "instructions": "yes?"})
        self.assertEqual(build_score_question("rate", ["low", "high"])["criteria"],
                         ["low", "high"])
        route_questions = build_future_route_questions()
        self.assertEqual(route_questions["route"]["type"], "choice")
        self.assertEqual(set(route_questions["route"]["criteria"]), {
            "chat", "use_camera", "plan_action", "end_session", "no_action", "defer"})
        self.assertNotIn("memory_query", route_questions["route"]["criteria"])
        self.assertIn("memory_query", build_future_route_questions(include_memory=True)[
            "route"]["criteria"])
        self.assertTrue(all("args" not in question for question in route_questions.values()))
        bad = {"route": {"type": "choice", "instructions": "x", "criteria": {"only": "one"}}}
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
            with self.assertRaises(DecisionCloudflareError) as caught:
                CloudflareClefAdapter(self.account_id, opener=_Opener(_Response(self.envelope))).decide(
                    "state", bad)
        self.assertEqual(str(caught.exception), "cloudflare_invalid_request")

    def test_images_accept_embedded_base64_and_reject_remote_urls(self):
        image = base64.b64encode(b"synthetic-png-bytes").decode("ascii")
        envelope = {**self.envelope}
        response = _Response(envelope)
        opener = _Opener(response)
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
            CloudflareClefAdapter(self.account_id, opener=opener).decide(
                "synthetic", self.questions,
                images=[{"content_type": "image/png", "base64": image}],
            )
        self.assertEqual(json.loads(opener.request.data)["images"], [
            {"content_type": "image/png", "base64": image},
        ])
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
            with self.assertRaises(DecisionCloudflareError):
                CloudflareClefAdapter(self.account_id, opener=opener).decide(
                    "synthetic", self.questions, images=["https://example.invalid/image.jpg"])
        for media_type in ([], {}):
            with self.subTest(media_type=media_type), patch.dict(
                    os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
                with self.assertRaises(DecisionCloudflareError) as caught:
                    CloudflareClefAdapter(self.account_id, opener=opener).decide(
                        "synthetic", self.questions,
                        images=[{"content_type": media_type, "base64": image}])
                self.assertEqual(str(caught.exception), "cloudflare_invalid_request")

    def test_invalid_envelopes_probabilities_and_allowed_options_are_rejected(self):
        invalid = []
        bad = json.loads(json.dumps(self.envelope))
        bad["result"]["answers"]["route"]["choice"] = "unlisted"
        invalid.append(bad)
        bad = json.loads(json.dumps(self.envelope))
        bad["result"]["answers"]["camera"]["noul"] = float("nan")
        invalid.append(bad)
        bad = json.loads(json.dumps(self.envelope))
        bad["result"]["answers"]["route"]["probabilities"]["chat"] = 0.5
        invalid.append(bad)
        invalid.append({"success": False, "errors": [{"message": "secret"}], "result": {}})
        bad = json.loads(json.dumps(self.envelope))
        bad["result"]["model"] = ["not", "a", "model"]
        invalid.append(bad)
        bad = json.loads(json.dumps(self.envelope))
        bad["result"]["answers"]["route"]["choice"] = {"not": "hashable"}
        invalid.append(bad)
        bad = json.loads(json.dumps(self.envelope))
        bad["result"]["answers"]["urgency"]["legend"]["1"] = "unrequested description"
        invalid.append(bad)
        for envelope in invalid:
            with self.subTest(envelope=envelope), patch.dict(
                    os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
                with self.assertRaises(DecisionCloudflareError) as caught:
                    CloudflareClefAdapter(self.account_id, opener=_Opener(_Response(envelope))).decide(
                        "synthetic", self.questions)
                self.assertIn(str(caught.exception), {
                    "cloudflare_response_invalid", "cloudflare_api_error"})

    def test_redirect_http_and_transport_errors_expose_only_fixed_codes(self):
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-secret"}, clear=False):
            adapter = CloudflareClefAdapter(self.account_id,
                                             opener=lambda *_a, **_k: (_ for _ in ()).throw(
                                                 OSError("synthetic-secret detail")))
            with self.assertRaises(DecisionCloudflareError) as caught:
                adapter.decide("synthetic", self.questions)
        self.assertEqual(str(caught.exception), "cloudflare_transport_error")
        self.assertNotIn("synthetic-secret", str(caught.exception))

        for status, expected in ((302, "cloudflare_redirect_rejected"),
                                 (401, "cloudflare_unauthorized"),
                                 (403, "cloudflare_forbidden"),
                                 (429, "cloudflare_rate_limited")):
            with self.subTest(status=status), patch.dict(
                    os.environ, {TOKEN_ENV: "synthetic-secret"}, clear=False):
                response = _Response({"private": "body must not escape"}, status=status)
                adapter = CloudflareClefAdapter(self.account_id, opener=_Opener(response))
                with self.assertRaises(DecisionCloudflareError) as caught:
                    adapter.decide("synthetic", self.questions)
                self.assertEqual(str(caught.exception), expected)
                self.assertIsNone(caught.exception.__context__)
                self.assertIsNone(caught.exception.__cause__)
                self.assertIsNone(response.read_limit)

        for status, expected in ((302, "cloudflare_redirect_rejected"),
                                 (401, "cloudflare_unauthorized"),
                                 (403, "cloudflare_forbidden"),
                                 (429, "cloudflare_rate_limited"),
                                 (500, "cloudflare_http_error")):
            error = urllib.error.HTTPError(
                "https://api.cloudflare.invalid/private", status, "private message",
                {}, io.BytesIO(b"private response body"))
            with self.subTest(http_error=status), patch.dict(
                    os.environ, {TOKEN_ENV: "synthetic-secret"}, clear=False):
                adapter = CloudflareClefAdapter(self.account_id,
                    opener=lambda *_a, _error=error, **_k: (_ for _ in ()).throw(_error))
                with self.assertRaises(DecisionCloudflareError) as caught:
                    adapter.decide("synthetic", self.questions)
                self.assertEqual(str(caught.exception), expected)
                self.assertIsNone(caught.exception.__context__)
                self.assertIsNone(caught.exception.__cause__)
                self.assertNotIn("private response body", repr(caught.exception))
                self.assertNotIn("synthetic-secret", repr(caught.exception))

        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-secret"}, clear=False):
            adapter = CloudflareClefAdapter(self.account_id,
                                             opener=lambda *_a, **_k: (_ for _ in ()).throw(
                                                 TimeoutError("secret timeout body")))
            with self.assertRaises(DecisionCloudflareError) as caught:
                adapter.decide("synthetic", self.questions)
        self.assertEqual(str(caught.exception), "cloudflare_timeout")
        self.assertIsNone(caught.exception.__context__)

        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-secret"}, clear=False):
            adapter = CloudflareClefAdapter(self.account_id,
                opener=lambda *_a, **_k: (_ for _ in ()).throw(
                    urllib.error.URLError(TimeoutError("private timeout detail"))))
            with self.assertRaises(DecisionCloudflareError) as caught:
                adapter.decide("synthetic", self.questions)
        self.assertEqual(str(caught.exception), "cloudflare_timeout")
        self.assertIsNone(caught.exception.__context__)

    def test_oversized_response_is_rejected_without_parsing(self):
        response = _Response({"oversized": "x" * (1024 * 1024 + 100)})
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-token"}, clear=False):
            adapter = CloudflareClefAdapter(self.account_id, opener=_Opener(response))
            with self.assertRaises(DecisionCloudflareError) as caught:
                adapter.decide("synthetic", self.questions)
        self.assertEqual(str(caught.exception), "cloudflare_response_invalid")
        self.assertEqual(response.read_limit, 1024 * 1024 + 1)

        malformed_question = {"route": {"type": [], "instructions": "synthetic"}}
        with patch.dict(os.environ, {TOKEN_ENV: "synthetic-secret"}, clear=False):
            with self.assertRaises(DecisionCloudflareError) as caught:
                CloudflareClefAdapter(self.account_id, opener=_Opener(_Response(self.envelope))).decide(
                    "synthetic", malformed_question)
        self.assertEqual(str(caught.exception), "cloudflare_invalid_request")


if __name__ == "__main__":
    unittest.main()
