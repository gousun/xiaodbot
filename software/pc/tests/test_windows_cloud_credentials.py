from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import windows_cloud_credentials as creds

ACCOUNT = "0123456789abcdef0123456789abcdef"
TOKEN = "synthetic-token-not-a-real-secret"


class FakeDpapi:
    def protect(self, plaintext: bytes) -> bytes:
        return b"fake-dpapi:" + bytes(value ^ 0xA5 for value in plaintext)

    def unprotect(self, ciphertext: bytes) -> bytes:
        prefix = b"fake-dpapi:"
        if not ciphertext.startswith(prefix):
            raise ValueError("synthetic decrypt failure")
        return bytes(value ^ 0xA5 for value in ciphertext[len(prefix):])


class CredentialTests(unittest.TestCase):
    def test_env_pair_has_priority_and_repr_hides_token(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cloudflare.dpapi"
            creds.save_credentials(ACCOUNT, "file-token", path=path, dpapi=FakeDpapi(),
                                  environ={"LOCALAPPDATA": temp})
            with patch.dict(os.environ, {
                creds.ACCOUNT_ENV: ACCOUNT,
                creds.TOKEN_ENV: TOKEN,
            }, clear=True):
                loaded = creds.get_credentials(path=path, dpapi=FakeDpapi())
                self.assertEqual(loaded.token, TOKEN)
                self.assertNotIn(TOKEN, repr(loaded))
                self.assertEqual(creds.credential_status(path=path, dpapi=FakeDpapi()),
                                 {"configured": True, "source": "environment", "error_code": None})

    def test_incomplete_env_never_mixes_with_dpapi_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cloudflare.dpapi"
            creds.save_credentials(ACCOUNT, "file-token", path=path, dpapi=FakeDpapi())
            with patch.dict(os.environ, {creds.ACCOUNT_ENV: ACCOUNT}, clear=True):
                with self.assertRaises(creds.CredentialError) as caught:
                    creds.get_credentials(path=path, dpapi=FakeDpapi())
                self.assertEqual(caught.exception.code, "incomplete_environment")

    def test_fake_dpapi_atomic_round_trip_and_ciphertext_only(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "nested" / "cloudflare.dpapi"
            with patch.dict(os.environ, {}, clear=True):
                creds.save_credentials(ACCOUNT, TOKEN, path=path, dpapi=FakeDpapi())
                ciphertext = path.read_bytes()
                self.assertIn(b"fake-dpapi:", ciphertext)
                self.assertNotIn(TOKEN.encode(), ciphertext)
                loaded = creds.get_credentials(path=path, dpapi=FakeDpapi())
                self.assertEqual((loaded.account_id, loaded.token), (ACCOUNT, TOKEN))
                self.assertEqual(creds.credential_status(path=path, dpapi=FakeDpapi()),
                                 {"configured": True, "source": "dpapi", "error_code": None})

    @unittest.skipUnless(os.name == "nt", "Windows CurrentUser DPAPI only")
    def test_real_current_user_dpapi_round_trip_with_synthetic_token(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cloudflare.dpapi"
            with patch.dict(os.environ, {}, clear=True):
                creds.save_credentials(ACCOUNT, TOKEN, path=path)
                ciphertext = path.read_bytes()
                self.assertNotIn(TOKEN.encode(), ciphertext)
                loaded = creds.get_credentials(path=path)
                self.assertEqual((loaded.account_id, loaded.token), (ACCOUNT, TOKEN))

    def test_invalid_token_and_status_are_fixed_and_redacted(self):
        with patch.dict(os.environ, {
            creds.ACCOUNT_ENV: ACCOUNT,
            creds.TOKEN_ENV: "synthetic token with whitespace",
        }, clear=True):
            status = creds.credential_status(path="unused.dpapi", dpapi=FakeDpapi())
            self.assertEqual(status, {
                "configured": False, "source": "environment", "error_code": "invalid_environment"
            })
            self.assertNotIn("token", status)
            with self.assertRaises(creds.CredentialError) as caught:
                creds.get_credentials(path="unused.dpapi", dpapi=FakeDpapi())
            self.assertEqual(str(caught.exception), "invalid_environment")
            self.assertNotIn("synthetic", repr(caught.exception))

    def test_oversized_ciphertext_is_rejected(self):
        class Backend:
            def unprotect(self, ciphertext):
                raise AssertionError("must reject size before decrypt")
            def protect(self, plaintext):
                return b"x" * (creds.MAX_STORE_BYTES + 1)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cloudflare.dpapi"
            with self.assertRaises(creds.CredentialError) as caught:
                creds.save_credentials(ACCOUNT, TOKEN, path=path, dpapi=Backend())
            self.assertEqual(caught.exception.code, "store_too_large")
            self.assertFalse(path.exists())
            path.write_bytes(b"x" * (creds.MAX_STORE_BYTES + 1))
            with self.assertRaises(creds.CredentialError) as caught:
                creds.get_credentials(path=path, dpapi=Backend())
            self.assertEqual(caught.exception.code, "store_too_large")


if __name__ == "__main__":
    unittest.main()
