from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from decision_cloudflare import (
    ACCOUNT_ENV, CloudflareClefAdapter, DecisionCloudflareError,
    build_noul_question,
)

ACCOUNT = "0123456789abcdef0123456789abcdef"


class Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *_args): return False
    def read(self, _limit):
        return (b'{"success":true,"errors":[],"result":{"model":"clef-flash",'
                b'"answers":{"q":{"type":"noul","noul":0.7}},'
                b'"usage":{"input_tokens":1,"output_tokens":0}}}')


class Opener:
    def __init__(self): self.request = None
    def open(self, request, timeout):
        self.request = request
        return Response()


class TokenProviderTests(unittest.TestCase):
    def test_injected_provider_supplies_token_without_environment(self):
        opener = Opener()
        with patch.dict(os.environ, {}, clear=True):
            adapter = CloudflareClefAdapter(ACCOUNT, opener=opener,
                                            token_provider=lambda: "synthetic-token")
            result = adapter.decide("synthetic", {"q": build_noul_question("Decide")})
        self.assertAlmostEqual(result.answers["q"]["noul"], 0.7)
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer synthetic-token")

    def test_provider_failure_is_fixed_safe_error(self):
        def failed_provider():
            raise RuntimeError("synthetic-provider-secret")
        with patch.dict(os.environ, {}, clear=True):
            adapter = CloudflareClefAdapter(ACCOUNT, opener=Opener(), token_provider=failed_provider)
            with self.assertRaises(DecisionCloudflareError) as caught:
                adapter.decide("synthetic", {"q": build_noul_question("Decide")})
        self.assertEqual(caught.exception.code, "cloudflare_not_configured")
        self.assertEqual(str(caught.exception), "cloudflare_not_configured")
        self.assertNotIn("synthetic-provider-secret", repr(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)


if __name__ == "__main__":
    unittest.main()
