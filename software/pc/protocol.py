"""Xiaozhi local-voice WebSocket protocol (S2.4).

JSON text frames + binary PCM frames. Stdlib only.
Field names and message shapes match docs/compose/spec/xiaozhi-local-voice.md
[S2.4] verbatim.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

# --- message types (device -> PC) ---
TYPE_HELLO = "hello"
TYPE_LISTEN_START = "listen.start"
TYPE_LISTEN_STOP = "listen.stop"

# --- message types (PC -> device) ---
TYPE_READY = "ready"
TYPE_STT = "stt"
TYPE_LLM_DELTA = "llm.delta"
TYPE_LLM_DONE = "llm.done"
TYPE_TTS_START = "tts.start"
TYPE_TTS_END = "tts.end"
TYPE_ERROR = "error"
TYPE_REPLY_PACKAGE = "reply.package"
TYPE_DEVICE_ACK = "device.ack"
TYPE_DEVICE_STATUS = "device.status"
TYPE_DEVICE_COMMAND = "device.command"

ALL_TYPES = frozenset(
    {
        TYPE_HELLO,
        TYPE_LISTEN_START,
        TYPE_LISTEN_STOP,
        TYPE_READY,
        TYPE_STT,
        TYPE_LLM_DELTA,
        TYPE_LLM_DONE,
        TYPE_TTS_START,
        TYPE_TTS_END,
        TYPE_ERROR,
        TYPE_REPLY_PACKAGE,
        TYPE_DEVICE_ACK,
        TYPE_DEVICE_STATUS,
        TYPE_DEVICE_COMMAND,
    }
)

# --- fields ---
FIELD_TYPE = "type"
FIELD_PROTO = "proto"
FIELD_DEVICE_ID = "device_id"
FIELD_SAMPLE_RATE = "sample_rate"
FIELD_CHANNELS = "channels"
FIELD_FORMAT = "format"
FIELD_REASON = "reason"
FIELD_TEXT = "text"
FIELD_CODE = "code"
FIELD_MESSAGE = "message"

# --- values ---
PROTO_VERSION = 1
FMT_PCM_S16LE = "pcm_s16le"
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_CHANNELS = 1

# --- 0040 reply.package 两段式字段 ---
# stage="reply" + action_pending=True  ：先发回复，动作稍后经 /api/pending_actions 补发
# stage="action"                       ：后台补发的动作包（阶段 2）
# 两字段对 decode_message 透明（不在必填表里），旧设备/旧调用不受影响。
FIELD_STAGE = "stage"
FIELD_ACTION_PENDING = "action_pending"
STAGE_REPLY = "reply"
STAGE_ACTION = "action"

REASON_BUTTON = "button"
REASON_TIMEOUT = "timeout"
REASONS = frozenset({REASON_BUTTON, REASON_TIMEOUT})

# error codes
ERR_EMPTY_ASR = "empty_asr"
ERR_ASR = "asr_error"
ERR_LLM = "llm_error"
ERR_TTS = "tts_error"
ERR_PROTOCOL = "protocol_error"

_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    TYPE_HELLO: (
        FIELD_TYPE,
        FIELD_PROTO,
        FIELD_DEVICE_ID,
        FIELD_SAMPLE_RATE,
        FIELD_CHANNELS,
        FIELD_FORMAT,
    ),
    TYPE_LISTEN_START: (FIELD_TYPE,),
    TYPE_LISTEN_STOP: (FIELD_TYPE, FIELD_REASON),
    TYPE_READY: (FIELD_TYPE,),
    TYPE_STT: (FIELD_TYPE, FIELD_TEXT),
    TYPE_LLM_DELTA: (FIELD_TYPE, FIELD_TEXT),
    TYPE_LLM_DONE: (FIELD_TYPE, FIELD_TEXT),
    TYPE_TTS_START: (FIELD_TYPE, FIELD_FORMAT, FIELD_SAMPLE_RATE),
    TYPE_TTS_END: (FIELD_TYPE,),
    TYPE_ERROR: (FIELD_TYPE, FIELD_CODE, FIELD_MESSAGE),
    TYPE_REPLY_PACKAGE: (FIELD_TYPE, FIELD_PROTO, "text", "action", "expression", "memory_id", "stage", "action_pending", "ts", "tts"),
    TYPE_DEVICE_ACK: (FIELD_TYPE, FIELD_PROTO, "command_id", "seq", "epoch", "status", "error"),
    TYPE_DEVICE_STATUS: (FIELD_TYPE, FIELD_PROTO, "device_id", "boot_id", "uptime_ms", "mode", "armed", "estop", "linear", "turn", "joints", "wifi_rssi", "last_error"),
    TYPE_DEVICE_COMMAND: (FIELD_TYPE, FIELD_PROTO, "session_id", "command_id", "seq", "epoch", "op", "payload"),
}


class ProtocolError(ValueError):
    """Raised when a frame cannot be encoded/decoded per the protocol."""


def encode_message(obj: Mapping[str, Any]) -> str:
    """Serialize a message dict to a compact JSON text frame."""
    try:
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"cannot encode message: {exc}") from exc


def decode_message(raw: str | bytes) -> dict[str, Any]:
    """Parse and validate a JSON text frame. Raises ProtocolError on failure."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"text frame is not valid UTF-8: {exc}") from exc
    if not isinstance(raw, str):
        raise ProtocolError(f"text frame must be str or bytes, got {type(raw)!r}")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError(f"frame must be a JSON object, got {type(obj).__name__}")
    msg_type = obj.get(FIELD_TYPE)
    if not isinstance(msg_type, str) or msg_type not in ALL_TYPES:
        raise ProtocolError(f"unknown message type: {msg_type!r}")
    for key in _REQUIRED_FIELDS[msg_type]:
        if key not in obj:
            raise ProtocolError(f"{msg_type!r} frame missing field {key!r}")
    return obj


def make_hello(
    device_id: str,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    channels: int = DEFAULT_CHANNELS,
    format: str = FMT_PCM_S16LE,
    proto: int = PROTO_VERSION,
) -> str:
    return encode_message(
        {
            FIELD_TYPE: TYPE_HELLO,
            FIELD_PROTO: proto,
            FIELD_DEVICE_ID: device_id,
            FIELD_SAMPLE_RATE: sample_rate,
            FIELD_CHANNELS: channels,
            FIELD_FORMAT: format,
        }
    )


def make_ready() -> str:
    return encode_message({FIELD_TYPE: TYPE_READY})


def make_listen_start() -> str:
    return encode_message({FIELD_TYPE: TYPE_LISTEN_START})


def make_listen_stop(reason: str) -> str:
    if reason not in REASONS:
        raise ProtocolError(f"invalid listen.stop reason: {reason!r}")
    return encode_message({FIELD_TYPE: TYPE_LISTEN_STOP, FIELD_REASON: reason})


def make_stt(text: str) -> str:
    return encode_message({FIELD_TYPE: TYPE_STT, FIELD_TEXT: text})


def make_llm_delta(text: str) -> str:
    return encode_message({FIELD_TYPE: TYPE_LLM_DELTA, FIELD_TEXT: text})


def make_llm_done(text: str) -> str:
    return encode_message({FIELD_TYPE: TYPE_LLM_DONE, FIELD_TEXT: text})


def make_tts_start(
    sample_rate: int = DEFAULT_SAMPLE_RATE, format: str = FMT_PCM_S16LE
) -> str:
    return encode_message(
        {
            FIELD_TYPE: TYPE_TTS_START,
            FIELD_FORMAT: format,
            FIELD_SAMPLE_RATE: sample_rate,
        }
    )


def make_tts_end() -> str:
    return encode_message({FIELD_TYPE: TYPE_TTS_END})


def make_error(code: str, message: str) -> str:
    return encode_message(
        {FIELD_TYPE: TYPE_ERROR, FIELD_CODE: code, FIELD_MESSAGE: message}
    )
