"""Focused tests for the pure candidate filter/ranker."""
from __future__ import annotations

import unittest

from candidate_ranking import memory_subject_compatible, rank_candidates


def candidate(title, score, **extra):
    return {"memory": {"title": title, **extra}, "score": score}


class CandidateRankingTests(unittest.TestCase):
    def test_activity_question_filters_only_explicit_robot_subject(self):
        query = "你知道我在干什么吗？"
        robot_memory = {
            "title": "你在干什么", "keywords": "我在干什么",
            "reply_text": "我看不到你在干嘛，但我一直抬头盯着你。",
        }
        self.assertFalse(memory_subject_compatible(query, robot_memory))
        self.assertTrue(memory_subject_compatible(query, {
            "title": "我在吃苹果", "keywords": "我在吃苹果",
        }))
        # First-person answer text alone does not identify a stored fact's subject.
        self.assertTrue(memory_subject_compatible(query, {
            "title": "日常问候", "reply_text": "我在吃苹果。",
        }))

    def test_hybrid_order_preserves_raw_semantic_score(self):
        rows = [candidate("闲聊话题", .82), candidate("向前走", .70, keywords="向前走")]
        result = rank_candidates("向前走", rows)
        self.assertEqual(result[0]["memory"]["title"], "向前走")
        self.assertEqual(result[0]["score"], .70)
        self.assertEqual(result[0]["semantic_score"], .70)
        self.assertNotEqual(result[0]["ranking_score"], result[0]["semantic_score"])

    def test_direction_and_body_part_relevance_filters_do_not_authorize(self):
        forward = {"title": "向前", "action": {"keyframes": [{"tracks": {"linear": 1}}]}}
        left = {"title": "左转", "action": {"keyframes": [{"tracks": {"turn": 1}}]}}
        self.assertEqual([x["memory"]["title"] for x in rank_candidates("向前走", [
            {"memory": forward, "score": .4}, {"memory": left, "score": .9}
        ])], ["向前"])

        right_arm = {"title": "抬右手", "action": {"keyframes": [{"joints": {"right_arm_lift": 60}}]}}
        left_arm = {"title": "抬左手", "action": {"keyframes": [{"joints": {"left_arm_lift": 60}}]}}
        arm_rows = [{"memory": right_arm, "score": .9}, {"memory": left_arm, "score": .4}]
        self.assertEqual([x["memory"]["title"] for x in rank_candidates("把左手抬起来", arm_rows)], ["抬左手"])

    def test_head_yaw_direction_and_lift_channel_are_exact(self):
        left_yaw = {"title": "左看", "action": {"keyframes": [{"joints": {"head_yaw": 110}}]}}
        right_yaw = {"title": "右看", "action": {"keyframes": [{"joints": {"head_yaw": 70}}]}}
        down_lift = {"title": "低头", "action": {"keyframes": [{"joints": {"head_lift": 70}}]}}
        up_lift = {"title": "抬头", "action": {"keyframes": [{"joints": {"head_lift": 110}}]}}
        self.assertEqual([x["memory"]["title"] for x in rank_candidates("向左看", [
            {"memory": right_yaw, "score": .9}, {"memory": left_yaw, "score": .3}
        ])], ["左看"])
        self.assertEqual([x["memory"]["title"] for x in rank_candidates("抬头", [
            {"memory": down_lift, "score": .9}, {"memory": up_lift, "score": .3}
        ])], ["抬头"])

    def test_static_neutral_action_is_not_a_known_mismatch(self):
        neutral = {"title": "neutral", "action": {"keyframes": [{"joints": {"head_yaw": 90}}]}}
        self.assertEqual(len(rank_candidates("向左看", [{"memory": neutral, "score": .5}])), 1)

    def test_questions_negations_and_quotes_keep_relevant_actions(self):
        rows = [{"memory": {"title": "向前走", "action": {"keyframes": [{"tracks": {"linear": 1}}]}}, "score": .7}]
        for query in ("能向前走吗？", "不要向前走", "他说‘向前走’"):
            with self.subTest(query=query):
                self.assertEqual(len(rank_candidates(query, rows)), 1)

    def test_non_executable_phrasing_still_filters_opposite_direction(self):
        forward = {"title": "向前走", "action": {"keyframes": [{"tracks": {"linear": 1}}]}}
        left = {"title": "左转", "action": {"keyframes": [{"tracks": {"turn": 1}}]}}
        rows = [{"memory": forward, "score": .9}, {"memory": left, "score": .3}]
        for query in ("不要向前走", "能向前走吗？", "他说‘向前走’"):
            with self.subTest(query=query):
                self.assertEqual([x["memory"]["title"] for x in rank_candidates(query, rows)], ["向前走"])

    def test_ambiguous_bare_head_turn_does_not_hard_filter_track_actions(self):
        rows = [
            {"memory": {"title": "左转", "action": {"keyframes": [{"tracks": {"turn": 1}}]}}, "score": .8},
            {"memory": {"title": "右转", "action": {"keyframes": [{"tracks": {"turn": -1}}]}}, "score": .7},
        ]
        self.assertEqual(len(rank_candidates("左转头", rows)), 2)

    def test_unknown_or_unparsed_candidate_action_is_not_hard_filtered(self):
        rows = [{"memory": {"title": "其他动作", "action": {"label": "opaque"}}, "score": .9}]
        self.assertEqual(len(rank_candidates("向前走", rows)), 1)
        self.assertEqual(len(rank_candidates("跳起来", rows)), 1)

    def test_known_family_subjects_do_not_cross_match(self):
        rows = [
            {"memory": {"title": "我妈妈叫林兰", "keywords": "妈妈名字"}, "score": .9},
            {"memory": {"title": "我爸爸叫林涛", "keywords": "爸爸名字"}, "score": .4},
        ]
        result = rank_candidates("我爸爸叫什么？", rows)
        self.assertEqual([x["memory"]["title"] for x in result], ["我爸爸叫林涛"])

    def test_unknown_family_subject_is_retained_conservatively(self):
        rows = [{"memory": {"title": "家人的姓名记录"}, "score": .5}]
        self.assertEqual(len(rank_candidates("我爸爸叫什么？", rows)), 1)

    def test_family_subject_constraints_apply_to_non_name_facts_too(self):
        rows = [
            {"memory": {"title": "我妈妈生日是3月", "keywords": "生日"}, "score": .9},
            {"memory": {"title": "我爸爸生日是8月", "keywords": "生日"}, "score": .4},
        ]
        result = rank_candidates("我爸爸生日是哪天？", rows)
        self.assertEqual([x["memory"]["title"] for x in result], ["我爸爸生日是8月"])
        self.assertEqual(rank_candidates("我生日是哪天？", rows), [])

        mixed = [
            {"memory": {"title": "我生日是10月", "keywords": "生日"}, "score": .9},
            {"memory": {"title": "我妈妈生日是3月", "keywords": "生日"}, "score": .8},
        ]
        self.assertEqual([x["memory"]["title"] for x in rank_candidates("我妈妈生日是哪天？", mixed)],
                         ["我妈妈生日是3月"])
        self.assertEqual([x["memory"]["title"] for x in rank_candidates("我生日是哪天？", mixed)],
                         ["我生日是10月"])

    def test_named_pet_breed_is_scoped_to_same_subject(self):
        rows = [
            {"memory": {"title": "我家的小白是金毛犬品种", "keywords": "狗狗品种"}, "score": .9},
            {"memory": {"title": "我家的豆豆是柯基犬品种", "keywords": "狗狗品种"}, "score": .4},
        ]
        result = rank_candidates("我家小白是什么品种？", rows)
        # Nonmatching entity records cannot impersonate the requested pet.
        self.assertEqual([x["memory"]["title"] for x in result], ["我家的小白是金毛犬品种"])

    def test_known_pet_name_species_and_identity_do_not_cross(self):
        rows = [
            {"memory": {"title": "我家猫小白叫什么", "keywords": "猫名字"}, "score": .8},
            {"memory": {"title": "我家狗豆豆叫什么", "keywords": "狗名字"}, "score": .9},
        ]
        result = rank_candidates("我家猫小白叫什么？", rows)
        self.assertEqual([x["memory"]["title"] for x in result], ["我家猫小白叫什么"])

    def test_raw_semantic_threshold_is_not_based_on_hybrid_score(self):
        rows = [candidate("向前走", .2)]
        self.assertEqual(rank_candidates("向前走", rows, min_semantic_score=.3), [])
        self.assertEqual(len(rank_candidates("向前走", rows)), 1)

    def test_invalid_raw_scores_are_filtered_and_invalid_threshold_is_rejected(self):
        import math
        rows = [candidate("x", True), candidate("x", math.nan), candidate("x", math.inf), candidate("向前走", .5)]
        result = rank_candidates("向前走", rows)
        self.assertEqual([row["score"] for row in result], [.5])
        for threshold in (True, math.nan, math.inf, -0.1, 1.1, "bad"):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                rank_candidates("向前走", rows, min_semantic_score=threshold)

    def test_no_known_relevant_result_can_be_empty(self):
        rows = [candidate("我喜欢喝咖啡", .9)]
        result = rank_candidates("我爸爸叫什么？", rows)
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
