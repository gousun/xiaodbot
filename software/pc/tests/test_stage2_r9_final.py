"""R9 final wiring: credentials, per-call transport budget, new-frame wait.

All construction goes through ``run_trial.build_agent_capabilities`` with
injected factories/credential providers -- no real secret, no real API, no
``main`` execution.
"""
from __future__ import annotations


import json
import os
import threading
import time
import unittest
from dataclasses import dataclass

import run_trial
import trial_pipeline as tp
from agent_decider import TurnToken
from device_voice import DeviceVoice


ACCOUNT_ID = "0123456789abcdef0123456789abcdef"
FAKE_TOKEN = "fake-token-value-not-real"


@dataclass
class FakeCredentials:
    account_id: str
    token: str


class FakeLink:
    def status(self) -> dict:
        return {"device": {"connected": True,
                           "capabilities": ["voice", "auto_capture", "wake_word"]},
                "manual": {"enabled": False}, "maintenance": {"active": False}}

    def ota_connection(self) -> dict:
        return {"ip": "127.0.0.1", "token": "sess-1", "connection_generation": 7}


@dataclass
class FakeCameraFrame:
    jpeg: bytes
    width: int
    height: int
    sequence: int
    frame_age_ms: int
    fetched_at: float
    connection_identity: tuple
    transport: str = "http_legacy"


class SequencedPipeline:
    """Publishes frames only after ``ready_after`` snapshot calls."""

    def __init__(self, ready_after: int = 0, describe_text="有人进入"):
        self.ready_after = ready_after
        self.calls = {"vision": 0, "describe": 0}
        self.describe_text = describe_text
        self.bound = {}
        self.frame = None

    def vision_snapshot(self, now=None):
        self.calls["vision"] += 1
        if self.calls["vision"] <= self.ready_after:
            return None, {"included": False, "reason": "no_frame"}
        if self.frame is None:
            now = time.monotonic()
            self.frame = FakeCameraFrame(
                jpeg=b"\xff\xd8fake", width=640, height=480,
                sequence=self.calls["vision"], frame_age_ms=100,
                fetched_at=now - 0.1, connection_identity=("sess-1", 7))
        return self.frame, {"included": True, "reason": "fresh"}

    def describe_frame(self, image_bytes, *, cancel_event=None):
        self.calls["describe"] += 1
        return self.describe_text

    def bind_decider(self, decider, on_end_suggested=None):
        self.bound["decider"] = decider

    def bind_session_epoch_provider(self, provider):
        self.bound["epoch_provider"] = provider

    def bind_context_hooks(self, *, presence=None, retrieval=None):
        self.bound["presence"] = presence
        self.bound["retrieval"] = retrieval


class SpeakAdapter:
    """Observation adapter that always votes to speak."""

    def decide(self, state, questions, *, images=None, timeout=None):
        class _D:
            answers = {"should_speak": {"noul": 0.95},
                       "topic": {"choice": "person_present"}}
        return _D()


class RecordingInnerAdapter:
    """Stands in for CloudflareClefAdapter; records the transport timeout."""

    created: list = []

    def __init__(self, timeout_sec: float):
        self.timeout_sec = timeout_sec
        RecordingInnerAdapter.created.append(self)

    def decide(self, state, questions, *, images=None):
        class _D:
            answers = {"use_camera": {"noul": 0.9}, "plan_action": {"noul": 0.1},
                       "end_session": {"noul": 0.1}, "retrieve_memory": {"noul": 0.1}}
        return _D()


def make_voice() -> DeviceVoice:
    voice = DeviceVoice(FakeLink(), None,
                        {"speech": {"conversation": {"session_mode": "continuous"}}})
    voice._available = lambda _mode: (True, "")
    return voice


def activate_session(voice: DeviceVoice):
    epoch = voice._session.activate()
    voice._session_epoch = epoch
    voice._session_link = ("sess-1", 7)
    voice._state.update(busy=True, phase="recording")
    return epoch


def make_caps(pipeline=None, *, credentials=None, adapter_factory=None,
              credential_provider=None, config=None):
    pipeline = pipeline if pipeline is not None else SequencedPipeline()
    voice = make_voice()
    caps = run_trial.build_agent_capabilities(
        config if config is not None else {}, pipeline=pipeline, voice=voice,
        camera=None, adapter_factory=adapter_factory,
        credential_provider=credential_provider if credential_provider is not None
        else (lambda: credentials if credentials is not None else (_ for _ in ()).throw(
            RuntimeError("no credentials"))))
    return caps, pipeline, voice


class CredentialWiringTests(unittest.TestCase):
    def test_patched_credentials_build_the_token_provider_adapter(self) -> None:
        caps, pipeline, voice = make_caps(
            credentials=FakeCredentials(ACCOUNT_ID, FAKE_TOKEN))
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        self.assertTrue(caps["decider_configured"])
        adapter = caps["decider"]._adapter
        self.assertIsInstance(adapter, run_trial.BudgetedClefAdapter)
        # the token is only reachable through the provider closure
        self.assertEqual(adapter._token_provider(), FAKE_TOKEN)
        self.assertEqual(adapter._account_id, ACCOUNT_ID)

    def test_token_never_lingers_in_env_or_state(self) -> None:
        caps, pipeline, voice = make_caps(
            credentials=FakeCredentials(ACCOUNT_ID, FAKE_TOKEN))
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        activate_session(voice)
        for key in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"):
            self.assertNotIn(key, set(os.environ.keys()))
        ctx = {"runtime": None, "pipeline": pipeline, "device_camera": None,
               "device_voice": voice, "device_link": FakeLink(),
               "agent": caps["decider"], "agent_observer": caps["observer"]}
        status, payload = tp.TrialApiRouter().handle("GET", "/api/state", {}, b"", ctx)
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(FAKE_TOKEN, blob)
        self.assertNotIn(ACCOUNT_ID, blob)
        self.assertNotIn("dpapi", blob.lower())
        self.assertNotIn("windows_cloud_credentials", blob)

    def test_missing_credentials_degrade_without_lying(self) -> None:
        def boom():
            raise RuntimeError("store unavailable")

        caps, pipeline, voice = make_caps(credential_provider=boom)
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        self.assertIsNone(caps["adapter"])
        self.assertFalse(caps["decider"].status()["configured"])
        decision = caps["decider"].decide(TurnToken(1, "t1"), "你好")
        self.assertEqual(decision.reason, "clef_not_configured")

    def test_transport_timeout_is_the_remaining_budget(self) -> None:
        RecordingInnerAdapter.created.clear()
        adapter = run_trial.BudgetedClefAdapter(
            ACCOUNT_ID, token_provider=lambda: FAKE_TOKEN,
            inner_factory=RecordingInnerAdapter)
        decision_ready = adapter.decide({"text": "hi"}, {"q": {}}, timeout=0.7)
        self.assertEqual(len(RecordingInnerAdapter.created), 1)
        self.assertEqual(RecordingInnerAdapter.created[0].timeout_sec, 0.7)
        # R10: the floor is 0.05 s, so small remaining budgets are honoured
        adapter.decide({"text": "hi"}, {"q": {}}, timeout=0.2)
        self.assertEqual(RecordingInnerAdapter.created[1].timeout_sec, 0.2)
        adapter.decide({"text": "hi"}, {"q": {}}, timeout=0.01)
        self.assertEqual(RecordingInnerAdapter.created[2].timeout_sec, 0.05)

    def test_decider_budget_reaches_the_adapter(self) -> None:
        RecordingInnerAdapter.created.clear()

        def factory(policy_timeout):
            self.assertAlmostEqual(policy_timeout, 0.6, places=3)
            return run_trial.BudgetedClefAdapter(
                ACCOUNT_ID, token_provider=lambda: FAKE_TOKEN,
                inner_factory=RecordingInnerAdapter)

        caps, pipeline, voice = make_caps(
            adapter_factory=factory,
            config={"agent": {"decision_timeout_sec": 0.6}})
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        decision = caps["decider"].decide(TurnToken(1, "t1"), "你好")
        self.assertTrue(decision.available)
        self.assertAlmostEqual(RecordingInnerAdapter.created[0].timeout_sec, 0.6,
                               places=3)


class NewFrameWaitTests(unittest.TestCase):
    def test_request_frame_waits_for_a_really_new_frame(self) -> None:
        pipeline = SequencedPipeline(ready_after=2)   # camera publishes late
        caps, pipeline, voice = make_caps(
            pipeline=pipeline, adapter_factory=lambda _t: SpeakAdapter())
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        epoch = activate_session(voice)
        started = time.monotonic()
        caps["idle_gap_handler"](1.0)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(pipeline.calls["vision"], 3,
                                "must poll until the camera publishes")
        self.assertLess(elapsed, 1.2, "and still finish inside the gap budget")
        self.assertTrue(caps["observer"].drain(1.0))
        self.assertEqual(voice.proactive_status()["queued"], 1)

    def test_same_sequence_is_never_adjudicated_twice(self) -> None:
        pipeline = SequencedPipeline(ready_after=0)
        caps, pipeline, voice = make_caps(
            pipeline=pipeline, adapter_factory=lambda _t: SpeakAdapter())
        self.addCleanup(run_trial.close_agent_capabilities, caps)
        activate_session(voice)
        caps["idle_gap_handler"](1.0)
        self.assertTrue(caps["observer"].drain(1.0))
        self.assertEqual(voice.proactive_status()["queued"], 1)
        voice._drop_proactive("test_clear")
        # 10 s later the throttle allows a new attempt, but the camera still
        # serves the same sequence: no second adjudication, no second queue.
        caps["observer"]._last_attempt = time.monotonic() - 10.0
        caps["idle_gap_handler"](1.0)
        self.assertTrue(caps["observer"].drain(1.0))
        self.assertEqual(voice.proactive_status()["queued"], 1,
                         "the consumed sequence must not be re-observed")


class DeadlinePassingTests(unittest.TestCase):
    def test_process_passes_cancel_and_deadline(self) -> None:
        seen = {}

        class Recorder:
            def decide(self, token, text, *, has_image=False,
                       cancel_event=None, deadline=None):
                seen["cancel"] = cancel_event
                seen["deadline"] = deadline
                seen["token"] = token
                from agent_decider import TurnDecision
                return TurnDecision(token=token, configured=True, available=True,
                                    use_camera=False, plan_action=False,
                                    end_session=False, reason="ok")

        pipeline = tp.TrialPipeline({}, action_base_url="http://127.0.0.1:1/v1")
        pipeline._cloud_reply = lambda *a, **k: "好的"
        pipeline.bind_decider(Recorder())
        cancel = threading.Event()
        pipeline.process("你好", turn_id="t9", session_epoch=3,
                         cancel_event=cancel, decision_deadline=123.0)
        self.assertIs(seen["cancel"], cancel)
        self.assertEqual(seen["deadline"], 123.0)
        self.assertEqual(seen["token"].session_epoch, 3)
        self.assertEqual(seen["token"].turn_id, "t9")


class LifecycleTests(unittest.TestCase):
    def test_import_has_no_side_effects(self) -> None:
        # building must not have started anything; only construction may
        baseline = threading.active_count()
        import importlib
        importlib.reload(run_trial)
        self.assertEqual(threading.active_count(), baseline)

    def test_full_lifecycle_close_is_bounded(self) -> None:
        caps, pipeline, voice = make_caps(
            credentials=FakeCredentials(ACCOUNT_ID, FAKE_TOKEN))
        epoch = activate_session(voice)
        caps["idle_gap_handler"](1.0)
        started = time.monotonic()
        run_trial.close_agent_capabilities(caps)
        self.assertLess(time.monotonic() - started, 2.5)
        decision = caps["decider"].decide(TurnToken(2, "t-after"), "你好")
        self.assertEqual(decision.reason, "decider_closed")


if __name__ == "__main__":
    unittest.main()
