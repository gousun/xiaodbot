"""Tests for the action model (validate / sample / builtins / JSON round trip).

Stdlib-only unittest with no third-party imports, like the other test
modules in this package.
"""

from __future__ import annotations

import unittest

import action_model as am


def valid_spec() -> dict:
    """The canonical example from the design doc (a valid action)."""
    return {
        "name": "wave",
        "label": "挥手打招呼",
        "duration_ms": 1800,
        "loop": False,
        "speech": "你好呀！",
        "keyframes": [
            {"t": 0, "joints": {"right_arm_lift": 90, "right_arm_abduct": 30, "head_lift": 45}},
            {"t": 500, "joints": {"right_arm_lift": 140, "right_arm_abduct": 60, "head_lift": 60}},
            {"t": 1100, "joints": {"right_arm_lift": 130, "right_arm_abduct": 40}},
            {"t": 1800, "joints": {"right_arm_lift": 90, "right_arm_abduct": 30, "head_lift": 45}},
        ],
    }


def simple_two_frame() -> dict:
    """Two keyframes on one joint and one track, easy to hand-compute."""
    return {
        "name": "poke",
        "duration_ms": 1000,
        "keyframes": [
            {"t": 0, "joints": {"head_lift": 90}, "tracks": {"linear": 0.0}},
            {"t": 1000, "joints": {"head_lift": 140}, "tracks": {"linear": 1.0}},
        ],
    }


class TestValidate(unittest.TestCase):
    def test_valid_spec_passes(self):
        self.assertEqual(am.validate_action(valid_spec()), [])

    def test_non_dict_spec_rejected(self):
        self.assertNotEqual(am.validate_action("wave"), [])
        self.assertNotEqual(am.validate_action(None), [])

    def test_name_must_be_non_empty_string(self):
        spec = valid_spec()
        spec["name"] = ""
        self.assertTrue(any("name" in e for e in am.validate_action(spec)))
        spec["name"] = 42
        self.assertTrue(any("name" in e for e in am.validate_action(spec)))

    def test_duration_ms_must_be_positive_int(self):
        for bad in (0, -5, 1.5, "1000", True):
            spec = valid_spec()
            spec["duration_ms"] = bad
            self.assertTrue(
                any("duration_ms" in e for e in am.validate_action(spec)),
                f"duration_ms={bad!r} should be rejected",
            )

    def test_unknown_joint_name_rejected(self):
        spec = valid_spec()
        spec["keyframes"][0]["joints"]["elbow"] = 90
        self.assertTrue(any("elbow" in e for e in am.validate_action(spec)))

    def test_angle_out_of_range_rejected(self):
        for bad in (-1, 181):
            spec = valid_spec()
            spec["keyframes"][1]["joints"]["right_arm_lift"] = bad
            self.assertTrue(
                any("right_arm_lift" in e for e in am.validate_action(spec)),
                f"angle={bad} should be rejected",
            )
        spec = valid_spec()
        spec["keyframes"][1]["joints"]["right_arm_lift"] = "high"
        self.assertTrue(any("right_arm_lift" in e for e in am.validate_action(spec)))

    def test_boundary_angles_and_tracks_accepted(self):
        spec = valid_spec()
        spec["keyframes"][0]["joints"]["right_arm_lift"] = 0
        spec["keyframes"][1]["joints"]["right_arm_lift"] = 180
        spec["keyframes"][1]["tracks"] = {"linear": -1.0, "turn": 1.0}
        self.assertEqual(am.validate_action(spec), [])

    def test_track_out_of_range_rejected(self):
        spec = valid_spec()
        spec["keyframes"][0]["tracks"] = {"linear": 1.5}
        self.assertTrue(any("linear" in e for e in am.validate_action(spec)))
        spec["keyframes"][0]["tracks"] = {"turn": -1.5}
        self.assertTrue(any("turn" in e for e in am.validate_action(spec)))

    def test_unknown_track_name_rejected(self):
        spec = valid_spec()
        spec["keyframes"][0]["tracks"] = {"hover": 0.5}
        self.assertTrue(any("hover" in e for e in am.validate_action(spec)))

    def test_keyframes_must_be_non_empty_list(self):
        for bad in ([], None, "x"):
            spec = valid_spec()
            spec["keyframes"] = bad
            self.assertTrue(any("keyframes" in e for e in am.validate_action(spec)))

    def test_t_must_be_non_negative_int(self):
        for bad in (-1, 0.5, "0", True):
            spec = valid_spec()
            spec["keyframes"][1]["t"] = bad
            self.assertTrue(
                any(".t " in e for e in am.validate_action(spec)),
                f"t={bad!r} should be rejected",
            )

    def test_t_not_strictly_increasing_rejected(self):
        spec = valid_spec()
        spec["keyframes"][2]["t"] = 500  # equal to previous frame
        self.assertTrue(any("increasing" in e for e in am.validate_action(spec)))
        spec["keyframes"][2]["t"] = 100  # less than previous frame
        self.assertTrue(any("increasing" in e for e in am.validate_action(spec)))

    def test_t_beyond_duration_rejected(self):
        spec = valid_spec()
        spec["keyframes"][3]["t"] = 1801
        self.assertTrue(any("exceeds" in e for e in am.validate_action(spec)))

    def test_loop_and_speech_type_checked(self):
        spec = valid_spec()
        spec["loop"] = "yes"
        self.assertTrue(any("loop" in e for e in am.validate_action(spec)))
        spec = valid_spec()
        spec["speech"] = 3
        self.assertTrue(any("speech" in e for e in am.validate_action(spec)))
        spec = valid_spec()
        spec["loop"] = True
        spec["speech"] = None
        self.assertEqual(am.validate_action(spec), [])


class TestSample(unittest.TestCase):
    def test_midpoint_interpolation_values(self):
        state = am.sample(simple_two_frame(), 500)
        self.assertAlmostEqual(state["joints"]["head_lift"], 115.0)  # 90..140
        self.assertAlmostEqual(state["tracks"]["linear"], 0.5)  # 0..1

    def test_quarter_point_interpolation(self):
        state = am.sample(simple_two_frame(), 250)
        self.assertAlmostEqual(state["joints"]["head_lift"], 102.5)  # 90 + 50*0.25
        self.assertAlmostEqual(state["tracks"]["linear"], 0.25)

    def test_exact_keyframe_times_return_stored_values(self):
        state = am.sample(simple_two_frame(), 1000)
        self.assertEqual(state["joints"]["head_lift"], 140)
        self.assertEqual(state["tracks"]["linear"], 1.0)

    def test_out_of_range_clamps_to_endpoints(self):
        spec = simple_two_frame()
        first = am.sample(spec, -50)
        self.assertEqual(first["joints"]["head_lift"], 90)
        self.assertEqual(first["tracks"]["linear"], 0.0)
        last = am.sample(spec, 99999)
        self.assertEqual(last["joints"]["head_lift"], 140)
        self.assertEqual(last["tracks"]["linear"], 1.0)

    def test_loop_wraps_by_modulo(self):
        spec = simple_two_frame()
        spec["loop"] = True
        wrapped = am.sample(spec, 1200)  # 1200 % 1000 = 200 -> 20% between frames
        self.assertAlmostEqual(wrapped["joints"]["head_lift"], 100.0)  # 90 + 50*0.2
        self.assertAlmostEqual(wrapped["tracks"]["linear"], 0.2)
        self.assertEqual(am.sample(spec, 1000), am.sample(spec, 0))

    def test_missing_joint_carries_previous_frame(self):
        # wave: head_lift appears at t=0 (45) and t=500 (60), missing at t=1100.
        spec = valid_spec()
        at_800 = am.sample(spec, 800)
        self.assertAlmostEqual(at_800["joints"]["head_lift"], 60)  # carried from t=500
        at_1100 = am.sample(spec, 1100)
        self.assertEqual(at_1100["joints"]["head_lift"], 60)

    def test_first_frame_missing_joint_defaults_to_neutral(self):
        spec = {
            "name": "minimal",
            "duration_ms": 100,
            "keyframes": [
                {"t": 0, "joints": {"head_lift": 120}},
                {"t": 100, "joints": {"left_arm_lift": 100}},
            ],
        }
        self.assertEqual(am.validate_action(spec), [])
        state = am.sample(spec, 50)
        # head_lift missing from the last frame carries 120 forward.
        self.assertAlmostEqual(state["joints"]["head_lift"], 120)
        # left_arm_lift missing from the first frame starts at neutral 90 -> 100.
        self.assertAlmostEqual(state["joints"]["left_arm_lift"], 95.0)
        # Joints never mentioned anywhere stay neutral.
        self.assertEqual(state["joints"]["right_arm_lift"], 90)
        self.assertEqual(state["joints"]["right_arm_abduct"], 90)

    def test_missing_tracks_default_to_zero(self):
        state = am.sample(valid_spec(), 900)
        self.assertEqual(state["tracks"], {"linear": 0, "turn": 0})

    def test_sample_always_returns_all_five_joints(self):
        for t_ms in (0, 1, 250, 900, 1800, 5000):
            state = am.sample(valid_spec(), t_ms)
            self.assertEqual(set(state["joints"].keys()), set(am.JOINTS))
            self.assertEqual(set(state["tracks"].keys()), {"linear", "turn"})

    def test_neutral_joints_stay_neutral(self):
        state = am.sample(valid_spec(), 0)
        for joint in ("left_arm_abduct", "left_arm_lift"):
            self.assertEqual(state["joints"][joint], 90)


class TestBuiltins(unittest.TestCase):
    def test_builtin_count_at_least_12(self):
        self.assertGreaterEqual(len(am.builtin_actions()), 12)

    def test_all_required_builtin_names_present(self):
        names = set(am.builtin_actions())
        for required in (
            "standby", "nod", "shake_head", "wave", "look_left", "look_right",
            "head_up", "forward", "backward", "turn_left", "turn_right",
            "stop", "happy", "sad",
        ):
            self.assertIn(required, names)

    def test_every_builtin_validates(self):
        for name, spec in am.builtin_actions().items():
            self.assertEqual(am.validate_action(spec), [], f"{name} must validate")

    def test_builtins_are_fresh_copies(self):
        first = am.builtin_actions()
        first["wave"]["duration_ms"] = 1
        self.assertEqual(am.builtin_actions()["wave"]["duration_ms"], 1800)

    def test_motion_sign_semantics(self):
        builtins = am.builtin_actions()
        self.assertGreater(builtins["forward"]["keyframes"][0]["tracks"]["linear"], 0)
        self.assertLess(builtins["backward"]["keyframes"][0]["tracks"]["linear"], 0)
        self.assertGreater(builtins["turn_left"]["keyframes"][0]["tracks"]["turn"], 0)
        self.assertLess(builtins["turn_right"]["keyframes"][0]["tracks"]["turn"], 0)
        for name in ("turn_left", "turn_right"):
            self.assertEqual(
                builtins[name]["keyframes"][0]["tracks"]["linear"], 0.0,
                f"{name} should not drive forward while turning",
            )
        self.assertEqual(builtins["stop"]["keyframes"][0]["tracks"]["linear"], 0.0)
        self.assertEqual(builtins["stop"]["keyframes"][0]["tracks"]["turn"], 0.0)

    def test_sampled_builtins_stay_in_physical_limits(self):
        for name, spec in am.builtin_actions().items():
            for t_ms in range(0, spec["duration_ms"] + 200, 100):
                state = am.sample(spec, t_ms)
                for angle in state["joints"].values():
                    self.assertGreaterEqual(angle, am.JOINT_MIN, f"{name}@{t_ms}")
                    self.assertLessEqual(angle, am.JOINT_MAX, f"{name}@{t_ms}")
                for value in state["tracks"].values():
                    self.assertGreaterEqual(value, am.TRACK_MIN, f"{name}@{t_ms}")
                    self.assertLessEqual(value, am.TRACK_MAX, f"{name}@{t_ms}")


class TestJsonRoundTrip(unittest.TestCase):
    def test_dump_load_round_trip_is_lossless(self):
        spec = valid_spec()
        text = am.dump_action(spec)
        self.assertIsInstance(text, str)
        loaded = am.load_action(text)
        self.assertEqual(loaded, spec)
        self.assertEqual(am.dump_action(loaded), text)

    def test_load_accepts_dict_and_unicode_survives(self):
        spec = valid_spec()
        loaded = am.load_action(dict(spec))
        self.assertEqual(loaded["speech"], "你好呀！")
        self.assertEqual(loaded["label"], "挥手打招呼")

    def test_load_action_invalid_json_raises(self):
        with self.assertRaises(ValueError):
            am.load_action("{not json")

    def test_load_action_non_object_json_raises(self):
        with self.assertRaises(ValueError):
            am.load_action("[1, 2, 3]")

    def test_load_action_invalid_structure_raises_with_validate_result(self):
        spec = valid_spec()
        spec["keyframes"][1]["joints"]["right_arm_lift"] = 999
        try:
            am.load_action(spec)
        except ValueError as exc:
            self.assertIn("right_arm_lift", str(exc))
            self.assertIn("invalid action spec", str(exc))
        else:
            self.fail("ValueError not raised")

    def test_load_action_rejects_other_types(self):
        for bad in (42, None, [valid_spec()]):
            with self.assertRaises(ValueError):
                am.load_action(bad)


# ---- 0020 (R2)：动作能力边界（关节规则） ----

class TestJointRules(unittest.TestCase):
    def test_unknown_yaw_axis_rejected_with_joint_name_in_error(self):
        spec = valid_spec()
        spec["keyframes"][0]["joints"]["waist_yaw"] = 90
        errors = am.validate_action(spec)
        self.assertTrue(any("waist_yaw" in e for e in errors), f"errors={errors}")

    def test_invented_joint_waist_rejected(self):
        spec = valid_spec()
        spec["keyframes"][0]["joints"]["waist"] = 90
        errors = am.validate_action(spec)
        self.assertTrue(any("waist" in e for e in errors), f"errors={errors}")

    def test_all_six_joints_at_boundaries_accepted(self):
        for angle in (0, 90, 180):
            spec = valid_spec()
            spec["keyframes"][0]["joints"] = {
                "left_arm_abduct": angle,
                "left_arm_lift": angle,
                "right_arm_abduct": angle,
                "right_arm_lift": angle,
                "head_lift": angle,
                "head_yaw": angle,
            }
            self.assertEqual(am.validate_action(spec), [], f"angle={angle} should pass")
            self.assertEqual(am.sample(spec, 0)["joints"]["head_yaw"], angle)

    def test_joint_rules_text_lists_joints_tracks_and_bans(self):
        for token in (
            "left_arm_abduct", "left_arm_lift", "right_arm_abduct",
            "right_arm_lift", "head_lift", "linear", "turn", "head_yaw",
        ):
            self.assertIn(token, am.JOINT_RULES_TEXT)


if __name__ == "__main__":
    unittest.main()
