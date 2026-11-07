import copy
import json
import os
import tempfile
import unittest

from agent_brain import (
    AGENT_SYSTEM_PROMPT, AGENT_TOOLS, KEYWORDS_GUIDE, TRIGGER_INSTRUCTIONS,
    AgentBrain, load_agent_config,
)
import action_model
from memory_store import MemoryStore


def without_schema_descriptions(value):
    if isinstance(value, dict):
        # A string `description` is a schema annotation. A dict-valued
        # `properties.description` is a real user parameter and must survive.
        return {key: without_schema_descriptions(item) for key, item in value.items()
                if not (key == "description" and isinstance(item, str))}
    if isinstance(value, list):
        return [without_schema_descriptions(item) for item in value]
    return value


class AgentPromptProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self.tmp.name, "memory.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_compact_schema_changes_descriptions_only_and_is_isolated(self):
        brain = AgentBrain(self.store, config={})
        before = copy.deepcopy(AGENT_TOOLS)
        for trigger in ("miss", "implicit_scan", "idle", "manual"):
            compact = brain._tools_for_trigger(trigger)
            selected = [tool for tool in before
                        if tool["function"]["name"] in brain._tool_names_for_trigger(trigger)]
            self.assertEqual(without_schema_descriptions(compact),
                             without_schema_descriptions(selected))
            self.assertEqual([x["function"]["name"] for x in compact],
                             [x["function"]["name"] for x in selected])
        compact = brain._tools_for_trigger("miss")
        build_action = next(t["function"] for t in compact if t["function"]["name"] == "build_action")
        self.assertEqual(build_action["parameters"]["properties"]["description"]["type"], "string")
        self.assertEqual(build_action["parameters"]["required"], ["description"])
        legacy_action = next(t["function"] for t in before if t["function"]["name"] == "build_action")
        self.assertEqual(legacy_action["parameters"]["properties"]["description"]["type"], "string")
        self.assertEqual(legacy_action["parameters"]["required"], ["description"])
        compact[0]["function"]["description"] = "corrupted"
        self.assertEqual(AGENT_TOOLS, before)
        self.assertNotEqual(brain._tools_for_trigger("miss")[0]["function"]["description"], "corrupted")

    def test_legacy_optout_and_invalid_flag_are_conservative(self):
        snapshot = copy.deepcopy(AGENT_TOOLS)
        triggers = ("miss", "implicit_scan", "idle", "manual")
        false_config = AgentBrain(self.store, config={"agent": {"compact_prompt_enabled": False}})
        invalid_config = AgentBrain(self.store, config={"agent": {"compact_prompt_enabled": "false"}})
        for instance in (false_config, invalid_config):
            for trigger in triggers:
                self.assertEqual(instance._system_prompt(trigger),
                                 AGENT_SYSTEM_PROMPT + TRIGGER_INSTRUCTIONS.get(trigger, ""))
                expected = [t for t in snapshot
                            if t["function"]["name"] in instance._tool_names_for_trigger(trigger)]
                self.assertEqual(instance._tools_for_trigger(trigger), expected)
        self.assertFalse(load_agent_config({"agent": {"compact_prompt_enabled": False}})["compact_prompt_enabled"])
        for invalid in (None, 0, 1, "false", "true", {}, []):
            self.assertFalse(load_agent_config({"agent": {"compact_prompt_enabled": invalid}})["compact_prompt_enabled"])
        self.assertTrue(load_agent_config({"agent": {}})["compact_prompt_enabled"])
        self.assertTrue(load_agent_config({"agent": {"compact_prompt_enabled": True}})["compact_prompt_enabled"])

    def test_none_config_reads_default_path_and_mapping_is_supported(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as fh:
            path = fh.name
            json.dump({"agent": {"compact_prompt_enabled": False}}, fh)
        try:
            self.assertFalse(load_agent_config(None, path)["compact_prompt_enabled"])
        finally:
            os.unlink(path)
        self.assertTrue(load_agent_config({"agent": {"compact_prompt_enabled": True}})["compact_prompt_enabled"])

    def test_compact_prompts_keep_joint_and_policy_contracts(self):
        brain = AgentBrain(self.store, config={})
        miss_prompt = brain._system_prompt("miss")
        self.assertIn("关节", miss_prompt)
        self.assertNotIn(KEYWORDS_GUIDE, miss_prompt)
        self.assertIn("5~8", miss_prompt)
        self.assertIn("2~4", miss_prompt)
        self.assertIn("英文逗号", miss_prompt)
        self.assertIn("用户原话", miss_prompt)
        self.assertIn("不要写标点", miss_prompt)
        self.assertEqual(brain._system_prompt("implicit_scan"),
                         AGENT_SYSTEM_PROMPT + TRIGGER_INSTRUCTIONS["implicit_scan"])
        self.assertEqual(miss_prompt.count(action_model.JOINT_RULES_TEXT), 1)
        compact_action = next(t["function"] for t in brain._tools_for_trigger("miss")
                              if t["function"]["name"] == "build_action")
        self.assertEqual(compact_action["description"].count(action_model.JOINT_RULES_TEXT), 0)
        legacy_action = next(t["function"] for t in AGENT_TOOLS if t["function"]["name"] == "build_action")
        self.assertEqual(legacy_action["description"].count(action_model.JOINT_RULES_TEXT), 1)
        tools = {t["function"]["name"]: t["function"] for t in brain._tools_for_trigger("miss")}
        remember = tools["remember"]["description"] + json.dumps(tools["remember"], ensure_ascii=False)
        self.assertIn("已有节点", remember)
        self.assertIn("label/description 必填", remember)
        self.assertIn("2~4 个用户说法例子", remember)
        self.assertIn("ActionSpec", remember)
        self.assertIn("frames/time", tools["build_action"]["description"])
        self.assertIn("不被内置帧覆盖", tools["build_action"]["description"])
        self.assertIn("decline_reason", tools["finish"]["description"])
        self.assertIn("不得借此绕过仍可安全执行", tools["finish"]["description"])


if __name__ == "__main__":
    unittest.main()
