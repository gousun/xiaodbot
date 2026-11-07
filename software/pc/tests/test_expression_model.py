"""Tests for the expression model (validation / builtins / sampling / json).

Mirrors the structure of test_action_model.py: stdlib-only unittest, no IO.
"""

from __future__ import annotations

import copy
import unittest

from expression_model import (
    ANIMATION_TYPES,
    BUILTIN_LIBRARY,
    DEFAULT_COLOR,
    EYE_SHAPES,
    builtin_expressions,
    dump_expression,
    load_expression,
    resolve_expression,
    sample,
    validate_expression,
)

REQUIRED_BUILTINS = {
    "neutral", "happy", "sad", "angry", "surprised", "sleepy", "tired", "love",
    "thinking", "confused", "wink", "laugh", "dizzy", "alert",
}

FULL_SPEC = {
    "name": "happy",
    "label": "开心",
    "eyes": {"openness": 0.72, "width": 1.0, "squint": 0.25, "pupil_x": 0.0,
             "pupil_y": -0.08, "shape": "round"},
    "mouth": {"curve": 0.8, "open": 0.25},
    "color": "#7CE0FF",
    "animation": {"type": "bounce", "period_ms": 900, "amplitude": 0.15, "blink_ms": 3200},
    "ttl_ms": 2500,
}


class TestValidateExpression(unittest.TestCase):
    def test_full_spec_passes(self):
        self.assertEqual(validate_expression(FULL_SPEC), [])

    def test_minimal_spec_passes(self):
        self.assertEqual(validate_expression({"name": "x", "label": "y"}), [])

    def test_non_mapping_rejected(self):
        for junk in ("junk", None, 42, ["a"]):
            errors = validate_expression(junk)
            self.assertEqual(errors, ["spec must be a JSON object (dict)"])

    def test_missing_name_and_label(self):
        errors = validate_expression({})
        self.assertTrue(any("name" in e for e in errors))
        self.assertTrue(any("label" in e for e in errors))

    def test_shape_whitelist(self):
        for shape in EYE_SHAPES:
            spec = {"name": "x", "label": "y", "eyes": {"shape": shape}}
            self.assertEqual(validate_expression(spec), [], shape)
        errors = validate_expression({"name": "x", "label": "y", "eyes": {"shape": "square"}})
        self.assertTrue(any("eyes.shape" in e for e in errors))

    def test_animation_type_whitelist(self):
        for anim_type in ANIMATION_TYPES:
            spec = {"name": "x", "label": "y", "animation": {"type": anim_type}}
            self.assertEqual(validate_expression(spec), [], anim_type)
        errors = validate_expression({"name": "x", "label": "y", "animation": {"type": "wiggle"}})
        self.assertTrue(any("animation.type" in e for e in errors))

    def test_color_format(self):
        self.assertEqual(validate_expression({"name": "x", "label": "y", "color": "#7CE0FF"}), [])
        for bad in ("7CE0FF", "#7CE0", "red", "#GGHHII"):
            errors = validate_expression({"name": "x", "label": "y", "color": bad})
            self.assertTrue(any("color" in e for e in errors), bad)

    def test_numeric_domains(self):
        ok = {"name": "x", "label": "y",
              "eyes": {"openness": 1.0, "squint": -0.5, "pupil_y": -1.0},
              "mouth": {"curve": -0.9, "open": 0.0}}
        self.assertEqual(validate_expression(ok), [])
        for field, bad in (("openness", 1.2), ("openness", -0.1), ("pupil_x", 1.5),
                           ("width", -0.2), ("open", 2.0), ("curve", -1.5)):
            section = "eyes" if field in ("openness", "width", "pupil_x", "pupil_y", "squint") else "mouth"
            spec = {"name": "x", "label": "y", section: {field: bad}}
            self.assertTrue(validate_expression(spec), (field, bad))
        amplitude_spec = {"name": "x", "label": "y", "animation": {"type": "bounce", "amplitude": 1.5}}
        self.assertTrue(validate_expression(amplitude_spec))

    def test_unknown_fields_rejected(self):
        errors = validate_expression({"name": "x", "label": "y", "eyes": {"foo": 1}})
        self.assertTrue(any("eyes.foo" in e for e in errors))
        errors = validate_expression({"name": "x", "label": "y", "animation": {"bar": 1}})
        self.assertTrue(any("animation.bar" in e for e in errors))

    def test_positive_int_fields(self):
        for key in ("period_ms", "blink_ms", "ttl_ms"):
            spec = {"name": "x", "label": "y"}
            if key == "ttl_ms":
                spec[key] = 0
            else:
                spec["animation"] = {"type": "blink", key: 0}
            errors = validate_expression(spec)
            self.assertTrue(any(key in e for e in errors), key)
        self.assertEqual(validate_expression({"name": "x", "label": "y", "ttl_ms": 1}), [])


class TestBuiltinExpressions(unittest.TestCase):
    def test_at_least_fourteen_and_required_names(self):
        library = builtin_expressions()
        self.assertGreaterEqual(len(library), 14)
        self.assertTrue(REQUIRED_BUILTINS.issubset(library.keys()))

    def test_every_builtin_validates(self):
        for name, spec in builtin_expressions().items():
            self.assertEqual(validate_expression(spec), [], name)

    def test_semantic_assertions(self):
        library = builtin_expressions()
        self.assertLess(library["angry"]["eyes"]["squint"], 0)
        self.assertLess(library["angry"]["mouth"]["curve"], 0)
        self.assertGreater(library["surprised"]["eyes"]["openness"], 0.9)
        self.assertLess(library["sleepy"]["eyes"]["openness"], 0.3)
        self.assertEqual(library["sleepy"]["animation"]["type"], "sleepy")
        self.assertEqual(library["love"]["eyes"]["shape"], "heart")
        self.assertGreater(library["laugh"]["mouth"]["open"], 0.5)
        self.assertEqual(library["neutral"]["eyes"]["squint"], 0)

    def test_builtins_are_fresh_copies(self):
        first = builtin_expressions()
        first["happy"]["eyes"]["openness"] = 0.01
        self.assertEqual(builtin_expressions()["happy"]["eyes"]["openness"], 0.65)
        self.assertIsNot(BUILTIN_LIBRARY, builtin_expressions())


class TestSample(unittest.TestCase):
    def test_structure_is_fixed(self):
        result = sample(FULL_SPEC, 123)
        self.assertEqual(set(result.keys()), {"eyes", "mouth", "color"})
        self.assertEqual(set(result["eyes"].keys()),
                         {"openness", "width", "squint", "pupil_x", "pupil_y", "shape"})
        self.assertEqual(set(result["mouth"].keys()), {"curve", "open"})
        self.assertEqual(result["color"], "#7CE0FF")

    def test_deterministic_across_phase_points(self):
        for t in (0, 225, 450, 675, 900):  # 0 / 1/4 / 1/2 / 3/4 / 整周期
            first = sample(FULL_SPEC, t)
            second = sample(FULL_SPEC, t)
            self.assertEqual(first, second, t)

    def test_blink_closes_eyes_near_period_end(self):
        spec = {"name": "x", "label": "y", "eyes": {"openness": 0.8},
                "animation": {"type": "blink", "blink_ms": 1000}}
        self.assertAlmostEqual(sample(spec, 100)["eyes"]["openness"], 0.8)   # 睁眼段
        self.assertLessEqual(sample(spec, 990)["eyes"]["openness"], 0.05)    # 周期末 12%

    def test_bounce_pupil_y_has_both_signs(self):
        spec = {"name": "x", "label": "y", "animation": {"type": "bounce",
                "period_ms": 400, "amplitude": 0.5}}
        values = [sample(spec, t)["eyes"]["pupil_y"] for t in range(0, 400, 40)]
        self.assertTrue(any(v > 0 for v in values))
        self.assertTrue(any(v < 0 for v in values))

    def test_shake_and_look_around_move_pupil_x(self):
        shake = {"name": "x", "label": "y", "animation": {"type": "shake", "period_ms": 400, "amplitude": 0.5}}
        xs = [sample(shake, t)["eyes"]["pupil_x"] for t in range(0, 400, 40)]
        self.assertTrue(any(v > 0 for v in xs) and any(v < 0 for v in xs))
        look = {"name": "x", "label": "y", "animation": {"type": "look_around", "period_ms": 400, "amplitude": 0.5}}
        xs = {round(sample(look, t)["eyes"]["pupil_x"], 4) for t in range(0, 400, 40)}
        self.assertTrue(any(v > 0 for v in xs) and any(v < 0 for v in xs))

    def test_pulse_breathes_within_domain(self):
        spec = {"name": "x", "label": "y", "eyes": {"openness": 0.5},
                "animation": {"type": "pulse", "period_ms": 800, "amplitude": 0.4}}
        for t in range(0, 800, 25):
            openness = sample(spec, t)["eyes"]["openness"]
            self.assertGreaterEqual(openness, 0.0)
            self.assertLessEqual(openness, 1.0)

    def test_spin_varies_curve(self):
        spec = {"name": "x", "label": "y", "mouth": {"curve": 0.0},
                "animation": {"type": "spin", "period_ms": 400, "amplitude": 0.5}}
        curves = [sample(spec, t)["mouth"]["curve"] for t in range(0, 400, 40)]
        self.assertTrue(any(v > 0 for v in curves) and any(v < 0 for v in curves))

    def test_sample_tolerates_garbage(self):
        for junk in (None, {}, {"name": "x"}, {"eyes": {"openness": "high"}, "color": "nope"},
                     {"animation": {"type": "bounce", "period_ms": 0}},  # 除零/负周期兜底
                     {"animation": {"type": "nonsense", "period_ms": -5}}):
            result = sample(junk, 100)
            self.assertEqual(set(result.keys()), {"eyes", "mouth", "color"}, junk)
            self.assertEqual(result["color"], DEFAULT_COLOR)  # 无效颜色回落默认
            self.assertIsInstance(result["eyes"]["openness"], float)

    def test_sample_stays_in_domain(self):
        for name, spec in builtin_expressions().items():
            for t in range(0, 2000, 37):
                result = sample(spec, t)
                self.assertGreaterEqual(result["eyes"]["openness"], 0.0, (name, t))
                self.assertLessEqual(result["eyes"]["openness"], 1.0, (name, t))
                for key in ("pupil_x", "pupil_y"):
                    self.assertGreaterEqual(result["eyes"][key], -1.0, (name, t))
                    self.assertLessEqual(result["eyes"][key], 1.0, (name, t))


class TestResolveAndJson(unittest.TestCase):
    def test_resolve_by_name(self):
        resolved = resolve_expression("happy")
        self.assertEqual(resolved["name"], "happy")
        self.assertEqual(validate_expression(resolved), [])

    def test_resolve_unknown_name_falls_back_to_neutral(self):
        self.assertEqual(resolve_expression("nope")["name"], "neutral")
        self.assertEqual(resolve_expression("")["name"], "neutral")
        self.assertEqual(resolve_expression(None)["name"], "neutral")
        self.assertEqual(resolve_expression(42)["name"], "neutral")

    def test_resolve_by_spec_returns_copy(self):
        resolved = resolve_expression(FULL_SPEC)
        self.assertEqual(resolved, FULL_SPEC)
        self.assertIsNot(resolved, FULL_SPEC)
        self.assertIsNot(resolved["eyes"], FULL_SPEC["eyes"])

    def test_resolve_invalid_spec_falls_back_to_neutral(self):
        resolved = resolve_expression({"name": "broken"})  # 缺 label
        self.assertEqual(resolved["name"], "neutral")
        self.assertEqual(validate_expression(resolved), [])

    def test_json_roundtrip(self):
        spec = copy.deepcopy(FULL_SPEC)
        text = dump_expression(spec)
        loaded = load_expression(text)
        self.assertEqual(loaded, spec)
        self.assertEqual(dump_expression(loaded), text)

    def test_bad_data_raises_value_error(self):
        for bad in ("{not json", '{"name": "x"}', 42, None, b"[1]"):
            with self.assertRaises(ValueError):
                load_expression(bad)
        with self.assertRaises(ValueError) as caught:
            dump_expression({"name": "x"})  # 缺 label
        self.assertIn("label", str(caught.exception))

    def test_load_expression_accepts_bytes(self):
        loaded = load_expression(dump_expression(FULL_SPEC).encode("utf-8"))
        self.assertEqual(loaded, FULL_SPEC)


if __name__ == "__main__":
    unittest.main()
