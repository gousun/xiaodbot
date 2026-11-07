"""Windows CurrentUser DPAPI storage for Cloudflare credentials.

Importing this module performs no I/O. Plaintext credentials exist only in memory.
"""
from __future__ import annotations

import argparse
import ctypes
import getpass
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol

ACCOUNT_ENV = "CLOUDFLARE_ACCOUNT_ID"
TOKEN_ENV = "CLOUDFLARE_API_TOKEN"
MAX_STORE_BYTES = 16 * 1024
MAX_TOKEN_BYTES = 8 * 1024
_ACCOUNT_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_DEFAULT_RELATIVE = Path("spheribot") / "secrets" / "cloudflare.dpapi"


class CredentialError(Exception):
    """A fixed error code that never embeds secret or path data."""

    _CODES = {
        "not_configured", "incomplete_environment", "invalid_environment",
        "invalid_account_id", "invalid_token", "store_too_large",
        "store_read_failed", "store_write_failed", "store_invalid",
        "dpapi_unavailable", "dpapi_protect_failed", "dpapi_unprotect_failed",
    }

    def __init__(self, code: str) -> None:
        self.code = code if code in self._CODES else "store_invalid"
        super().__init__(self.code)


@dataclass(frozen=True)
class CloudflareCredentials:
    account_id: str
    token: str = field(repr=False)


class DpapiBackend(Protocol):
    def protect(self, plaintext: bytes) -> bytes: ...
    def unprotect(self, ciphertext: bytes) -> bytes: ...


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


class WindowsCurrentUserDpapi:
    """Thin CryptProtectData/UnprotectData wrapper, UI forbidden."""

    CRYPTPROTECT_UI_FORBIDDEN = 0x1

    @staticmethod
    def _libraries():
        if os.name != "nt":
            raise CredentialError("dpapi_unavailable")
        try:
            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            return crypt32, kernel32
        except Exception:
            raise CredentialError("dpapi_unavailable") from None

    @staticmethod
    def _input_blob(data: bytes):
        buffer = ctypes.create_string_buffer(data, len(data))
        blob = _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
        return buffer, blob

    def protect(self, plaintext: bytes) -> bytes:
        crypt32, kernel32 = self._libraries()
        buffer, source = self._input_blob(plaintext)
        output = _DATA_BLOB()
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), ctypes.c_wchar_p,
            ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = ctypes.c_int
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), "Spheribot Cloudflare credentials",
            None, None, None, self.CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(output),
        )
        _ = buffer
        if not ok:
            if output.pbData:
                kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))
            raise CredentialError("dpapi_protect_failed")
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            if output.pbData:
                kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))

    def unprotect(self, ciphertext: bytes) -> bytes:
        crypt32, kernel32 = self._libraries()
        buffer, source = self._input_blob(ciphertext)
        output = _DATA_BLOB()
        description = ctypes.c_wchar_p()
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(ctypes.c_wchar_p),
            ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = ctypes.c_int
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), ctypes.byref(description), None, None, None,
            self.CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
        )
        _ = buffer
        if not ok:
            if output.pbData:
                kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))
            if description.value:
                kernel32.LocalFree(ctypes.cast(description, ctypes.c_void_p))
            raise CredentialError("dpapi_unprotect_failed")
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            if output.pbData:
                kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))
            if description.value:
                kernel32.LocalFree(ctypes.cast(description, ctypes.c_void_p))


def default_store_path(*, environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    local = env.get("LOCALAPPDATA")
    if not isinstance(local, str) or not local:
        raise CredentialError("store_read_failed")
    return Path(local) / _DEFAULT_RELATIVE


def _validate_account(account_id: Any, code: str = "invalid_account_id") -> str:
    if not isinstance(account_id, str) or not _ACCOUNT_RE.fullmatch(account_id):
        raise CredentialError(code)
    return account_id


def _validate_token(token: Any, code: str = "invalid_token") -> str:
    if (not isinstance(token, str) or not token or
            any(char.isspace() for char in token)):
        raise CredentialError(code)
    try:
        encoded = token.encode("utf-8", errors="strict")
    except UnicodeError:
        raise CredentialError(code) from None
    if len(encoded) > MAX_TOKEN_BYTES:
        raise CredentialError(code)
    return token


def _credentials_from_plaintext(raw: bytes) -> CloudflareCredentials:
    if len(raw) > MAX_STORE_BYTES:
        raise CredentialError("store_too_large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise CredentialError("store_invalid") from None
    if not isinstance(payload, dict) or set(payload) != {"account_id", "token"}:
        raise CredentialError("store_invalid")
    try:
        account_id = _validate_account(payload["account_id"], "store_invalid")
        token = _validate_token(payload["token"], "store_invalid")
    except CredentialError:
        raise CredentialError("store_invalid") from None
    return CloudflareCredentials(account_id=account_id, token=token)


def save_credentials(account_id: str, token: str, *, path: str | os.PathLike[str] | None = None,
                     dpapi: DpapiBackend | None = None,
                     environ: Mapping[str, str] | None = None) -> None:
    account_id = _validate_account(account_id)
    token = _validate_token(token)
    target = Path(path) if path is not None else default_store_path(environ=environ)
    plaintext = json.dumps({"account_id": account_id, "token": token},
                           ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(plaintext) > MAX_STORE_BYTES:
        raise CredentialError("store_too_large")
    backend = dpapi if dpapi is not None else WindowsCurrentUserDpapi()
    try:
        ciphertext = backend.protect(plaintext)
    except CredentialError:
        raise
    except Exception:
        raise CredentialError("dpapi_protect_failed") from None
    if not isinstance(ciphertext, bytes) or not ciphertext or len(ciphertext) > MAX_STORE_BYTES:
        raise CredentialError("store_too_large")
    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".cloudflare-", suffix=".tmp", dir=str(target.parent))
        temp_path = Path(temp_name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(ciphertext)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, target)
    except CredentialError:
        raise
    except Exception:
        raise CredentialError("store_write_failed") from None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                pass


def _load_file(path: Path, backend: DpapiBackend) -> CloudflareCredentials:
    try:
        with path.open("rb") as stream:
            ciphertext = stream.read(MAX_STORE_BYTES + 1)
    except FileNotFoundError:
        raise CredentialError("not_configured") from None
    except Exception:
        raise CredentialError("store_read_failed") from None
    if len(ciphertext) > MAX_STORE_BYTES:
        raise CredentialError("store_too_large")
    try:
        plaintext = backend.unprotect(ciphertext)
    except CredentialError as exc:
        if exc.code == "dpapi_unavailable":
            raise
        raise CredentialError("store_invalid") from None
    except Exception:
        raise CredentialError("store_invalid") from None
    return _credentials_from_plaintext(plaintext)


def get_credentials(*, path: str | os.PathLike[str] | None = None,
                    dpapi: DpapiBackend | None = None,
                    environ: Mapping[str, str] | None = None) -> CloudflareCredentials:
    env = os.environ if environ is None else environ
    has_account = ACCOUNT_ENV in env
    has_token = TOKEN_ENV in env
    if has_account or has_token:
        if not (has_account and has_token):
            raise CredentialError("incomplete_environment")
        try:
            account_id = _validate_account(env.get(ACCOUNT_ENV), "invalid_environment")
            token = _validate_token(env.get(TOKEN_ENV), "invalid_environment")
        except CredentialError:
            raise CredentialError("invalid_environment") from None
        return CloudflareCredentials(account_id=account_id, token=token)
    target = Path(path) if path is not None else default_store_path(environ=env)
    backend = dpapi if dpapi is not None else WindowsCurrentUserDpapi()
    return _load_file(target, backend)


def credential_status(*, path: str | os.PathLike[str] | None = None,
                      dpapi: DpapiBackend | None = None,
                      environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    try:
        credentials = get_credentials(path=path, dpapi=dpapi, environ=environ)
        _ = credentials
        source = "environment" if (
            environ if environ is not None else os.environ
        ).get(ACCOUNT_ENV) is not None else "dpapi"
        return {"configured": True, "source": source, "error_code": None}
    except CredentialError as exc:
        env = environ if environ is not None else os.environ
        source = "environment" if ACCOUNT_ENV in env or TOKEN_ENV in env else "dpapi"
        if exc.code == "not_configured":
            source = "none"
        return {"configured": False, "source": source, "error_code": exc.code}


def _cli() -> int:
    parser = argparse.ArgumentParser(prog="windows_cloud_credentials")
    sub = parser.add_subparsers(dest="command", required=True)
    set_parser = sub.add_parser("set")
    set_parser.add_argument("--account-id", required=True)
    sub.add_parser("check")
    args = parser.parse_args()
    try:
        if args.command == "set":
            account_id = _validate_account(args.account_id)
            token = getpass.getpass("Cloudflare API token (hidden): ")
            save_credentials(account_id, token)
            print(json.dumps({"configured": True, "source": "dpapi", "error_code": None}))
            return 0
        result = credential_status()
        print(json.dumps(result, separators=(",", ":")))
        return 0 if result["configured"] else 1
    except CredentialError as exc:
        print(json.dumps({"configured": False, "source": "none", "error_code": exc.code},
                         separators=(",", ":")))
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
