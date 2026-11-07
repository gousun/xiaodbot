"""Per-device session state machine (S2.7).

Receives PCM frames while LISTENING; on ``listen.stop`` runs
ASR -> LLM (streaming) -> TTS and relays protocol frames:

    stt -> llm.delta* -> tts.start -> binary PCM* -> tts.end -> llm.done

Order follows S2.7 of the spec verbatim (``llm.done`` is sent after
``tts.end``).  ASR / LLM / TTS are injected callables so unit tests can use
fakes without any third-party dependency.

Interfaces (all injected, nothing imported from adapter modules):

* ``asr(audio: bytes) -> str``
    Sync callable.  Called in a worker thread.  ``audio`` is the raw
    PCM bytes captured for this utterance (PCM s16le, 16 kHz mono).
* ``llm(text: str) -> AsyncIterator[str]``
    Async-generator function yielding text deltas.
* ``tts(text: str) -> AsyncIterator[bytes]``
    Async generator yielding PCM chunks (s16le mono 16 kHz).  The session
    relays each chunk as it arrives: ``tts.start`` goes out with the first
    chunk, ``tts.end`` after the iterator finishes.
* ``pipeline`` (optional, 0009): when set, ``pipeline.process(text)`` runs
  first in a worker thread; its ``reply_text`` replaces the LLM stream (the
  sentence-pipelined TTS below is reused unchanged) and its ``package`` goes
  out as a ``reply.package`` text frame BEFORE ``tts.start`` (§8).  If the
  pipeline raises, the session falls back to the injected ``llm``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import protocol

log = logging.getLogger("xiaozhi.session")

SendText = Callable[[str], Awaitable[None]]
SendBinary = Callable[[bytes], Awaitable[None]]
AsrFn = Callable[[bytes], str]
LlmFn = Callable[[str], AsyncIterator[str]]
TtsFn = Callable[[str], AsyncIterator[bytes]]  # async generator of PCM chunks
EventFn = Callable[[str, dict], None]

# binary frame size in bytes (1024 samples * 2 bytes, matches S2.3 frame size)
DEFAULT_PCM_CHUNK = 2048

# 设备播放队列只有约 1 秒，PC 必须按实时速率发送 TTS 帧，否则溢出丢音
TTS_REALTIME_PACING = True
# tts.end 前预留的时间，让设备把队列尾部播完再切状态
TTS_TAIL_HOLD_S = 0.6


class DeviceSession:
    """One connected device.  Not thread-safe; drive it from the event loop."""

    def __init__(
        self,
        send_text: SendText,
        send_binary: SendBinary,
        asr: AsrFn,
        llm: LlmFn,
        tts: TtsFn,
        device_id: str = "",
        pcm_chunk: int = DEFAULT_PCM_CHUNK,
        on_event: Optional[EventFn] = None,
        pipeline: Optional[Any] = None,  # 处理阶段（0009）；None = 行为与旧版完全一致
    ) -> None:
        self._send_text = send_text
        self._send_binary = send_binary
        self._asr = asr
        self._llm = llm
        self._tts = tts
        self.device_id = device_id
        self.pcm_chunk = max(2, int(pcm_chunk))
        self._pcm_buf = bytearray()
        self._listening = False
        self._ready = False
        self._pipeline_lock = asyncio.Lock()
        self._on_event = on_event
        self._pipeline = pipeline

    def _emit(self, name: str, data: Optional[dict] = None) -> None:
        if self._on_event is not None:
            try:
                self._on_event(name, data or {})
            except Exception:  # noqa: BLE001 - UI hooks must not break the pipe
                log.exception("on_event hook failed: %s", name)

    async def _fail(self, code: str, message: str) -> None:
        await self._send_text(protocol.make_error(code, message))
        self._emit("error", {"code": code, "message": message})

    # ------------------------------------------------------------------ state
    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def listening(self) -> bool:
        return self._listening

    @property
    def captured_bytes(self) -> int:
        return len(self._pcm_buf)

    # --------------------------------------------------------------- inbound
    async def on_text(self, raw: str | bytes) -> None:
        try:
            msg = protocol.decode_message(raw)
        except protocol.ProtocolError as exc:
            log.warning("bad text frame: %s", exc)
            await self._fail(protocol.ERR_PROTOCOL, str(exc))
            return

        msg_type = msg[protocol.FIELD_TYPE]
        try:
            if msg_type == protocol.TYPE_HELLO:
                await self._on_hello(msg)
            elif msg_type == protocol.TYPE_LISTEN_START:
                await self._on_listen_start()
            elif msg_type == protocol.TYPE_LISTEN_STOP:
                await self._on_listen_stop(msg)
            else:
                await self._fail(
                    protocol.ERR_PROTOCOL,
                    f"unexpected message type from device: {msg_type}",
                )
        except Exception as exc:  # noqa: BLE001 - relay and stay alive
            log.exception("session handler error")
            await self._fail(protocol.ERR_PROTOCOL, f"internal error: {exc}")

    async def on_binary(self, data: bytes) -> None:
        if not self._listening:
            return  # half-duplex / stray frame: drop (S2.5)
        self._pcm_buf.extend(data)

    # -------------------------------------------------------------- handlers
    async def _on_hello(self, msg: dict) -> None:
        self.device_id = str(msg.get(protocol.FIELD_DEVICE_ID, "") or "")
        proto = msg.get(protocol.FIELD_PROTO)
        if proto != protocol.PROTO_VERSION:
            await self._fail(
                protocol.ERR_PROTOCOL,
                f"unsupported proto {proto!r}, expected {protocol.PROTO_VERSION}",
            )
            return
        self._ready = True
        self._listening = False
        self._pcm_buf.clear()
        await self._send_text(protocol.make_ready())
        self._emit("ready", {"device_id": self.device_id})

    async def _on_listen_start(self) -> None:
        if not self._ready:
            await self._fail(protocol.ERR_PROTOCOL, "hello required first")
            return
        self._listening = True
        self._pcm_buf.clear()
        self._emit("listen_start", {})

    async def _on_listen_stop(self, msg: dict) -> None:
        if not self._ready:
            await self._fail(protocol.ERR_PROTOCOL, "hello required first")
            return
        reason = msg.get(protocol.FIELD_REASON)
        if reason not in protocol.REASONS:
            await self._fail(
                protocol.ERR_PROTOCOL, f"invalid listen.stop reason: {reason!r}"
            )
            return
        self._listening = False
        audio = bytes(self._pcm_buf)
        self._pcm_buf.clear()
        self._emit("listen_stop", {"reason": reason, "bytes": len(audio)})
        async with self._pipeline_lock:
            await self._run_pipeline(audio)

    # -------------------------------------------------------- text injection
    async def inject_text(self, text: str) -> None:
        """Console text injection: equivalent to one ASR result, goes to LLM.

        Per S2.7 the injected string is treated exactly like ASR output (the
        ``stt`` frame is still sent so the OLED can show it, S2.5 line 2).
        """
        if not self._ready:
            raise RuntimeError("device not ready (hello/ready not completed)")
        async with self._pipeline_lock:
            await self._run_pipeline(None, asr_text=text)

    # --------------------------------------------------------------- pipeline
    async def _run_pipeline(
        self,
        audio: Optional[bytes],
        asr_text: Optional[str] = None,
    ) -> None:
        """ASR -> stt -> llm.delta* -> tts.start/pcm/tts.end -> llm.done."""
        # --- ASR ---
        if asr_text is None:
            assert audio is not None
            try:
                raw_text = await asyncio.to_thread(self._asr, audio)
            except Exception as exc:  # noqa: BLE001
                log.exception("ASR failed")
                await self._fail(protocol.ERR_ASR, f"ASR failed: {exc}")
                return
            asr_text = raw_text if raw_text is not None else ""

        display = asr_text if asr_text.strip() else ""
        await self._send_text(protocol.make_stt(display))
        self._emit("stt", {"text": display})
        if not asr_text.strip():
            # S2.8: empty ASR -> stt "" + error:code=empty_asr, back to IDLE
            await self._fail(
                protocol.ERR_EMPTY_ASR, "speech recognition returned empty text"
            )
            return

        # --- LLM (streaming) with sentence-pipelined TTS ---
        # 首句生成完立刻送 TTS 出声，与 LLM 后续生成重叠。
        # 句边界：句末标点立即切；逗号累积 >=10 字也切；40 字强制切。
        # 防卡顿关键：
        #  1) 每段切出时立即“预热”TTS（prime task），与上一段的实时发送并行，消除句间断流
        #  2) 发帧按绝对时刻调度（pcm_chunk 对应时长），配合 bridge 侧 Windows 1ms
        #     定时器精度，避免 sleep 漂移导致设备约 1s 播放队列欠载卡顿

        # --- 处理阶段（可选，0009）：pipeline 优先，异常时回退注入 llm ---
        pipeline_text: Optional[str] = None
        if self._pipeline is not None:
            try:
                result = await asyncio.to_thread(self._pipeline.process, asr_text)
            except Exception as exc:  # noqa: BLE001 - 降级到旧链路，不让设备哑掉
                log.exception("pipeline failed; falling back to llm")
                result = None
            if result is not None:
                pipeline_text = result.reply_text or ""
                # 设计 §8：reply.package 在 tts.start 之前发出，payload 即 result.package
                frame = {
                    protocol.FIELD_TYPE: protocol.TYPE_REPLY_PACKAGE,
                    protocol.FIELD_PROTO: protocol.PROTO_VERSION,
                }
                frame.update(dict(result.package or {}))
                frame[protocol.FIELD_TYPE] = protocol.TYPE_REPLY_PACKAGE
                await self._send_text(protocol.encode_message(frame))
                self._emit(
                    "reply_package",
                    {"memory_id": getattr(result, "memory_id", None),
                     "used_agent": getattr(result, "used_agent", False)},
                )

        async def reply_stream() -> AsyncIterator[str]:
            """有 pipeline 时输出整段回复（仍走句切/TTS 流水线）；否则走注入 llm。"""
            if pipeline_text is not None:
                if pipeline_text:
                    yield pipeline_text
                return
            async for delta in self._llm(asr_text):
                yield delta

        sent_enders = ("。", "！", "？", "!", "?", "；", ";", "\n")
        comma_min_len = 10
        max_sent_chars = 40
        frame_dur = self.pcm_chunk / 2 / 16000
        full_parts: list[str] = []
        pending = ""
        state: dict = {"started": False, "tts_failed": False, "abort": False}
        seg_q: asyncio.Queue = asyncio.Queue()

        async def prime(seg: str):
            """预热一段 TTS：等到首个音频块（合成与上一段发送并行）。"""
            it = self._tts(seg).__aiter__()
            try:
                first = await it.__anext__()
                return it, first, None
            except StopAsyncIteration:
                return it, None, None
            except Exception as exc:  # noqa: BLE001
                return it, None, exc

        async def mark_tts_failed(exc: Exception) -> None:
            log.error("TTS failed: %s", exc)
            state["tts_failed"] = True
            state["abort"] = True
            await self._fail(protocol.ERR_TTS, f"TTS failed: {exc}")

        async def send_segment(it, first) -> None:
            loop = asyncio.get_running_loop()
            base = loop.time()
            idx = 0

            async def send_chunk(chunk: bytes) -> bool:
                nonlocal idx
                if not chunk:
                    return True
                if not state["started"]:
                    await self._send_text(
                        protocol.make_tts_start(
                            sample_rate=protocol.DEFAULT_SAMPLE_RATE,
                            format=protocol.FMT_PCM_S16LE,
                        )
                    )
                    self._emit("tts_start", {})
                    state["started"] = True
                for off in range(0, len(chunk), self.pcm_chunk):
                    if state["abort"]:
                        return False
                    await self._send_binary(chunk[off : off + self.pcm_chunk])
                    idx += 1
                    if TTS_REALTIME_PACING:
                        delay = base + idx * frame_dur - loop.time()
                        if delay > 0:
                            await asyncio.sleep(delay)
                return True

            if first is not None:
                if not await send_chunk(first):
                    return
            async for chunk in it:
                if not await send_chunk(chunk):
                    return

        async def sender() -> None:
            while True:
                item = await seg_q.get()
                if item is None:
                    break
                _seg, prime_task = item
                if state["abort"]:
                    prime_task.cancel()
                    try:
                        await prime_task
                    except BaseException:  # noqa: BLE001 - cancel/discard only
                        pass
                    continue
                it, first, err = await prime_task
                if err is not None:
                    await mark_tts_failed(err)
                    continue
                try:
                    await send_segment(it, first)
                except Exception as exc:  # noqa: BLE001
                    await mark_tts_failed(exc)

        def queue_segment(text: str) -> None:
            if text:
                seg_q.put_nowait((text, asyncio.create_task(prime(text))))

        def drain_boundary(text: str) -> str:
            while True:
                idx = -1
                for ender in sent_enders:
                    pos = text.find(ender)
                    if pos >= 0 and (idx < 0 or pos < idx):
                        idx = pos
                for comma in ("，", ","):
                    pos = text.find(comma)
                    if pos >= 0 and len(text) >= comma_min_len and (idx < 0 or pos < idx):
                        idx = pos
                if idx >= 0:
                    head, text = text[: idx + 1], text[idx + 1 :]
                    queue_segment(head)
                elif len(text) >= max_sent_chars:
                    head, text = text[:max_sent_chars], text[max_sent_chars:]
                    queue_segment(head)
                else:
                    return text

        sender_task = asyncio.create_task(sender())
        try:
            async for delta in reply_stream():
                if not delta:
                    continue
                full_parts.append(delta)
                await self._send_text(protocol.make_llm_delta(delta))
                pending = drain_boundary(pending + delta)
                if state["tts_failed"]:
                    break
        except Exception as exc:  # noqa: BLE001
            state["abort"] = True
            seg_q.put_nowait(None)
            await sender_task
            log.exception("LLM failed")
            await self._fail(protocol.ERR_LLM, f"LLM failed: {exc}")
            return
        full_text = "".join(full_parts)

        queue_segment(pending)
        seg_q.put_nowait(None)
        await sender_task

        if state["tts_failed"]:
            return
        if not state["started"]:
            # zero-length audio: still honor the tts.start/end handshake
            await self._send_text(
                protocol.make_tts_start(
                    sample_rate=protocol.DEFAULT_SAMPLE_RATE,
                    format=protocol.FMT_PCM_S16LE,
                )
            )
            self._emit("tts_start", {})
        elif TTS_TAIL_HOLD_S > 0:
            # 实时节流后设备还在播最后一段：等它播完再发 tts.end
            await asyncio.sleep(TTS_TAIL_HOLD_S)
        await self._send_text(protocol.make_tts_end())
        self._emit("tts_end", {})
        # S2.7: llm.done is sent after tts.end
        await self._send_text(protocol.make_llm_done(full_text))
        self._emit("llm_done", {"text": full_text})
