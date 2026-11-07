from __future__ import annotations

import json
import copy
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from trial_pipeline import TrialApiRouter, TrialPipeline
from run_trial import _bind_trial_sources
import action_policy


def wait_until(predicate, timeout=2.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class _Link:
    def camera_snapshot(self):
        return {"allowed": True, "connection": {
            "ip": "192.168.31.78", "token": "test-token", "boot_id": "boot-a",
            "connection_generation": 4,
        }}


class _Stream:
    def __init__(self, content, usage=None):
        self._content = content
        self.usage = usage
        self.closed = False
        self.response = SimpleNamespace(status_code=200)

    def __iter__(self):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=self._content))],
                              usage=self.usage)

    def close(self):
        self.closed = True


class _Cloud:
    def __init__(self, content="你好，我看到你了。", usage=None):
        stream = _Stream(content, usage)
        self.stream = stream
        self.calls = []
        def create(**kwargs):
            self.calls.append(copy.deepcopy(kwargs))
            if kwargs.get('response_format'):
                stream._content = json.dumps({'reply': content, 'end_session': False})
            return stream
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


class _Frame:
    jpeg = b"\xff\xd8test\xff\xd9"
    transport = "http_jpeg"
    width = 160
    height = 120
    sequence = 12
    frame_age_ms = 150
    fetched_at = 20.0
    connection_identity = ("192.168.31.78", "boot-a", 4,
                           __import__("hashlib").sha256(b"test-token").digest())
    wake_epoch = 7


class _SessionVoice:
    def __init__(self):
        self.active = True
        self.epoch = 7

    def status(self):
        return {"voice": {"session": {"active": self.active, "epoch": self.epoch}}}

    def current_session_epoch(self):
        return self.epoch if self.active else None


class TrialPipelineTests(unittest.TestCase):
    def _session_pipeline(self, camera=None):
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:8081/v1")
        voice = _SessionVoice()
        pipeline.bind_sources(device_link=_Link(), camera=camera, voice=voice)
        pipeline.bind_session_epoch_provider(voice.current_session_epoch)
        return pipeline, voice

    def test_session_frame_wait_allows_cold_start_over_two_seconds(self):
        pipeline, _voice = self._session_pipeline()
        clock = [100.0]
        sleep_count = [0]

        def advance(_seconds):
            clock[0] += 0.6
            sleep_count[0] += 1
            if sleep_count[0] == 4:
                _Frame.fetched_at = clock[0]
                pipeline.on_frame(_Frame())

        with patch("trial_pipeline.time.monotonic", side_effect=lambda: clock[0]), \
                patch("trial_pipeline.time.sleep", side_effect=advance):
            pipeline._wait_for_session_frame(timeout_sec=4.0)
            frame, _vision = pipeline.vision_snapshot()
        self.assertIsNotNone(frame)
        self.assertEqual(sleep_count[0], 4)
        self.assertGreater(clock[0] - 100.0, 2.0)

    def test_session_frame_wait_cancel_and_epoch_change_interrupt(self):
        for change in ("cancel", "epoch", "session_end"):
            with self.subTest(change=change):
                pipeline, voice = self._session_pipeline()
                cancel = threading.Event()
                sleeps = [0]

                def stop_waiting(_seconds):
                    sleeps[0] += 1
                    if change == "cancel":
                        cancel.set()
                    elif change == "session_end":
                        voice.active = False
                    else:
                        voice.epoch += 1

                with patch("trial_pipeline.time.sleep", side_effect=stop_waiting):
                    with self.assertRaises(InterruptedError):
                        pipeline._wait_for_session_frame(timeout_sec=10.0, cancel_event=cancel)
                self.assertEqual(sleeps[0], 1)

    def test_session_frame_wait_returns_immediately_for_fresh_frame(self):
        pipeline, _voice = self._session_pipeline()
        _Frame.fetched_at = __import__("time").monotonic()
        pipeline.on_frame(_Frame())
        with patch("trial_pipeline.time.sleep", side_effect=AssertionError("unexpected wait")):
            pipeline._wait_for_session_frame(timeout_sec=10.0)

    def test_session_frame_wait_exits_when_rtc_fails(self):
        camera = SimpleNamespace(status=lambda: {"rtc_phase": "error", "phase": "error"})
        pipeline, _voice = self._session_pipeline(camera)
        with patch("trial_pipeline.time.sleep", side_effect=AssertionError("unexpected wait")):
            pipeline._wait_for_session_frame(timeout_sec=10.0)

    def test_session_frame_wait_survives_transient_stopped_before_camera_start(self):
        states = iter((
            {"rtc_phase": "connecting", "phase": "stopped", "transport": "webrtc_jpeg_datachannel"},
            {"rtc_phase": "stopped", "phase": "stopped", "transport": "webrtc_jpeg_datachannel"},
            {"rtc_phase": "starting", "phase": "starting", "transport": "webrtc_jpeg_datachannel"},
            {"rtc_phase": "connected", "phase": "running", "transport": "webrtc_jpeg_datachannel",
             "active": True},
        ))
        camera = SimpleNamespace(status=lambda: next(states, {"rtc_phase": "connected",
                                                                "phase": "running",
                                                                "transport": "webrtc_jpeg_datachannel",
                                                                "active": True}))
        pipeline, _voice = self._session_pipeline(camera)
        clock = [30.0]
        sleeps = [0]

        def advance(_seconds):
            clock[0] += 0.1
            sleeps[0] += 1
            if sleeps[0] == 3:
                _Frame.fetched_at = clock[0]
                pipeline.on_frame(_Frame())

        with patch("trial_pipeline.time.monotonic", side_effect=lambda: clock[0]), \
                patch("trial_pipeline.time.sleep", side_effect=advance):
            pipeline._wait_for_session_frame(timeout_sec=2.0)
            frame, _vision = pipeline.vision_snapshot()
        self.assertIsNotNone(frame)
        self.assertEqual(sleeps[0], 3)

    def test_vision_age_uses_capture_time_and_actual_dimensions(self):
        _Frame.fetched_at = 20.0
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:8081/v1")
        pipeline.bind_sources(device_link=_Link())
        pipeline.bind_session_epoch_provider(lambda: 7)
        pipeline.on_frame(_Frame())
        frame, info = pipeline.vision_snapshot(now=22.0)
        self.assertIsNotNone(frame)
        self.assertEqual((info["width"], info["height"]), (160, 120))
        self.assertEqual(info["age_ms"], 2150)

    def test_production_identity_frame_requires_live_matching_epoch_provider(self):
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:8081/v1")
        pipeline.bind_sources(device_link=_Link())
        pipeline.on_frame(_Frame())
        frame, info = pipeline.vision_snapshot(now=22.0)
        self.assertIsNone(frame)
        self.assertEqual(info["reason"], "no_frame")

        pipeline.bind_session_epoch_provider(lambda: None)
        pipeline.on_frame(_Frame())
        frame, info = pipeline.vision_snapshot(now=22.0)
        self.assertIsNone(frame)
        self.assertEqual(info["reason"], "no_frame")

        pipeline.bind_session_epoch_provider(lambda: 8)
        pipeline.on_frame(_Frame())
        frame, info = pipeline.vision_snapshot(now=22.0)
        self.assertIsNone(frame)
        self.assertEqual(info["reason"], "no_frame")

    def test_stale_vision_is_not_reused(self):
        _Frame.fetched_at = 20.0
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:8081/v1")
        pipeline.bind_sources(device_link=_Link())
        pipeline.bind_session_epoch_provider(lambda: 7)
        pipeline.on_frame(_Frame())
        frame, info = pipeline.vision_snapshot(now=26.0)
        self.assertIsNone(frame)
        self.assertEqual(info["reason"], "stale")

    def test_cloud_receives_one_jpeg_sample_per_turn(self):
        cloud = _Cloud()
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=cloud)
        pipeline._local_action = lambda *_args: None
        pipeline.bind_sources(device_link=_Link())
        pipeline.bind_session_epoch_provider(lambda: 7)
        _Frame.fetched_at = __import__("time").monotonic()
        pipeline.on_frame(_Frame())
        emitted = []
        result = pipeline.process("你看到了什么？", emit=lambda *args: emitted.append(args))
        self.assertEqual(result.reply_text, "你好，我看到你了。")
        self.assertEqual(result.metrics["vision_mode"], "one_sample_per_turn")
        self.assertTrue(any(item[0] == "reply.delta" for item in emitted))
        content = next(m['content'] for m in reversed(cloud.calls[0]['messages']) if m['role']=='user')
        self.assertEqual(content[1]["type"], "image_url")
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(result.metrics["vision"]["source"], "device_http_sample")
        self.assertEqual(cloud.calls[0]["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertEqual(cloud.calls[0]["stream_options"], {"include_usage": True})
        self.assertGreaterEqual(result.metrics["cloud_ms"], 0)
        self.assertIsNotNone(result.metrics["first_content_ms"])
        self.assertEqual(result.metrics["provider_usage"]["state"], "unknown")
        self.assertIsNone(result.metrics["provider_usage"]["total_tokens"])
        self.assertGreaterEqual(result.metrics["local_action_ms"], 0)
        self.assertTrue(cloud.stream.closed)

    def test_trial_assembly_keeps_voice_bound_and_waits_for_fresh_http_frame_each_turn(self):
        cloud = _Cloud()
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=cloud)
        pipeline._local_action = lambda *_args: None
        voice = _SessionVoice()

        class HttpCamera:
            def __init__(self):
                self.calls = 0

            def status(self):
                self.calls += 1
                return {"transport": "http_jpeg", "rtc_phase": None,
                        "phase": "paused", "active": True, "reason": "voice"}

        camera = HttpCamera()
        link = _Link()
        _bind_trial_sources(pipeline, link, camera, voice)
        pipeline.bind_session_epoch_provider(voice.current_session_epoch)
        self.assertIs(pipeline._voice, voice)

        clock = [100.0]
        sleep_count = [0]
        frame_sequences = (31, 32)

        def advance(_seconds):
            clock[0] += 0.5
            sleep_count[0] += 1
            if sleep_count[0] in (2, 4):
                sequence = frame_sequences[(sleep_count[0] // 2) - 1]
                pipeline.on_frame(SimpleNamespace(
                    jpeg=_Frame.jpeg, width=640, height=480, sequence=sequence,
                    frame_age_ms=0, fetched_at=clock[0],
                    connection_identity=_Frame.connection_identity,
                    wake_epoch=voice.epoch,
                    transport="http_jpeg"))

        with patch("trial_pipeline.time.monotonic", side_effect=lambda: clock[0]), \
                patch("trial_pipeline.time.sleep", side_effect=advance):
            for stale_turn in range(2):
                if stale_turn:
                    voice.epoch += 1
                    clock[0] += 11.58
                voice.phase = "playing" if stale_turn == 0 else "recording"
                pipeline.on_frame(SimpleNamespace(
                    jpeg=_Frame.jpeg, width=640, height=480, sequence=20 + stale_turn,
                    frame_age_ms=0, fetched_at=clock[0] - 11.58,
                    connection_identity=_Frame.connection_identity,
                    wake_epoch=voice.epoch,
                    transport="http_jpeg"))
                result = pipeline.process("你看到了什么？")
                self.assertTrue(result.metrics["vision"]["included"])
                self.assertEqual(result.metrics["vision"]["sequence"], frame_sequences[stale_turn])

        self.assertEqual(sleep_count[0], 4)
        self.assertEqual(camera.calls, 4)
        self.assertEqual(len(cloud.calls), 2)
        for call in cloud.calls:
            content = next(m['content'] for m in reversed(call['messages']) if m['role']=='user')
            self.assertEqual(content[1]["type"], "image_url")
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    def test_cloud_usage_hooks_record_known_token_usage(self):
        from llm_cloud import track_turn_usage
        cloud = _Cloud(usage={"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=cloud)
        pipeline._local_action = lambda *_args: None
        with track_turn_usage() as usage:
            result = pipeline.process("你好。", cancel_event=threading.Event())
        self.assertEqual(result.metrics["provider_usage"]["state"], "known")
        self.assertEqual(result.metrics["provider_usage"]["total_tokens"], 18)
        self.assertEqual(usage["provider_successes"], 1)
        self.assertEqual(usage["provider_usage_known"], 1)
        self.assertEqual(usage["total_tokens"], 18)

    def test_router_denies_config_memory_idle_and_unsafe_writes(self):
        router = TrialApiRouter()
        for method, path in (("GET", "/api/config"), ("POST", "/api/config"),
                             ("GET", "/api/memory/tree"), ("POST", "/api/idle/tick"),
                             ("POST", "/api/device/voice/settings"),
                             ("POST", "/api/device/ota/upload")):
            status, payload = router.handle(method, path, None, b"{}", {})
            self.assertEqual(status, 403, path)
            self.assertEqual(payload["error"], "trial_route_disabled")
        status, payload = router.handle("GET", "/api/device/ota/status", None, None, {})
        self.assertEqual(status, 200)
        self.assertFalse(payload["enabled"])

    def test_router_volume_uses_existing_guarded_handler(self):
        expected=(503,{'error':'synthetic_device_unavailable'})
        with patch('ui_server.ApiRouter.handle',return_value=expected) as handler:
            self.assertEqual(TrialApiRouter().handle('POST','/api/device/voice/volume',None,b'{}',{}),expected)
        handler.assert_called_once_with('POST','/api/device/voice/volume',None,b'{}',{})

    def test_router_allows_only_read_only_voice_settings_get(self):
        router = TrialApiRouter()
        expected = (200, {"ok": True, "speech": {"conversation": {"enabled": True}}})
        with patch("ui_server.ApiRouter.handle", return_value=expected) as api_handle:
            result = router.handle("GET", "/api/device/voice/settings", None, None, {})
        self.assertEqual(result, expected)
        api_handle.assert_called_once_with("GET", "/api/device/voice/settings", None, None, {})
        status, payload = router.handle("POST", "/api/device/voice/settings", None, b"{}", {})
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], "trial_route_disabled")
    def test_every_turn_asks_local_model_but_plain_chat_does_not_dispatch(self):
        calls = []
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud())
        pipeline._local_action = lambda *args: (calls.append(args), None)[1]
        result = pipeline.process("今天天气怎么样？", cancel_event=threading.Event())
        self.assertEqual(len(calls), 1)
        self.assertIsNone(result.action)
        self.assertEqual(result.metrics["action_status"], "no_candidate")
        self.assertIsNone(result.metrics["action_rejection_reason"])

    def test_natural_wave_request_reaches_policy_and_dispatch_candidate(self):
        joints = {name: 90 for name in ("left_arm_abduct", "left_arm_lift",
                 "right_arm_abduct", "right_arm_lift", "head_lift", "head_yaw")}
        keyframes = []
        for t, lift in ((0, 90), (500, 120), (1000, 90)):
            frame_joints = dict(joints)
            frame_joints["left_arm_lift"] = lift
            keyframes.append({"t": t, "joints": frame_joints,
                              "tracks": {"linear": 0, "turn": 0}})
        candidate = {"name": "wave", "label": "挥手", "duration_ms": 1000,
                     "loop": False, "speech": None, "keyframes": keyframes}
        text = "你好小D，请用一句简短中文打招呼，然后挥一下手。"
        self.assertFalse(__import__("action_policy").has_action_intent(text))
        pipeline = TrialPipeline({"llm": {"model": "vision-model"},
                                  "pipeline": {"expressive_actions_enabled": True}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud("我来试着挥挥手。"))
        pipeline._local_action = lambda *_args: candidate
        emitted = []
        result = pipeline.process(text, emit=lambda *args: emitted.append(args))
        self.assertIsNotNone(result.action)
        self.assertEqual(result.metrics["action_status"], "ready")
        self.assertIsNone(result.metrics["action_rejection_reason"])
        self.assertTrue(any(event[0] == "action.ready" for event in emitted))

    def test_model_action_choice_is_not_replaced_by_keyword_channel_policy(self):
        wrong_channel = TrialPipeline._expand_compact_action({
            "duration_ms": 1000,
            "joints": {"head_lift": [[0, 90], [300, 70], [700, 105], [1000, 90]]},
            "tracks": {},
        })
        pipeline = TrialPipeline({"llm": {"model": "vision-model"},
                                  "pipeline": {"expressive_actions_enabled": True}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud())
        pipeline.bind_sources(device_link=_Link())
        pipeline._local_action = lambda *_args: wrong_channel
        result = pipeline.process("\u8bf7\u6325\u624b\u3002")
        self.assertIsNotNone(result.action)
        self.assertEqual(result.metrics["action_status"], "ready")
        self.assertIsNone(result.metrics["action_rejection_reason"])

    def test_headshake_and_forward_require_correct_motion_channels(self):
        one_sided_shake = TrialPipeline._expand_compact_action({
            "duration_ms": 1000,
            "joints": {"head_yaw": [[0, 90], [500, 120], [1000, 90]]},
            "tracks": {},
        })
        self.assertIn("head_yaw left/right shake",
                      action_policy._intent_channel_mismatches("\u6447\u5934", one_sided_shake))

        actual_shake = TrialPipeline._expand_compact_action({
            "duration_ms": 1500,
            "joints": {"head_yaw": [[0, 90], [500, 70], [1000, 110], [1500, 90]]},
            "tracks": {},
        })
        self.assertEqual(action_policy._intent_channel_mismatches("\u6447\u5934", actual_shake), [])
        self.assertIsNotNone(action_policy.authorize_action("\u6447\u5934", actual_shake)[0])

        stationary = TrialPipeline._expand_compact_action({
            "duration_ms": 2000, "joints": {},
            "tracks": {"linear": [[0, 0], [2000, 0]]},
        })
        self.assertIn("tracks", action_policy._intent_channel_mismatches("\u524d\u8fdb", stationary))
        forward = TrialPipeline._expand_compact_action({
            "duration_ms": 2000, "joints": {},
            "tracks": {"linear": [[0, 0], [500, 0.6], [1500, 0.5], [2000, 0]]},
        })
        self.assertEqual(action_policy._intent_channel_mismatches("\u524d\u8fdb", forward), [])
        self.assertIsNotNone(action_policy.authorize_action("\u524d\u8fdb", forward)[0])

    def test_spin_only_compact_curve_authorizes_without_unrequested_channels(self):
        compact = {"duration_ms": 4000, "joints": {},
                   "tracks": {"turn": [[0, 0], [300, 0.55],
                                        [3500, 0.55], [4000, 0]]}}
        candidate = TrialPipeline._expand_compact_action(compact)
        self.assertEqual(action_policy._intent_channel_mismatches("\u8f6c\u4e00\u5708\u3002", candidate), [])
        self.assertIsNotNone(action_policy.authorize_action("\u8f6c\u4e00\u5708\u3002", candidate)[0])
        self.assertTrue(all(frame["tracks"]["linear"] == 0 for frame in candidate["keyframes"]))
        for negative_or_quote in ("\u4e0d\u8981\u8f6c\u5708\u3002", "\u4ed6\u8bf4\u201c\u8f6c\u4e00\u5708\u201d"):
            self.assertIsNone(action_policy.authorize_action(negative_or_quote, candidate)[0])

    def test_truncated_local_action_output_preserves_cloud_reply_and_speaks_once(self):
        content = '{"action":{"duration_ms":4000,"joints":{},"tracks":{"turn":[[0,0],[300,0.5]'
        response_body = json.dumps({"choices": [{"finish_reason": "length",
                                                   "message": {"content": content}}]}).encode()

        class _Response:
            status = 200

            def __init__(self):
                self._read = False

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size=-1):
                if self._read:
                    return b""
                self._read = True
                return response_body

        request_bodies = []
        def opener(request, timeout):
            request_bodies.append(json.loads(request.data.decode("utf-8")))
            return _Response()

        cloud = _Cloud("我来试着转一圈。")
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=cloud, opener=opener)
        pipeline._wait_voice_stage = lambda *_args, **_kwargs: True
        events = []
        result = pipeline.process("\u8f6c\u4e00\u5708\u3002", source="voice", turn_id="turn-a",
                                  emit=lambda kind, data=None: events.append((kind, data)))
        self.assertIn("我来试着转一圈。", result.reply_text)
        self.assertEqual(result.reply_text,"我来试着转一圈。")
        self.assertIsNone(result.action)
        self.assertEqual(result.metrics["action_status"], "failed")
        self.assertEqual(result.metrics["local_action_error_code"], "local_action_output_truncated")
        self.assertEqual(result.metrics["action_rejection_reason"], "local_action_output_truncated")
        speech_events = [event for event in events if event[0] == "reply.speech_ready"]
        self.assertEqual(len(speech_events), 1)
        self.assertNotIn("轨迹生成未完成", speech_events[0][1]["reply_text"])
        self.assertFalse(any(kind == "reply.delta" and "轨迹生成未完成" in data.get("text", "")
                             for kind, data in events))
        self.assertFalse(any(kind == "action.ready" for kind, _data in events))
        prompt = request_bodies[0]["messages"][0]["content"]
        self.assertIn("posture", prompt)
        self.assertIn("不依赖固定关键词", prompt)

    def test_local_action_error_codes_are_fixed_categories(self):
        from urllib.error import HTTPError, URLError
        self.assertEqual(TrialPipeline._local_action_error_code(
            RuntimeError("local_action_output_truncated")), "local_action_output_truncated")
        self.assertEqual(TrialPipeline._local_action_error_code(
            json.JSONDecodeError("private content", "private content", 1)),
            "local_action_malformed_json")
        self.assertEqual(TrialPipeline._local_action_error_code(TimeoutError("secret")),
                         "local_action_timeout")
        self.assertEqual(TrialPipeline._local_action_error_code(URLError("private URL")),
                         "local_action_unavailable")
        self.assertEqual(TrialPipeline._local_action_error_code(
            HTTPError("http://local", 500, "private response", {}, None)),
            "local_action_http_error")
        self.assertEqual(TrialPipeline._local_action_error_code(ValueError("private body")),
                         "local_action_schema_invalid")

    def test_local_action_failure_preserves_completed_cloud_reply(self):
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud("已收到你的挥手请求。"))
        pipeline._local_action = lambda *_args: (_ for _ in ()).throw(TimeoutError("timed out"))
        result = pipeline.process("请挥手。")
        self.assertTrue(result.reply_text.startswith("已收到你的挥手请求。"))
        self.assertEqual(result.reply_text,"已收到你的挥手请求。")
        self.assertIsNone(result.action)
        self.assertEqual(result.metrics["action_status"], "timeout")
        self.assertEqual(result.metrics["local_action_error_code"], "local_action_timeout")

    def test_unknown_local_action_error_is_not_reported_as_service_unavailable(self):
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud("我收到了你的动作请求。"))
        pipeline._local_action = lambda *_args: (_ for _ in ()).throw(RuntimeError("internal failure"))
        result = pipeline.process("请转一圈。")
        self.assertIn("我收到了你的动作请求。", result.reply_text)
        self.assertEqual(result.reply_text,"我收到了你的动作请求。")
        self.assertNotIn("服务不可用", result.reply_text)
        self.assertEqual(result.metrics["local_action_error_code"], "local_action_failed")

    def test_action_contract_allows_sparse_known_joints_and_requires_two_tracks(self):
        joints = {name: 90 for name in ("left_arm_abduct", "left_arm_lift",
                 "right_arm_abduct", "right_arm_lift", "head_lift", "head_yaw")}
        candidate = {"name": "gesture", "label": "gesture", "duration_ms": 1000,
                     "loop": False, "speech": None, "keyframes": [
                         {"t": 0, "joints": dict(joints), "tracks": {"linear": 0, "turn": 0}},
                         {"t": 1000, "joints": dict(joints), "tracks": {"linear": 0, "turn": 0}},
                     ]}
        self.assertEqual(TrialPipeline._action_errors(candidate), [])
        del candidate["keyframes"][0]["joints"]["head_yaw"]
        self.assertEqual(TrialPipeline._action_errors(candidate), [])
        candidate["keyframes"][0]["joints"]["waist"] = 90
        self.assertTrue(TrialPipeline._action_errors(candidate))
        del candidate["keyframes"][0]["joints"]["waist"]
        del candidate["keyframes"][0]["tracks"]["linear"]
        self.assertIn("two tracks required", TrialPipeline._action_errors(candidate))

    def test_cloud_client_preparation_constructs_without_sending_a_request(self):
        import sys
        import types

        calls = []
        module = types.ModuleType("openai")
        module.OpenAI = lambda **kwargs: (calls.append(kwargs) or object())
        pipeline = TrialPipeline({"llm": {"api_key": "test-secret-never-logged",
                                           "model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1")
        with patch.dict(sys.modules, {"openai": module}):
            prepared = pipeline.prepare_cloud_client()
        self.assertEqual(prepared["state"], "ready")
        self.assertIsInstance(prepared["prepare_ms"], float)
        self.assertIsNone(prepared["error_code"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["max_retries"], 0)
        self.assertNotIn("test-secret", repr(prepared))

    def test_cloud_client_prepare_failure_is_safe_and_does_not_block_pipeline(self):
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1")
        prepared = pipeline.prepare_cloud_client()
        self.assertEqual(prepared["state"], "unavailable")
        self.assertEqual(prepared["error_code"], "cloud_config_missing")
        self.assertNotIn("api_key", repr(prepared))

    def test_compact_action_curves_interpolate_only_explicit_joint_channels(self):
        compact = {
            "duration_ms": 1000,
            "joints": {"head_lift": [[0, 90], [1000, 60]],
                       "left_arm_lift": [[0, 90], [500, 130], [1000, 90]]},
            "tracks": {},
        }
        action = TrialPipeline._expand_compact_action(compact)
        self.assertEqual(action["loop"], False)
        self.assertIsNone(action["speech"])
        self.assertEqual([frame["t"] for frame in action["keyframes"]], [0, 500, 1000])
        middle = action["keyframes"][1]
        self.assertEqual(middle["joints"]["head_lift"], 75.0)
        self.assertNotIn("right_arm_lift", middle["joints"])
        self.assertNotIn("right_arm_abduct", middle["joints"])
        self.assertEqual(set(middle["joints"]), {"head_lift", "left_arm_lift"})
        self.assertEqual(middle["tracks"], {"linear": 0, "turn": 0})
        self.assertEqual(TrialPipeline._action_errors(action), [])

        nod = TrialPipeline._expand_compact_action({
            "duration_ms": 1000,
            "joints": {"head_lift": [[0, 90], [300, 70], [700, 105], [1000, 90]]},
            "tracks": {},
        })
        authorized, reason = action_policy.authorize_action(
            "\u8bf7\u70b9\u5934\u3002", nod, expressive_actions_enabled=False)
        self.assertIsNotNone(authorized, reason)

    def test_compact_action_rejects_unknown_duplicate_nonfinite_bounds_and_track_end(self):
        base = {"duration_ms": 1000, "joints": {"head_lift": [[0, 90], [1000, 90]]},
                "tracks": {}}
        cases = []
        cases.append({**base, "joints": {**base["joints"], "waist": []}})
        cases.append({**base, "joints": {"head_lift": [[0, 90], [0, 100]]}})
        cases.append({**base, "joints": {"head_lift": [[0, float("nan")]]}})
        cases.append({**base, "joints": {"head_lift": [[0, 181]]}})
        cases.append({**base, "tracks": {"linear": [[0, 0.5], [1000, 0.5]]}})
        for compact in cases:
            with self.subTest(compact=compact):
                with self.assertRaises(ValueError):
                    TrialPipeline._expand_compact_action(compact)

    def test_visual_wait_is_explicit_or_contextual_not_a_gesture_or_greeting(self):
        for text in ("你好", "请点头", "挥挥手", "把头转向左边看看", "往右看看"):
            self.assertFalse(TrialPipeline._is_visual_request(text, False), text)
        self.assertTrue(TrialPipeline._is_visual_request("看一下画面里有什么", False))
        self.assertFalse(TrialPipeline._is_visual_request("现在呢", False))
        self.assertTrue(TrialPipeline._is_visual_request("现在呢", True))

    def test_voice_tts_starts_before_blocked_action_and_action_waits_until_playback(self):
        from app_runtime import AppRuntime
        from collections import deque
        from device_voice import DeviceVoice, VoiceError, _empty_metrics
        import queue

        allow_cloud = threading.Event()

        class GatedCloud:
            def __init__(self):
                self.calls = []

            @property
            def chat(self):
                return SimpleNamespace(completions=SimpleNamespace(create=self.create))

            def create(self, **kwargs):
                self.calls.append(kwargs)

                class GatedStream(_Stream):
                    def __iter__(self_nonlocal):
                        if not allow_cloud.wait(2):
                            raise TimeoutError("test cloud gate timed out")
                        yield SimpleNamespace(choices=[SimpleNamespace(
                            delta=SimpleNamespace(content=json.dumps({'reply':'收到，我来回答。','end_session':False}) if kwargs.get('response_format') else '收到，我来回答。'))], usage=None)

                stream = GatedStream("")
                return stream

        cloud = GatedCloud()
        pipeline = TrialPipeline({"llm": {"model": "vision-model"},
                                  "pipeline": {"expressive_actions_enabled": False}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=cloud)
        pipeline.bind_sources(device_link=_Link())
        action_started, allow_action = threading.Event(), threading.Event()
        tts_started, allow_tts_finish, tts_finished = (threading.Event(), threading.Event(),
                                                       threading.Event())
        event_lock = threading.Lock()
        event_order = []
        joints = {name: (30 if name.endswith("_abduct") else 90) for name in
                  ("left_arm_abduct", "left_arm_lift", "right_arm_abduct",
                   "right_arm_lift", "head_lift", "head_yaw")}
        nod_down, nod_up = dict(joints), dict(joints)
        nod_down["head_lift"], nod_up["head_lift"] = 70, 105
        candidate = {"name": "nod", "label": "点头", "duration_ms": 1000,
                     "loop": False, "speech": None, "keyframes": [
                         {"t": 0, "joints": dict(joints), "tracks": {"linear": 0, "turn": 0}},
                         {"t": 300, "joints": nod_down, "tracks": {"linear": 0, "turn": 0}},
                         {"t": 700, "joints": nod_up, "tracks": {"linear": 0, "turn": 0}},
                         {"t": 1000, "joints": dict(joints), "tracks": {"linear": 0, "turn": 0}},
                     ]}

        def slow_action(_text, _cancel):
            action_started.set()
            if not allow_action.wait(3):
                raise TimeoutError("test action gate timed out")
            return candidate

        pipeline._local_action = slow_action
        runtime = AppRuntime(pipeline)

        class OwnerLink:
            def __init__(self):
                self.owner = None
                self.calls = []

            def begin_action_voice_playback(self, turn_id, owner_id, generation):
                self.calls.append(("begin", turn_id, owner_id, generation))
                if self.owner is not None:
                    return False
                self.owner = (turn_id, owner_id, generation)
                return True

            def end_action_voice_playback(self, turn_id, owner_id, generation, complete):
                self.calls.append(("end", turn_id, owner_id, generation, complete))
                if self.owner != (turn_id, owner_id, generation):
                    return False
                self.owner = None
                return complete

        link = OwnerLink()
        voice = DeviceVoice.__new__(DeviceVoice)
        voice.link = link
        voice.runtime = runtime
        voice.asr = lambda *_args, **_kwargs: "\u8bf7\u70b9\u5934\u3002"
        voice._lock = threading.RLock()
        voice._closed = threading.Event()
        voice._generation = 1
        voice._cancel = threading.Event()
        voice._active_turn = None
        voice._active_link_generation = 9
        voice._trial_speech_states = {}
        voice._events = queue.Queue(maxsize=64)
        voice._state = {"phase": "thinking", "busy": True, "metrics": _empty_metrics()}
        voice._voice_history = deque(maxlen=12)
        voice._idle_coordinator = None
        voice._session = SimpleNamespace()
        voice._connection = lambda expected=None: {
            "ip": "192.168.31.78", "token": "fake-token", "connection_generation": 9}
        voice._stream_play = lambda _text, cancel, generation, _link_generation, **_kwargs: (
            tts_started.set(),
            allow_tts_finish.wait(2) or (_ for _ in ()).throw(VoiceError("test TTS gate timed out")),
            voice._update_metrics(generation, sent_audio_bytes=4, played_audio_bytes=4,
                                  first_audio_ms=1),
            tts_finished.set(),
        )
        voice._history_event = lambda *_args, **_kwargs: None
        pipeline.bind_sources(device_link=_Link(), voice=voice)
        runtime.add_event_listener(voice.on_runtime_event)
        runtime.add_event_listener(lambda event: event_order.append(event["type"])
                                   if event.get("type") in ("reply.speech_ready", "action.ready",
                                                            "reply.done", "turn.done") else None)
        voice_errors = []

        def run_voice_turn():
            try:
                voice._voice_turn(b"fake pcm", {"generation": 1, "cancel": voice._cancel,
                                                  "mode": "conversation", "job_id": "job-a"}, 9)
            except Exception as exc:
                voice_errors.append(exc)

        voice_thread = threading.Thread(target=run_voice_turn, daemon=True)
        try:
            voice_thread.start()
            self.assertTrue(wait_until(lambda: voice._active_turn is not None),
                            "voice should submit and claim the turn")
            turn_id = voice._active_turn
            allow_cloud.set()
            self.assertTrue(action_started.wait(1))
            self.assertTrue(tts_started.wait(1), "TTS event should precede action completion")
            self.assertEqual(runtime.turn_status(turn_id), "waiting_action")
            allow_tts_finish.set()
            self.assertTrue(tts_finished.wait(1))
            self.assertTrue(wait_until(lambda: link.owner is None))
            self.assertNotIn("action.ready", event_order)
            self.assertNotIn("turn.done", event_order)
            self.assertTrue(voice_thread.is_alive(), "voice must await this turn's action terminal")
            allow_action.set()
            self.assertIsNotNone(runtime.wait_turn(turn_id, timeout=3))
            voice_thread.join(2)
            self.assertFalse(voice_thread.is_alive())
            self.assertEqual(voice_errors, [])
            self.assertEqual(sum(1 for item in link.calls if item[0] == "begin"), 1,
                             "early speech is played once, not replayed at reply.done")
            self.assertEqual(runtime.turn_snapshot(turn_id)["result"]["metrics"]["action_status"],
                             "ready", runtime.turn_snapshot(turn_id))
            self.assertLess(event_order.index("reply.speech_ready"), event_order.index("action.ready"))
            self.assertTrue(tts_finished.is_set())
            self.assertLess(event_order.index("action.ready"), event_order.index("reply.done"))
            self.assertLess(event_order.index("reply.done"), event_order.index("turn.done"))
        finally:
            allow_action.set()
            allow_tts_finish.set()
            allow_cloud.set()
            voice._cancel.set()
            voice_thread.join(1)
            runtime.close()

    def test_cancelled_slow_action_never_emits_late_ready(self):
        pipeline = TrialPipeline({"llm": {"model": "vision-model"}},
                                 action_base_url="http://127.0.0.1:8081/v1",
                                 cloud_client=_Cloud())
        pipeline.bind_sources(device_link=_Link())
        action_started, release = threading.Event(), threading.Event()
        pipeline._local_action = lambda _text, _cancel: (action_started.set(), release.wait(2),
                                                           {"late": True})[2]
        emitted = []
        cancel = threading.Event()
        errors = []

        def process():
            try:
                pipeline.process("请点头。", emit=lambda kind, data=None: emitted.append(kind),
                                 cancel_event=cancel)
            except InterruptedError:
                errors.append("cancelled")

        worker = threading.Thread(target=process)
        worker.start()
        self.assertTrue(action_started.wait(1))
        cancel.set()
        worker.join(1)
        release.set()
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, ["cancelled"])
        self.assertNotIn("action.ready", emitted)

    def test_image_text_cannot_authorize_tracks_without_separate_user_command(self):
        self.assertTrue(TrialPipeline._visual_text_cannot_authorize_tracks(
            "图片上写着向前走，我看看是什么。"))
        self.assertFalse(TrialPipeline._visual_text_cannot_authorize_tracks(
            "图片上写着向前走，请你向前走。"))


if __name__ == "__main__":
    unittest.main()
