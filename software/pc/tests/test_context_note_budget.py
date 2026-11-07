from __future__ import annotations

import unittest

from trial_pipeline import TrialPipeline


class ContextNoteBudgetTests(unittest.TestCase):
    def make_pipeline(self, budget=None):
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:1")
        options = {"presence": lambda: "在场：小林", "retrieval": lambda: "偏好：绿茶"}
        if budget is not None:
            options["budget_chars"] = budget
        pipeline.bind_context_hooks(**options)
        return pipeline

    def test_explicit_budget_counts_intro_labels_and_separators(self):
        pipeline = self.make_pipeline(200)
        note = pipeline._context_note()
        self.assertLessEqual(len(note), pipeline._context_budget_chars)
        self.assertIn("[人物在场] 在场：小林", note)
        self.assertIn("[相关记忆] 偏好：绿茶", note)

    def test_default_budget_keeps_mixed_regions_and_does_not_change_history(self):
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:1")
        pipeline.bind_context_hooks(
            presence=lambda: "presence-material-" * 80,
            retrieval=lambda: "retrieval-material-" * 80,
        )
        before = list(pipeline._history)
        note = pipeline._context_note()
        self.assertLessEqual(len(note), pipeline._context_budget_chars)
        self.assertIn("[人物在场]", note)
        self.assertIn("[相关记忆]", note)
        self.assertIn("presence-material-", note)
        self.assertIn("retrieval-material-", note)
        self.assertEqual(list(pipeline._history), before)

    def test_empty_material_produces_no_note_or_truncation(self):
        pipeline = self.make_pipeline(200)
        pipeline.bind_context_hooks(presence=lambda: " \n ", retrieval=lambda: "")
        self.assertEqual(pipeline._context_note(), "")
        self.assertEqual(pipeline.context_stats(), {"truncated": 0, "chars_dropped": 0})

    def test_truncation_metadata_counts_only_omitted_content(self):
        original = "x" * 1000
        pipeline = TrialPipeline({}, action_base_url="http://127.0.0.1:1")
        pipeline.bind_context_hooks(retrieval=lambda: original, budget_chars=200)
        note = pipeline._context_note()
        self.assertLessEqual(len(note), pipeline._context_budget_chars)
        self.assertIn("[相关记忆]", note)
        included = note.split("[相关记忆] ", 1)[1]
        stats = pipeline.context_stats()
        self.assertEqual(stats["truncated"], 1)
        self.assertEqual(stats["chars_dropped"], len(original) - len(included))
        self.assertEqual(list(pipeline._history), [])


if __name__ == "__main__":
    unittest.main()
