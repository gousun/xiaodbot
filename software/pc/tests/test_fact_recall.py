from __future__ import annotations

import os
import tempfile
import unittest

from fact_recall import recall_user_facts
from fact_topics import FACT_TOPICS, statement_topics, topic_for_text
from memory_store import MemoryStore


class FactRecallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "facts.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_diagnostics_report_retraction_without_exposing_value_and_reset_on_reaffirmation(self):
        self.store.append_turn("user", "我的生日是2月19日")
        self.store.append_turn("user", "我的生日不是2月19日")
        diagnostics = {"stale": True}
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store,
                                            diagnostics=diagnostics))
        self.assertEqual(diagnostics, {"evidence_state": "retracted",
                                       "retracted_topics": ["birthday"]})
        self.assertNotIn("2月19日", str(diagnostics))
        self.store.append_turn("user", "更正，我的生日是3月3日")
        result = recall_user_facts("我的生日是哪天？", self.store,
                                   diagnostics=diagnostics)
        self.assertEqual(result["source_turn_ids"], [3])
        self.assertEqual(diagnostics, {"evidence_state": "valid", "retracted_topics": []})

    def test_explicit_same_topic_retraction_without_prior_fact_is_diagnostic(self):
        self.store.append_turn("user", "我的生日不是2月19日")
        diagnostics = {}
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store,
                                            diagnostics=diagnostics))
        self.assertEqual(diagnostics["evidence_state"], "retracted")
        self.assertEqual(diagnostics["retracted_topics"], ["birthday"])

    def test_valid_other_preference_survives_scoped_retraction_diagnostics(self):
        coffee = self.store.append_turn("user", "我喜欢喝咖啡")
        self.store.append_turn("user", "我还喜欢喝绿茶")
        self.store.append_turn("user", "我不喜欢绿茶")
        diagnostics = {}
        result = recall_user_facts("我喜欢喝什么？", self.store,
                                   diagnostics=diagnostics)
        self.assertEqual(result["source_turn_ids"], [coffee])
        self.assertEqual(diagnostics["evidence_state"], "valid")

    def test_targeted_preference_retraction_does_not_mark_unrelated_slot(self):
        self.store.append_turn("user", "我不喜欢绿茶")
        diagnostics = {}
        self.assertIsNone(recall_user_facts("我喜欢什么电影？", self.store,
                                            diagnostics=diagnostics))
        self.assertEqual(diagnostics["evidence_state"], "unknown")
        self.assertEqual(diagnostics["retracted_topics"], [])
        self.assertIsNone(recall_user_facts("我喜欢喝什么？", self.store,
                                            diagnostics=diagnostics))
        self.assertEqual(diagnostics["evidence_state"], "retracted")
        self.assertEqual(diagnostics["retracted_topics"], ["favorite_drink"])

    def test_recent_user_assertion_supersedes_old_and_returns_source(self):
        old = self.store.append_turn("user", "我的生日是合成旧日期")
        self.store.append_turn("assistant", "我记下了旧日期")
        new = self.store.append_turn("user", "我后来更正，生日是合成新日期")
        before = self.store.conversation_count()
        result = recall_user_facts("我生日是哪天？", self.store)
        self.assertEqual(self.store.conversation_count(), before)  # pure read
        self.assertIsNone(result["id"])
        self.assertIsNone(result["action"])
        self.assertIsNone(result["expression"])
        self.assertEqual(result["index_path"], "conversation/facts")
        self.assertIn("合成新日期", result["reply_text"])
        self.assertNotIn("合成旧日期", result["reply_text"])
        self.assertEqual(result["source_turn_ids"], [new])
        self.assertIn(str(new), result["notes"])
        self.assertNotIn(old, result["source_turn_ids"])

    def test_user_only_and_question_quote_requests_are_not_evidence(self):
        self.store.append_turn("user", "我的生日是什么时候？")
        self.store.append_turn("user", "他说‘生日是合成转述日期’")
        self.store.append_turn("assistant", "用户的生日是合成助手日期")
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))

    def test_topic_guard_separates_phone_plate_and_address_scopes(self):
        phone = self.store.append_turn("user", "我的手机尾号是合成号码")
        plate = self.store.append_turn("user", "我的车牌尾号是合成车牌")
        city = self.store.append_turn("user", "我所在城市是合成城市")
        community = self.store.append_turn("user", "我住的小区是合成小区")
        phone_result = recall_user_facts("我的手机尾号是多少？", self.store)
        self.assertEqual(phone_result["source_turn_ids"], [phone])
        plate_result = recall_user_facts("我的车牌尾号是多少？", self.store)
        self.assertEqual(plate_result["source_turn_ids"], [plate])
        community_result = recall_user_facts("我住的小区叫什么？", self.store)
        self.assertEqual(community_result["source_turn_ids"], [community])
        self.assertNotIn(city, community_result["source_turn_ids"])

    def test_specific_name_scopes_do_not_bleed(self):
        cat = self.store.append_turn("user", "我家猫的名字叫合成宠物名")
        chinese = self.store.append_turn("user", "我的中文名是合成中文名")
        english = self.store.append_turn("user", "我的英文名是SyntheticName")
        self.assertEqual(recall_user_facts("我家猫叫什么名字？", self.store)["source_turn_ids"], [cat])
        dog = self.store.append_turn("user", "我的狗叫合成狗名")
        self.assertEqual(recall_user_facts("狗狗叫什么？", self.store)["source_turn_ids"], [dog])
        self.assertEqual(recall_user_facts("我的中文名是什么？", self.store)["source_turn_ids"], [chinese])
        self.assertEqual(recall_user_facts("我的英文名叫什么？", self.store)["source_turn_ids"], [english])
        self.assertIsNone(recall_user_facts("你叫什么名字？", self.store))

    def test_explicit_self_name_is_scoped_and_commands_are_not_names(self):
        cat = self.store.append_turn("user", "我家猫叫陈禾")
        self.assertNotIn("user_name", statement_topics("我叫你前进"))
        for command in ("我叫你前进", "我叫他去拿东西", "我叫大家集合"):
            self.store.append_turn("user", command)
        self.store.append_turn("user", "他说‘我叫合成引用名’")
        self.store.append_turn("user", "如果我叫合成假设名就好了")
        self.assertIsNone(recall_user_facts("我叫什么名字？", self.store))
        own = self.store.append_turn("user", "我叫陈禾")
        result = recall_user_facts("我叫什么名字？", self.store)
        self.assertEqual(result["source_turn_ids"], [own])
        self.assertNotEqual(cat, own)
        self.assertEqual(result["reply_text"], "我叫陈禾")

    def test_third_party_hypothetical_and_negative_statements_do_not_replace_facts(self):
        valid = self.store.append_turn("user", "我的生日是合成有效日期")
        self.store.append_turn("user", "朋友的生日是合成朋友日期")
        self.store.append_turn("user", "如果我的生日是合成假设日期就好了")
        self.store.append_turn("user", "我的生日不是合成有效日期")
        result = recall_user_facts("我的生日是哪天？", self.store)
        self.assertIsNone(result)

    def test_uncertain_evidence_is_not_promoted_and_explicit_correction_is_kept(self):
        for uncertain in ("我的生日可能是合成日期甲", "我大概是合成日期乙出生",
                           "我不确定自己的生日", "我的生日我记不清"):
            self.store.append_turn("user", uncertain)
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))
        corrected = self.store.append_turn(
            "user", "我的生日不是合成旧日期，而是合成确定日期"
        )
        result = recall_user_facts("我的生日是哪天？", self.store)
        self.assertEqual(result["source_turn_ids"], [corrected])
        self.assertIn("合成确定日期", result["reply_text"])

    def test_negative_preference_is_not_returned_as_a_liked_fact(self):
        negative = self.store.append_turn("user", "我不喜欢的颜色是合成颜色甲")
        self.assertIsNone(recall_user_facts("我喜欢什么颜色？", self.store))
        self.store.append_turn("user", "我最喜欢的颜色是合成颜色乙")
        result = recall_user_facts("我最喜欢什么颜色？", self.store)
        self.assertNotIn(negative, result["source_turn_ids"])
        self.assertIn("合成颜色乙", result["reply_text"])

    def test_city_statement_without_city_suffix_can_be_recalled(self):
        turn_id = self.store.append_turn("user", "我住在合成城名")
        result = recall_user_facts("我住在哪个城市？", self.store)
        self.assertEqual(result["source_turn_ids"], [turn_id])

    def test_multiple_preferences_are_limited_and_distinct(self):
        a = self.store.append_turn("user", "我喜欢的食物是合成食物甲")
        b = self.store.append_turn("user", "我还喜欢的食物是合成食物乙")
        repeated = self.store.append_turn("user", "我还喜欢的食物是合成食物乙")  # repeated statement
        c = self.store.append_turn("user", "我也喜欢的食物是合成食物丙")
        result = recall_user_facts("我喜欢吃哪些食物？", self.store)
        self.assertEqual(result["source_turn_ids"], [a, repeated, c])
        self.assertEqual(result["reply_text"].count("合成食物乙"), 1)

    def test_exclude_current_turn_unknown_topics_and_nonpersonal_chat(self):
        saved = self.store.append_turn("user", "我的生日是合成日期")
        current = self.store.append_turn("user", "我的生日是哪天？")
        self.assertEqual(recall_user_facts("我的生日是哪天？", self.store,
                                           exclude_turn_id=current)["source_turn_ids"], [saved])
        for query in ("你好呀", "怎么停止？", "你觉得这个电影怎么样？",
                      "我喜欢什么东西？", "停车场在哪里？"):
            self.assertIsNone(recall_user_facts(query, self.store), query)

    def test_topic_alias_catalog_has_at_least_forty_scoped_topics(self):
        self.assertGreaterEqual(len(FACT_TOPICS), 40)
        self.assertEqual(topic_for_text("我的车牌尾号"), "vehicle_plate")
        self.assertEqual(topic_for_text("我的手机尾号"), "phone_tail")
        self.assertEqual(topic_for_text("我住的小区"), "community")
        self.assertIsNone(topic_for_text("停车场在哪里"))

    def test_reads_at_most_six_hundred_latest_user_turns(self):
        first = self.store.append_turn("user", "我的生日是合成最早日期")
        for i in range(601):
            self.store.append_turn("user", f"普通对话记录{i}")
        # The oldest declaration is outside the 600-user-turn window.
        self.assertIsNone(recall_user_facts("我的生日是哪天？", self.store))


if __name__ == "__main__":
    unittest.main()

class FactRecallVariantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "variants.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_common_query_and_statement_variants(self):
        cases = [
            ("我生日是哪天？", "我的生日是合成日期甲"),
            ("我最爱喝什么？", "我最爱喝合成饮品甲"),
            ("我做什么工作？", "我是合成软件工程师"),
            ("老家在哪？", "我的老家在合成地点甲"),
            ("每天几点起床？", "我每天7点起床"),
            ("我最怕什么？", "我怕合成事物甲"),
            ("喜欢哪个歌手？", "我喜欢歌手合成歌手甲"),
            ("我今年几岁？", "我今年42岁"),
            ("最近在学什么乐器？", "我最近在学合成乐器甲"),
            ("我明年有什么打算？", "我明年打算学习合成技能甲"),
            ("我喜欢看什么电视剧？", "我最近在追剧，喜欢合成剧集甲"),
            ("我的电脑是什么牌子？", "我的笔记本是合成电脑品牌甲"),
            ("我的工位在哪？", "我的工位在合成工位甲"),
            ("我住几楼？", "我住在三楼"),
            ("我的眼镜多少度？", "我的眼镜度数是合成度数甲"),
            ("我妹妹叫什么名字？", "我妹妹的名字叫合成亲属名甲"),
            ("我的快递放在哪里？", "我的快递放在合成位置甲"),
            ("我最近要出差去哪？", "我最近要去合成地点乙出差"),
        ]
        for query, statement in cases:
            with self.subTest(query=query):
                turn_id = self.store.append_turn("user", statement)
                result = recall_user_facts(query, self.store)
                self.assertIsNotNone(result, (query, statement))
                self.assertEqual(result["source_turn_ids"], [turn_id])
                self.store.close()
                self.store = MemoryStore(os.path.join(self.tmp.name, f"{len(query)}-{len(statement)}.sqlite3"))

    def test_fruit_natural_queries_and_explicit_correction_use_current_preference(self):
        from fact_recall import can_recall_user_facts

        blueberry = self.store.append_turn("user", "请记住：我的昵称是阿岚，我喜欢蓝莓。")
        for query in ("我现在喜欢什么水果？", "我喜欢什么水果？", "我喜欢哪种水果？"):
            self.assertTrue(can_recall_user_facts(query), query)
        old_query_result = recall_user_facts("我喜欢什么水果？", self.store)
        self.assertEqual(old_query_result["source_turn_ids"], [blueberry])
        corrected = self.store.append_turn(
            "user", "请记住，我的昵称仍是阿岚，现在改为喜欢草莓，不喜欢蓝莓了。"
        )
        result = recall_user_facts("我喜欢什么水果？", self.store)
        self.assertEqual(result["source_turn_ids"], [corrected])
        self.assertIn("草莓", result["reply_text"])
        self.assertNotIn("喜欢蓝莓。", result["reply_text"])

    def test_negative_berry_is_not_positive_preference_evidence(self):
        from fact_recall import can_recall_user_facts

        self.assertTrue(can_recall_user_facts("我喜欢什么水果？"))
        self.store.append_turn("user", "我不喜欢蓝莓")
        self.assertIsNone(recall_user_facts("我喜欢什么水果？", self.store))

    def test_fruit_correction_requires_asserted_self_fact_and_preserves_source_text(self):
        from fact_recall import can_recall_user_facts, indexable_fact_topics

        old = self.store.append_turn("user", "请记住：我的昵称是阿岚，我喜欢蓝莓。")
        for invalid in (
            "我应该改为喜欢草莓吗？",
            "我朋友改为喜欢草莓",
            "不要改为喜欢草莓",
        ):
            self.store.append_turn("user", invalid)
        result = recall_user_facts("我喜欢什么水果？", self.store)
        self.assertEqual(result["source_turn_ids"], [old])
        self.assertIn("昵称是阿岚", result["reply_text"])
        self.assertIn("我喜欢蓝莓", result["reply_text"])

        correction = "请记住，我的昵称仍是阿岚，现在改为喜欢草莓，不喜欢蓝莓了。"
        self.assertIn("favorite_fruit", indexable_fact_topics(correction))
        corrected = self.store.append_turn("user", correction)
        result = recall_user_facts("我喜欢什么水果？", self.store)
        self.assertEqual(result["source_turn_ids"], [corrected])
        self.assertEqual(result["reply_text"], correction)
        self.assertNotIn("我喜欢的水果是草莓", result["reply_text"])

    def test_pet_name_and_breed_queries_are_subject_scoped(self):
        cat = self.store.append_turn("user", "我家猫的品种是合成猫种甲")
        self.assertEqual(recall_user_facts("猫咪是什么品种？", self.store)["source_turn_ids"], [cat])
        self.store.append_turn("user", "我家狗的名字叫合成狗名甲")
        breed = self.store.append_turn("user", "我家狗的品种是合成犬种甲")
        self.assertEqual(recall_user_facts("狗狗叫什么？", self.store)["source_turn_ids"], [breed - 1])
        self.assertEqual(recall_user_facts("狗是什么品种？", self.store)["source_turn_ids"], [breed])
        self.assertIsNone(recall_user_facts("我叫什么名字？", self.store))

    def test_relative_fictional_and_conditional_facts_cannot_override_user(self):
        user = self.store.append_turn("user", "我的生日是合成日期甲")
        self.store.append_turn("user", "我妹妹的生日是合成日期乙")
        self.store.append_turn("user", "电影里的主角生日是合成日期丙")
        self.store.append_turn("user", "你说如果我的生日是合成日期丁")
        result = recall_user_facts("我生日是哪天？", self.store)
        self.assertEqual(result["source_turn_ids"], [user])
        self.assertIn("合成日期甲", result["reply_text"])
        self.assertNotIn("合成日期乙", result["reply_text"])
        self.assertNotIn("合成日期丙", result["reply_text"])
        self.assertNotIn("合成日期丁", result["reply_text"])

    def test_floor_is_not_city_and_family_name_is_not_user_name(self):
        floor = self.store.append_turn("user", "我住在三楼")
        self.assertEqual(recall_user_facts("我住几楼？", self.store)["source_turn_ids"], [floor])
        self.assertIsNone(recall_user_facts("我住在哪个城市？", self.store))
        self.store.append_turn("user", "我妹妹的名字叫合成亲属名甲")
        self.assertIsNone(recall_user_facts("我叫什么名字？", self.store))

class FactRecallEntityConstraintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "entities.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_family_names_are_scoped_to_the_queried_relative(self):
        sister = self.store.append_turn("user", "我妹妹叫合成人名甲")
        self.store.append_turn("user", "我爸爸叫合成人名乙")
        result = recall_user_facts("我妹妹叫什么？", self.store)
        self.assertEqual(result["source_turn_ids"], [sister])
        self.assertIn("合成人名甲", result["reply_text"])
        self.assertNotIn("合成人名乙", result["reply_text"])
        self.assertIsNone(recall_user_facts("我表哥叫什么？", self.store))

    def test_dog_breed_query_does_not_borrow_another_named_pet(self):
        self.store.append_turn("user", "我家金毛的品种是合成犬种甲")
        generic = self.store.append_turn("user", "我家狗的品种是合成犬种乙")
        result = recall_user_facts("我家金毛是什么品种？", self.store)
        self.assertEqual(result["source_turn_ids"], [1])
        self.assertNotIn("合成犬种乙", result["reply_text"])
        self.assertEqual(recall_user_facts("我家狗是什么品种？", self.store)["source_turn_ids"], [generic])

class FactRecallSlotAndQualifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "slots.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_lucky_number_and_favorite_number_are_distinct_slots(self):
        favorite = self.store.append_turn("user", "我最喜欢的数字是合成数字29")
        lucky = self.store.append_turn("user", "我的幸运数字是合成数字17")
        result = recall_user_facts("我的幸运数字是几？", self.store)
        self.assertEqual(result["source_turn_ids"], [lucky])
        self.assertIn("合成数字17", result["reply_text"])
        self.assertNotIn("合成数字29", result["reply_text"])
        favorite_result = recall_user_facts("我最喜欢数字是多少？", self.store)
        self.assertEqual(favorite_result["source_turn_ids"], [favorite])

    def test_favorite_dish_and_mothers_cooking_are_not_family_name(self):
        self.store.append_turn("user", "我最喜欢吃饺子")
        newer = self.store.append_turn("user", "我最喜欢的菜是妈妈做的合成菜肴乙")
        result = recall_user_facts("我最爱吃什么菜？", self.store)
        self.assertEqual(result["source_turn_ids"], [newer])
        self.assertIn("合成菜肴乙", result["reply_text"])
        self.assertNotIn("饺子", result["reply_text"])

    def test_wake_time_statement_matches_daily_wake_question(self):
        source = self.store.append_turn("user", "我每天7点起床")
        result = recall_user_facts("我每天几点起床？", self.store)
        self.assertEqual(result["source_turn_ids"], [source])
        self.assertIn("7点起床", result["reply_text"])

    def test_unpunctuated_fact_questions_are_not_evidence(self):
        self.store.append_turn("user", "我每天几点起床")
        self.store.append_turn("user", "我每天几点起床")
        true_source = self.store.append_turn("user", "我早上六点起床")
        current = self.store.append_turn("user", "我每天几点起床")
        result = recall_user_facts("我每天几点起床", self.store, exclude_turn_id=current)
        self.assertEqual(result["source_turn_ids"], [true_source])
        self.assertEqual(result["reply_text"], "我早上六点起床")

    def test_floor_and_distance_question_phrases_are_not_assertions(self):
        from fact_recall import _is_user_assertion
        self.assertFalse(_is_user_assertion("我住在几楼"))
        self.assertFalse(_is_user_assertion("我每天跑几公里"))

    def test_concrete_drink_query_requires_matching_evidence(self):
        self.store.append_turn("user", "我爱喝合成咖啡甲")
        self.assertIsNone(recall_user_facts("我喜欢喝什么可乐？", self.store))
        matching = self.store.append_turn("user", "我喜欢喝合成可乐甲")
        result = recall_user_facts("我喜欢喝什么可乐？", self.store)
        self.assertEqual(result["source_turn_ids"], [matching])
        self.assertNotIn("合成咖啡甲", result["reply_text"])

    def test_drink_qualifier_strips_question_particles_and_generic_category(self):
        source = self.store.append_turn("user", "我喜欢喝合成饮品甲")
        broad = recall_user_facts("我喜欢喝什么饮料呀？", self.store)
        self.assertEqual(broad["source_turn_ids"], [source])
        tea = self.store.append_turn("user", "我最爱喝合成茶饮乙")
        specific = recall_user_facts("我喜欢喝什么茶吗？", self.store)
        self.assertIn(tea, specific["source_turn_ids"])
        self.assertIn(source, specific["source_turn_ids"])

    def test_superlative_drink_uses_latest_explicit_superlative(self):
        best = self.store.append_turn("user", "我最爱喝合成饮品甲，记住咯")
        self.store.append_turn("user", "我喜欢喝合成饮料乙")
        result = recall_user_facts("我最喜欢喝什么？", self.store)
        self.assertEqual(result["source_turn_ids"], [best])
        self.assertIn("合成饮品甲", result["reply_text"])
        self.assertNotIn("合成饮料乙", result["reply_text"])

    def test_superlative_drink_query_returns_multiple_unranked_if_no_superlative_saved(self):
        first = self.store.append_turn("user", "我喜欢喝合成饮料丙")
        second = self.store.append_turn("user", "我也爱喝合成饮料丁")
        result = recall_user_facts("我最喜欢喝什么？", self.store)
        self.assertEqual(result["source_turn_ids"], [first, second])
