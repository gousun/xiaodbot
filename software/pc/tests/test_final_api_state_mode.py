from __future__ import annotations

import unittest
from pathlib import Path

from final_api import FinalApiRouter
from trial_pipeline import TrialApiRouter


class AgentStateModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = FinalApiRouter(base=TrialApiRouter())

    def _state(self, ctx):
        return self.router.handle("GET", "/api/state", {}, None, ctx)

    def test_legacy_trial_state_is_unchanged_without_service_identity(self) -> None:
        status, state = self._state({})
        self.assertEqual(status, 200)
        self.assertEqual(state["mode"], "trial_no_memory")
        self.assertEqual(state["memory"], {"enabled": False})
        self.assertNotIn("face", state)
        self.assertNotIn("maintenance", state)

    def test_full_service_identity_adds_only_safe_feature_metadata(self) -> None:
        identity = {
            "service": "xiaod-pc-agent",
            "protocol": "xiaod.final.service/2",
            "features": {"memory": True, "memory_namespace": "fresh",
                         "face": True, "face_state": "ok", "maintenance": True},
        }
        status, state = self._state({"service_identity": identity})
        self.assertEqual(status, 200)
        self.assertEqual(state["mode"], "agent_continuous")
        self.assertEqual(state["memory"], {"enabled": True, "namespace": "fresh"})
        self.assertEqual(state["face"], {"enabled": True, "status": "ready"})
        self.assertEqual(state["maintenance"], {"enabled": True})
        self.assertNotIn("service_identity", state)
        self.assertNotIn("memory_text", state)

    def test_configured_face_without_start_status_is_not_reported_unavailable(self) -> None:
        identity = {
            "service": "xiaod-pc-agent",
            "protocol": "xiaod.final.service/2",
            "features": {"memory": True, "memory_namespace": "fresh",
                         "face": True, "maintenance": True},
        }
        status, state = self._state({"service_identity": identity})
        self.assertEqual(status, 200)
        self.assertEqual(state["face"], {"enabled": True, "status": "configured"})
        self.assertIn(state["face"]["status"], {"disabled", "configured", "ready", "unavailable"})
        identity["features"]["face_state"] = "synthetic raw detail"
        status, state = self._state({"service_identity": identity})
        self.assertEqual(status, 200)
        self.assertEqual(state["face"]["status"], "configured")
        self.assertNotIn("synthetic raw detail", repr(state))

    def test_new_mode_does_not_open_trial_rejected_legacy_routes(self) -> None:
        ctx = {"service_identity": {
            "service": "xiaod-pc-agent", "protocol": "xiaod.final.service/2",
            "features": {"memory": True, "memory_namespace": "fresh",
                         "face": False, "maintenance": True},
        }}
        cases = (("GET", "/api/memory/search?q=synthetic"),
                 ("GET", "/api/memory/tree"),
                 ("GET", "/api/agent/jobs?limit=20"),
                 ("POST", "/api/agent/organize"),
                 ("GET", "/api/config"), ("POST", "/api/config"))
        for method, path in cases:
            with self.subTest(method=method, path=path):
                status, payload = self.router.handle(method, path, {}, b"{}", ctx)
                self.assertEqual(status, 403)
                self.assertEqual(payload["error"], "trial_route_disabled")

    def test_ui_marks_new_mode_and_keeps_legacy_interfaces_blocked(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "web" / "robot.js").read_text(
            encoding="utf-8")
        self.assertIn('data.mode === "agent_continuous"', source)
        self.assertIn("legacyInterfacesBlocked = trialModeActive || agentContinuousMode", source)
        self.assertIn('settingsButton.disabled = !consoleModeKnown || legacyInterfacesBlocked', source)
        self.assertIn("持续会话 · 新记忆", source)
        self.assertIn("从全新空库开始，不导入旧记忆", source)
        self.assertIn('if (!consoleModeKnown || legacyInterfacesBlocked) return;', source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
