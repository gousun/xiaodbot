"""Small, privacy-conscious local time and city context for reply prompts.

Location lookup is deliberately best-effort and asynchronous.  Prompt building
must never wait for an IP geolocation service to answer.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional
from urllib.request import ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_LOGGER = logging.getLogger(__name__)
_LOCATION_URL = "https://ipwho.is/?fields=success,country,country_code,region,city,timezone.id"
_MAX_RESPONSE_BYTES = 64 * 1024
_REQUEST_TIMEOUT_SECONDS = 4
_FAILURE_BACKOFF_INITIAL_SECONDS = 60
_FAILURE_BACKOFF_MAX_SECONDS = 60 * 60
_PROVIDER_CACHE_LIMIT = 64

_LOCAL_CLOCK_QUERY = re.compile(
    r"^(?:(?:请问|请告诉我|告诉我|帮我(?:看(?:一下)?|查(?:一下)?)|"
    r"(?:联网|上网)?(?:搜索|搜一下|查(?:一下)?)?)?)"
    r"(?:现在(?:是)?(?:什么时间|的时间|时间是多少|日期|几号(?:了)?|几月几[号日]|"
    r"几点(?:钟)?(?:了)?|星期几|周几)|现在时间|当前(?:本地)?时间|本地时间|本地日期|"
    r"(?:现在)?几点(?:钟)?(?:了)?|今天(?:是)?(?:几号(?:了)?|几月几[号日](?:了)?|日期|星期几|周几))"
    r"(?:呀|呢|啊)?$"
)


def local_time_query_kind(text: Any) -> Optional[str]:
    """Classify a direct question about this machine's current local clock.

    Exact-shape matching deliberately excludes historical/personal questions,
    schedules, translation requests, and questions about another place/timezone.
    """
    value = "" if text is None else " ".join(str(text).strip().split())
    value = value.strip("?？。！!，,")
    match = _LOCAL_CLOCK_QUERY.fullmatch(value)
    if not match:
        return None
    if any(term in value for term in ("时间", "几点")):
        return "time"
    if "星期" in value or "周几" in value or "周一" in value or "周二" in value or "周三" in value or "周四" in value or "周五" in value or "周六" in value or "周日" in value or "周天" in value:
        return "weekday"
    return "date"


def format_local_time_answer(snapshot: Mapping[str, Any], kind: str) -> str:
    """Answer a classified local-clock question from one clock snapshot."""
    weekday_names = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
    date_text = "{year}年{month:02d}月{day:02d}日".format(**snapshot)
    weekday = weekday_names[int(snapshot["weekday"]) - 1]
    if kind == "weekday":
        return f"今天是{weekday}。"
    if kind == "date":
        return f"今天是{date_text}。"
    return f"现在是{int(snapshot['hour'])}点{int(snapshot['minute']):02d}分。"


def _local_settings(config: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    if not isinstance(config, Mapping):
        return {}
    settings = config.get("local_context", config)
    return settings if isinstance(settings, Mapping) else {}


def _safe_text(value: Any, max_length: int = 100) -> str:
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())
    if not value or len(value) > max_length:
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    return value


def _fetch_location() -> Dict[str, str]:
    """Fetch only approved location labels; never retain address coordinates."""
    request = Request(
        _LOCATION_URL,
        headers={"Accept": "application/json", "User-Agent": "SpheriBot-local-context/1"},
        method="GET",
    )
    # An empty proxy map prevents ambient proxy settings from selecting a
    # different egress location.  The URL above is a fixed HTTPS endpoint.
    opener = build_opener(ProxyHandler({}))
    with opener.open(request, timeout=_REQUEST_TIMEOUT_SECONDS) as response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("location response too large")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise ValueError("location lookup unsuccessful")
    country = _safe_text(payload.get("country"))
    country_code = _safe_text(payload.get("country_code"), 8)
    region = _safe_text(payload.get("region"))
    city = _safe_text(payload.get("city"))
    if not city:
        raise ValueError("location response missing city")
    # Do not return the service's IP, latitude, longitude, or timezone fields.
    result = {"city": city}
    if country:
        result["country"] = country
    if country_code:
        result["country_code"] = country_code
    if region:
        result["region"] = region
    return result


class RuntimeContextProvider:
    """Provide a fresh local clock snapshot and cached approximate city."""

    def __init__(self, config: Optional[Mapping[str, Any]] = None):
        self._config = config if isinstance(config, Mapping) else {}
        self._lock = threading.RLock()
        self._location: Optional[Dict[str, str]] = None
        self._location_monotonic: Optional[float] = None
        self._location_observed_at: Optional[str] = None
        self._last_attempt_monotonic: Optional[float] = None
        self._last_attempt_failed = False
        self._failure_backoff_seconds = _FAILURE_BACKOFF_INITIAL_SECONDS
        self._failure_count = 0
        self._worker: Optional[threading.Thread] = None
        self._worker_active = False

    def _settings(self) -> Mapping[str, Any]:
        return _local_settings(self._config)

    def _network_enabled(self, settings: Mapping[str, Any]) -> bool:
        return settings.get("network_location_enabled", False) is True

    def _refresh_seconds(self, settings: Mapping[str, Any]) -> float:
        value = settings.get("location_refresh_sec", 3600)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 3600.0
        if value < 0 or value != value or value == float("inf"):
            return 3600.0
        return min(float(value), 30 * 24 * 60 * 60)

    def _clock_snapshot(self, settings: Mapping[str, Any]) -> Dict[str, Any]:
        configured_timezone = _safe_text(settings.get("timezone"), 100)
        tz = None
        timezone_source = "system_clock"
        if configured_timezone:
            try:
                tz = ZoneInfo(configured_timezone)
                timezone_source = "config"
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                tz = None
        now = datetime.now().astimezone() if tz is None else datetime.now(tz)
        zone_name = now.tzname() or "local"
        try:
            key = getattr(now.tzinfo, "key", None)
            if key:
                zone_name = key
            elif now.utcoffset() is not None:
                zone_name = f"UTC{now.strftime('%z')}"
        except (ValueError, OSError):
            pass
        return {
            "datetime": now.isoformat(timespec="seconds"),
            "year": now.year,
            "month": now.month,
            "day": now.day,
            "hour": now.hour,
            "minute": now.minute,
            "second": now.second,
            "weekday": now.isoweekday(),
            "weekday_name": now.strftime("%A"),
            "timezone": zone_name,
            "timezone_source": timezone_source,
            "time_source": "system_clock",
            "source": "system_clock",
        }

    def _request_location_if_due(self, settings: Mapping[str, Any], now_mono: float) -> None:
        if not self._network_enabled(settings):
            return
        refresh = self._refresh_seconds(settings)
        with self._lock:
            if self._worker_active:
                return
            if self._location_monotonic is not None:
                age = max(0.0, now_mono - self._location_monotonic)
                if age < refresh:
                    return
            if self._last_attempt_failed and self._last_attempt_monotonic is not None:
                since_attempt = max(0.0, now_mono - self._last_attempt_monotonic)
                if since_attempt < self._failure_backoff_seconds:
                    return
            self._worker_active = True
            self._last_attempt_monotonic = now_mono
            self._last_attempt_failed = False
            worker = threading.Thread(
                target=self._location_worker,
                name="spheribot-local-location",
                daemon=True,
            )
            self._worker = worker
            worker.start()

    def _location_worker(self) -> None:
        try:
            fetched = _fetch_location()
            # Re-validate even when tests or alternate implementations replace
            # the transport helper, keeping the context allowlist at this edge.
            if not isinstance(fetched, Mapping):
                raise ValueError("invalid location result")
            city = _safe_text(fetched.get("city"))
            if not city:
                raise ValueError("invalid location city")
            location = {"city": city}
            for key in ("country", "country_code", "region"):
                value = _safe_text(fetched.get(key), 100 if key != "country_code" else 8)
                if value:
                    location[key] = value
            observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with self._lock:
                self._location = location
                self._location_monotonic = time.monotonic()
                self._location_observed_at = observed_at
                self._last_attempt_failed = False
                self._failure_backoff_seconds = _FAILURE_BACKOFF_INITIAL_SECONDS
                self._failure_count = 0
        except Exception as exc:  # best-effort context should not break a reply
            _LOGGER.debug("Local city lookup failed (%s)", type(exc).__name__)
            with self._lock:
                self._last_attempt_failed = True
                self._failure_count += 1
                self._failure_backoff_seconds = min(
                    _FAILURE_BACKOFF_INITIAL_SECONDS * (2 ** min(self._failure_count - 1, 16)),
                    _FAILURE_BACKOFF_MAX_SECONDS,
                )
        finally:
            with self._lock:
                self._worker_active = False

    def snapshot(self) -> Dict[str, Any]:
        """Return structured, prompt-safe context without waiting on network."""
        settings = self._settings()
        clock = self._clock_snapshot(settings)
        manual_city = _safe_text(settings.get("city"))
        if manual_city:
            return {
                **clock,
                "city": manual_city,
                "country": _safe_text(settings.get("country")),
                "region": _safe_text(settings.get("region")),
                "location_source": "config",
                "location_observed_at": None,
                "location_stale": False,
                "location_status": "manual",
                "location_approximate": False,
            }

        if not self._network_enabled(settings):
            # Clear in-memory network data too; disabling location can never
            # present a previously cached city as the current location.
            with self._lock:
                self._location = None
                self._location_monotonic = None
                self._location_observed_at = None
                self._last_attempt_monotonic = None
                self._last_attempt_failed = False
                self._failure_backoff_seconds = _FAILURE_BACKOFF_INITIAL_SECONDS
                self._failure_count = 0
            return {
                **clock,
                "city": None,
                "country": None,
                "region": None,
                "location_source": "unknown",
                "location_observed_at": None,
                "location_stale": False,
                "location_status": "disabled",
                "location_approximate": False,
            }

        now_mono = time.monotonic()
        self._request_location_if_due(settings, now_mono)
        refresh = self._refresh_seconds(settings)
        with self._lock:
            location = dict(self._location) if self._location else None
            observed_at = self._location_observed_at
            age = (now_mono - self._location_monotonic
                   if self._location_monotonic is not None else None)
            stale = age is not None and age >= refresh
            status = "stale" if stale else ("available" if location else "unknown")
        return {
            **clock,
            "city": location.get("city") if location else None,
            "country": location.get("country") if location else None,
            "country_code": location.get("country_code") if location else None,
            "region": location.get("region") if location else None,
            "location_source": "ip_estimate" if location else "unknown",
            "location_observed_at": observed_at,
            "location_stale": stale,
            "location_status": status,
            "location_approximate": bool(location),
        }

    def render(self, snapshot: Optional[Mapping[str, Any]] = None) -> str:
        """Render a concise Chinese context block suitable for a reply prompt."""
        snapshot = self.snapshot() if snapshot is None else snapshot
        weekday_names = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
        time_fields = dict(snapshot)
        time_fields["weekday"] = weekday_names[snapshot["weekday"] - 1]
        parts = [
            "本地时间：{year}年{month:02d}月{day:02d}日 {hour:02d}:{minute:02d}:{second:02d}（{weekday}，{timezone}）".format(
                **time_fields
            )
        ]
        if snapshot["city"]:
            place = "、".join(json.dumps(value, ensure_ascii=False) for value in (
                snapshot.get("country"), snapshot.get("region"), snapshot.get("city")
            ) if value)
            qualifier = "（IP估算位置，可能不准确）" if snapshot["location_approximate"] else ""
            if snapshot["location_stale"]:
                qualifier = "（缓存位置，正在更新）"
            source = "ipwho.is 的 IP 估算" if snapshot["location_approximate"] else "本地配置"
            observed = snapshot.get("location_observed_at")
            details = "；来源：" + source
            if observed:
                details += "；观测时间：" + observed
            parts.append("大致位置：" + place + qualifier + details)
        elif snapshot["location_status"] == "disabled":
            parts.append("当前位置：未知（网络定位已关闭）")
        elif snapshot["location_status"] == "unknown":
            parts.append("当前位置：未知（等待可选的网络定位）")
        return "\n".join(parts)


_PROVIDER_CACHE_LOCK = threading.Lock()
_PROVIDER_CACHE: "OrderedDict[tuple, RuntimeContextProvider]" = OrderedDict()


def _cache_key(config: Optional[Mapping[str, Any]]) -> tuple:
    settings = _local_settings(config)
    keys = ("timezone", "city", "country", "region", "network_location_enabled", "location_refresh_sec")
    values = []
    for key in keys:
        value = settings.get(key, None)
        try:
            hash(value)
        except TypeError:
            value = repr(value)
        values.append((key, value))
    return tuple(values)


def get_local_context(config: Optional[Mapping[str, Any]] = None) -> RuntimeContextProvider:
    """Return a shared provider for equivalent local-context configuration."""
    key = _cache_key(config)
    with _PROVIDER_CACHE_LOCK:
        provider = _PROVIDER_CACHE.get(key)
        if provider is None:
            provider = RuntimeContextProvider(config)
            _PROVIDER_CACHE[key] = provider
            while len(_PROVIDER_CACHE) > _PROVIDER_CACHE_LIMIT:
                _PROVIDER_CACHE.popitem(last=False)
        else:
            _PROVIDER_CACHE.move_to_end(key)
        return provider
