import unittest
from pathlib import Path

import person_attribution
from person_attribution import (
    PersonAttribution,
    RESULT_AWAITING_CONFIRM,
    RESULT_CONFIRMED,
    RESULT_STALE,
    STATE_AWAIT_CONFIRM,
    STATE_BOUND,
    STATE_IDLE,
)

assert Path(person_attribution.__file__).resolve() == (
    Path(__file__).resolve().parents[1] / "person_attribution.py"
).resolve(), "candidate_module_not_pinned"


PERSONS = [{"person_id": "synthetic-person-b", "name": "Synthetic B"}]
A = {"session_token": "synthetic-session-a", "voice_epoch": 11,
     "connection_generation": 1}
B = {"session_token": "synthetic-session-b", "voice_epoch": 11,
     "connection_generation": 2}


def bound_person(session):
    flow = PersonAttribution(persons_provider=lambda: PERSONS)
    flow.start(source="voice", **session)
    pending = flow.commit_turn(text="Synthetic B", user_row_id=101,
                               **session)
    if pending["result"] != RESULT_AWAITING_CONFIRM:
        raise AssertionError("synthetic_name_not_accepted")
    confirmed = flow.commit_turn(text="确认", user_row_id=102,
                                 **session)
    if confirmed["result"] != RESULT_CONFIRMED:
        raise AssertionError("synthetic_binding_not_confirmed")
    return flow


class StaleSessionIsolationTests(unittest.TestCase):
    def test_stale_current_rejects_a_without_deleting_confirmed_b(self):
        flow = bound_person(B)

        self.assertIsNone(flow.current(**A))
        self.assertEqual(flow.status()["state"], STATE_BOUND)
        still_bound = flow.current(**B)
        self.assertIsNotNone(still_bound)
        self.assertEqual(still_bound.session_token, B["session_token"])

    def test_late_a_commit_does_not_reset_b_await_confirm(self):
        flow = PersonAttribution(persons_provider=lambda: PERSONS)
        flow.start(source="voice", **B)
        result = flow.commit_turn(text="Synthetic B", user_row_id=201,
                                  **B)
        self.assertEqual(result["result"], RESULT_AWAITING_CONFIRM)
        before = flow.status()

        stale = flow.commit_turn(text="确认", user_row_id=202, **A)
        self.assertEqual(stale["result"], RESULT_STALE)
        self.assertIsNone(stale["person"])
        after = flow.status()
        self.assertEqual(after["state"], STATE_AWAIT_CONFIRM)
        self.assertEqual(after["prompt"], before["prompt"])
        self.assertEqual(after["owner"], before["owner"])
        self.assertEqual(after["person"], before["person"])
        confirmed = flow.commit_turn(text="确认", user_row_id=203, **B)
        self.assertEqual(confirmed["result"], RESULT_CONFIRMED)
        self.assertEqual(flow.status()["state"], STATE_BOUND)

    def test_real_session_change_revokes_old_a_binding(self):
        flow = bound_person(A)

        flow.on_session_changed(**B)
        self.assertIsNone(flow.current(**A))
        self.assertIsNone(flow.current(**B))
        self.assertEqual(flow.status()["state"], STATE_IDLE)

    def test_stale_start_and_ui_confirm_cannot_replace_known_b(self):
        flow = bound_person(B)
        before = flow.status()

        stale_start = flow.start(source="voice", **A)
        self.assertEqual(stale_start["result"], RESULT_STALE)
        self.assertIsNone(stale_start["person"])
        self.assertEqual(flow.status()["state"], before["state"])
        self.assertEqual(flow.status()["prompt"], before["prompt"])
        self.assertEqual(flow.status()["person"], before["person"])

        stale_ui = flow.confirm_ui(name="Synthetic B", user_row_id=301,
                                   **A)
        self.assertEqual(stale_ui["result"], RESULT_STALE)
        self.assertIsNone(stale_ui["person"])
        self.assertEqual(flow.status()["state"], STATE_BOUND)
        still_bound = flow.current(**B)
        self.assertIsNotNone(still_bound)

    def test_lifecycle_change_retires_scope_even_after_cancel(self):
        flow = bound_person(A)
        flow.cancel("synthetic_cancel")
        flow.on_session_changed(**B)

        stale_start = flow.start(source="voice", **A)
        self.assertEqual(stale_start["result"], RESULT_STALE)
        self.assertEqual(flow.status()["state"], STATE_IDLE)
        valid = flow.start(source="voice", **B)
        self.assertEqual(valid["result"], "awaiting_name")


if __name__ == "__main__":
    unittest.main()

