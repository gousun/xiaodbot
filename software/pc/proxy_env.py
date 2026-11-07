"""Small stdlib-only proxy environment compatibility helpers."""
from __future__ import annotations

import os
from typing import MutableMapping


_PROXY_VARIABLES = (
    "ALL_PROXY", "all_proxy",
    "HTTP_PROXY", "http_proxy",
    "HTTPS_PROXY", "https_proxy",
)
_DIRECT_PROXY_VARIABLES = _PROXY_VARIABLES + ("FTP_PROXY", "ftp_proxy")
_SOCKS_ALIAS = "socks://"
_SUPPORTED_SOCKS_SCHEME = "socks5://"


def normalize_socks_proxy_env(
    env: MutableMapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Rewrite only the legacy ``socks://`` prefix to httpx-compatible socks5.

    The returned tuple contains variable names only, so callers can log the
    change without exposing proxy addresses or credentials.
    """
    target = os.environ if env is None else env
    changed: list[str] = []
    for name in _PROXY_VARIABLES:
        value = target.get(name)
        if isinstance(value, str) and value[:len(_SOCKS_ALIAS)].lower() == _SOCKS_ALIAS:
            target[name] = _SUPPORTED_SOCKS_SCHEME + value[len(_SOCKS_ALIAS):]
            changed.append(name)
    return tuple(changed)


def configure_direct_network_env(
    env: MutableMapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Remove process proxy settings and force bypass for direct networking.

    The returned tuple contains changed variable names only; proxy URLs and
    any embedded credentials are never returned to callers for logging.
    """
    target = os.environ if env is None else env
    changed: list[str] = []
    for name in _DIRECT_PROXY_VARIABLES:
        if name in target:
            del target[name]
            changed.append(name)
    for name in ("NO_PROXY", "no_proxy"):
        if target.get(name) != "*":
            target[name] = "*"
            changed.append(name)
    return tuple(changed)
