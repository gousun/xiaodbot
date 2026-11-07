"""R12/H: enrollment guidance must stay cancellable while a prompt plays."""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import face_enrollment as fe  # noqa: E402


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeHead:
    def __init__(self) -> None:
        self.acquired = []
        self.released = []
        self.centers = []
        self.terminal_after = 1
        self.polls = 0
        self.release_failures = 0

    def acquire(self, *, session_token, connection_generation, request_id=None):
        self.acquired.append((session_token, connection_generation, request_id))

    def send_center_action(self, *, session_token, connection_generation, request_id,
                           action=None):
        self.centers.append(request_id)
        self.last_action = action
        self.polls = 0

    def poll_terminal(self):
        if not self.centers:
            return None
        self.polls += 1
        if self.polls < self.terminal_after:
            return None
        return fe.TerminalReceipt(request_id=self.centers[-1],
                                  session_token="sess-1",
                                  connection_generation=7,
                                  status="done")

    def release(self, *, session_token, connection_generation):
        if self.release_failures > 0:
            self.release_failures -= 1
            raise RuntimeError("release failed")
        self.released.append((session_token, connection_generation))


class BlockingAsyncVoice:
    """Playback that never finishes until cancelled (real blocking behaviour)."""

    def __init__(self) -> None:
        self.begun = []
        self.cancelled = []
        self.finished = threading.Event()

    def begin_say(self, text, *, session_token, connection_generation, epoch):
        say_id = "say-%d" % (len(self.begun) + 1)
        self.begun.append((say_id, text, session_token, connection_generation))
        return say_id

    def poll_say(self, say_id):
        if self.finished.is_set():
            return "done"
        return "pending"

    def cancel_say(self, say_id):
        self.cancelled.append(say_id)


class EmptyFrames:
    def __init__(self) -> None:
        self.calls = 0

    def latest(self):
        self.calls += 1
        return None


class FakeRegistry:
    def __init__(self) -> None:
        self.enrolled = []
        self.model_id = "fake-model"

    def enroll_person(self, name, samples):
        self.enrolled.append((name, len(samples)))
        return "person-1"


def make_enrollment(clock, voice):
    head = FakeHead()
    frames = EmptyFrames()
    registry = FakeRegistry()
    enrollment = fe.FaceEnrollment(
        registry, head, voice, frames, async_voice=voice, now_fn=clock,
        config=fe.EnrollmentConfig(total_timeout_s=60.0, pose_timeout_s=30.0))
    return enrollment, head, frames, registry


class EnrollmentCancelTests(unittest.TestCase):
    def test_cancel_is_bounded_while_the_prompt_plays(self) -> None:
        clock = Clock()
        voice = BlockingAsyncVoice()
        enrollment, head, frames, registry = make_enrollment(clock, voice)
        self.assertEqual(enrollment.start(session_token="sess-1",
                                          connection_generation=7), "started")
        self.assertEqual(enrollment.submit_name("张三"), "accepted")
        enrollment.tick()                       # collecting -> acquiring head
        enrollment.tick()                       # acquire + dispatch center
        enrollment.tick()                       # terminal -> guiding, begin say
        state = enrollment.state()
        self.assertEqual(state["state"], "guiding")
        self.assertEqual(len(voice.begun), 1, "the pose prompt has started")
        calls_before = frames.calls
        started = time.monotonic()
        result = enrollment.cancel("user_cancel")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5,
                        "cancel must not wait for playback to finish")
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(voice.cancelled, ["say-1"],
                         "the in-flight prompt is interrupted")
        # No sampling, no late save after the cancel.
        for _ in range(3):
            enrollment.tick()
        self.assertEqual(frames.calls, calls_before,
                         "a cancelled enrollment must not keep sampling")
        self.assertEqual(registry.enrolled, [], "nothing may be saved late")

    def test_prompt_pending_blocks_sampling_until_done(self) -> None:
        clock = Clock()
        voice = BlockingAsyncVoice()
        enrollment, head, frames, registry = make_enrollment(clock, voice)
        enrollment.start(session_token="sess-1", connection_generation=7)
        enrollment.submit_name("张三")
        enrollment.tick()
        enrollment.tick()
        for _ in range(3):
            enrollment.tick()
        self.assertEqual(frames.calls, 0,
                         "while the prompt plays no frame is sampled at all")
        voice.finished.set()
        enrollment.tick()                       # prompt completes now
        enrollment.tick()
        self.assertGreaterEqual(frames.calls, 1,
                                "sampling resumes after playback completes")

    def test_cancel_before_any_prompt_is_cheap(self) -> None:
        clock = Clock()
        voice = BlockingAsyncVoice()
        enrollment, head, frames, registry = make_enrollment(clock, voice)
        enrollment.start(session_token="sess-1", connection_generation=7)
        started = time.monotonic()
        result = enrollment.cancel("key")
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(voice.cancelled, [])


if __name__ == "__main__":
    unittest.main()
