"""Tests for agent_brain (tool-calling agent over the memory store).

No network: the LLM is a scripted ``FakeAgentClient`` (or a recording
factory capturing constructor kwargs); the store is a real ``MemoryStore``
inside a TemporaryDirectory so tool calls can be asserted against the DB.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

import expression_model
from action_model import validate_action
from expression_model import validate_expression
from agent_brain import (
    AGENT_TOOLS,
    AgentBrain,
    AgentLLMError,
    DEFAULT_MISS_REPLY,
    load_agent_config,
)
from memory_store import MemoryStore


def tool_call(call_id: str, name: str, **args) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def assistant(content: str | None = None, tool_calls: list | None = None) -> dict:
    return {"role": "assistant", "content": content, "tool_calls": tool_calls or []}


class FakeAgentClient:
    """Scripted stand-in for AgentLLMClient.complete (no network)."""

    def __init__(self, script: list | None = None, error: Exception | None = None) -> None:
        self.script = list(script or [])
        self.error = error
        self.calls: list[list[dict]] = []

    def complete(self, messages: list[dict], tools=None) -> dict:
        self.calls.append([dict(m) for m in messages])
        if self.error is not None:
            raise self.error
        if not self.script:
            return assistant("")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class RecordingFactory:
    """client_factory stand-in recording the AgentLLMClient constructor kwargs."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def complete(self, messages: list[dict], tools=None) -> dict:
        return assistant("ok")


def tool_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m["role"] == "tool"]


class AgentTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryStore(os.path.join(self._tmp.name, "memory.db"))

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def brain(self, script=None, error=None, **kwargs) -> tuple[AgentBrain, FakeAgentClient]:
        fake = FakeAgentClient(script=script, error=error)
        brain = AgentBrain(self.store, client=fake, **kwargs)
        return brain, fake


class TestTools(AgentTestCase):
    def test_unknown_tool_returns_error(self):
        brain, fake = self.brain(
            script=[assistant(None, [tool_call("c1", "nonexistent_tool")]), assistant("抱歉，我不会这个")]
        )
        result = brain.run("你好")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn("unknown tool: nonexistent_tool", content)
        self.assertEqual(result["reply_text"], "抱歉，我不会这个")
        self.assertEqual(result["steps"], 2)

    def test_list_index_tree_tool(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        brain, fake = self.brain(script=[assistant(None, [tool_call("c1", "list_index_tree")]), assistant("看过了")])
        brain.run("看看索引")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"memory_count"', content)
        self.assertIn("greeting", content)

    def test_search_memory_tool(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_memory("greeting", "问好", reply_text="你好呀")
        brain, fake = self.brain(script=[assistant(None, [tool_call("c1", "search_memory", query="问好")]), assistant("找到了")])
        brain.run("搜一下")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"title":"问好"', content)

    def test_create_index_node_creates_ancestors_and_node(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="motion/dance", label="dance", description="跳舞相关")]),
                assistant("好", [tool_call("c2", "finish", summary="建好了")]),
            ]
        )
        result = brain.run("我想跳舞")
        self.assertIsNotNone(self.store.get_index("motion"))  # 父层自动补建
        node = self.store.get_index("motion/dance")
        self.assertEqual(node["label"], "dance")
        self.assertEqual(node["description"], "跳舞相关")
        self.assertEqual(result["index_path"], "motion/dance")
        self.assertIn({"op": "create_index_node", "target": "motion/dance"}, result["changes"])

    def test_create_memory_writes_store(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="greeting/wave", label="wave", description="挥手打招呼")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="greeting/wave", title="挥手问好", reply_text="你好呀，我是小a")]),
                assistant("你好呀！", [tool_call("c3", "finish", summary="新建了挥手记忆")]),
            ]
        )
        result = brain.run("请记住这个问候语")
        memories = self.store.find_memories("greeting/wave")
        self.assertEqual(len(memories), 1)
        self.assertEqual(result["memory_id"], memories[0]["id"])
        self.assertIsNone(result["action"])
        self.assertEqual(result["reply_text"], "你好呀！")

    def test_remember_action_is_returned_and_executed_in_same_two_step_run(self):
        brain, _ = self.brain(script=[
            assistant(None, [tool_call(
                "c1", "remember", index_path="motion/forward", label="前进",
                description="机器人履带向前移动的动作记忆。", title="前进",
                keywords="前进,往前走", reply_text="好的，我会向前。", action="forward",
            )]),
            assistant("好", [tool_call("c2", "finish", summary="记住前进动作")]),
        ])
        result = brain.run("往前走")
        self.assertEqual(result["steps"], 2)
        self.assertTrue(result["memory_created"])
        self.assertEqual(result["action"]["name"], "forward")
        memory = self.store.get_memory(result["memory_id"])
        self.assertEqual(memory["action"]["name"], "forward")

    def test_remember_rejected_action_is_not_returned_for_execution(self):
        brain, _ = self.brain(script=[
            assistant(None, [tool_call(
                "c1", "remember", index_path="motion/forward", label="前进",
                description="机器人履带向前移动的动作记忆。", title="前进",
                keywords="前进,往前走", reply_text="记住了。", action="forward",
            )]),
            assistant("好", [tool_call("c2", "finish", summary="已记录文字")]),
        ])
        result = brain.run("不要往前走")
        self.assertEqual(result["steps"], 2)
        self.assertIsNone(result["action"])
        memory = self.store.get_memory(result["memory_id"])
        self.assertIsNone(memory["action"])
        self.assertIn("动作未保存", memory["notes"])

    def test_update_memory_applies(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        mid = self.store.create_memory("greeting", "问好", reply_text="你好呀")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_memory", memory_id=mid, notes="喜欢被叫小a")]),
                assistant("好", [tool_call("c2", "finish", summary="补了备注")]),
            ]
        )
        brain.run("记一下", trigger="manual")
        self.assertEqual(self.store.get_memory(mid)["notes"], "喜欢被叫小a")

    def test_delete_memory_applies(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        mid = self.store.create_memory("greeting", "问好", reply_text="你好呀")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "delete_memory", memory_id=mid)]),
                assistant("删了", [tool_call("c2", "finish", summary="删除一条")]),
            ]
        )
        result = brain.run("删掉", trigger="manual")
        self.assertEqual(len(self.store.find_memories("greeting")), 1)
        self.assertNotIn("delete_memory", {change["op"] for change in result["changes"]})

    def test_update_index_node_applies(self):
        self.store.create_index("greeting", "greeting", "旧描述")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_index_node", path="greeting", description="打招呼类的描述")]),
                assistant("好", [tool_call("c2", "finish", summary="补了描述")]),
            ]
        )
        brain.run("补描述", trigger="manual")
        self.assertEqual(self.store.get_index("greeting")["description"], "打招呼类的描述")

    def test_tool_exception_becomes_error_string(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_memory", index_path="nope/none", title="x")]),
                assistant("索引不存在，我先不建了"),
            ]
        )
        result = brain.run("记一下")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("ValueError", content)
        self.assertEqual(result["reply_text"], "索引不存在，我先不建了")


class TestBuildAction(AgentTestCase):
    def test_build_action_with_builtin(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "build_action", description="挥手打招呼", name_hint="wave")]),
                assistant("好", [tool_call("c2", "finish", summary="动作生成")]),
            ]
        )
        result = brain.run("挥手")
        self.assertIsNotNone(result["action"])
        self.assertEqual(result["action"]["name"], "wave")
        self.assertEqual(result["action"]["label"], "挥手打招呼")
        self.assertEqual(validate_action(result["action"]), [])

    def test_build_action_picks_builtin_by_description(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "build_action", description="前进")]),
                assistant("好", [tool_call("c2", "finish", summary="ok")]),
            ]
        )
        result = brain.run("往前开")
        self.assertEqual(result["action"]["name"], "forward")
        content = tool_messages(fake.calls[1])[0]["content"]  # round 2 sees round 1's tool result
        self.assertIn('"ok":true', content)

    def test_build_action_invalid_spec_returns_errors_then_retry_succeeds(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "build_action", description="跳舞", spec={"name": "dance", "duration_ms": 0, "keyframes": []})]),
                assistant(None, [tool_call("c2", "build_action", description="跳舞", name_hint="nod")]),
                assistant("好", [tool_call("c3", "finish", summary="重试成功")]),
            ]
        )
        result = brain.run("点头")
        first_error = tool_messages(fake.calls[1])[0]["content"]
        self.assertIn('"validation_errors"', first_error)
        self.assertIn("duration_ms", first_error)
        self.assertEqual(result["action"]["name"], "nod")
        self.assertEqual(validate_action(result["action"]), [])


class TestRunLoop(AgentTestCase):
    def test_finish_ends_loop(self):
        brain, fake = self.brain(
            script=[assistant("你好呀，我记住啦", [tool_call("c1", "finish", summary="已记住挥手")])]
        )
        result = brain.run("你好")
        self.assertEqual(result["steps"], 1)
        self.assertFalse(result["steps_exhausted"])
        self.assertEqual(result["reply_text"], "你好呀，我记住啦")
        self.assertEqual(result["summary"], "已记住挥手")
        self.assertEqual(len(fake.calls), 1)  # finish 后不再调用模型

    def test_content_only_ending(self):
        brain, _ = self.brain(script=[assistant("这个我还不会")])
        result = brain.run("讲个笑话")
        self.assertEqual(result["reply_text"], "这个我还不会")
        self.assertEqual(result["summary"], "这个我还不会")
        self.assertIsNone(result["action"])
        self.assertFalse(result["steps_exhausted"])

    def test_max_steps_exhausted(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="a", label="a", description="A")]),
                assistant(None, [tool_call("c2", "update_index_node", path="a", description="A2")]),
            ],
            max_steps=2,
        )
        result = brain.run("折腾")
        self.assertTrue(result["steps_exhausted"])
        self.assertEqual(result["steps"], 2)
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("最大步数", result["summary"])

    def test_message_protocol_order(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="a", label="a", description="A")]),
                assistant("done", [tool_call("c2", "finish", summary="ok")]),
            ]
        )
        brain.run("你好")
        self.assertEqual(len(fake.calls), 2)
        for call_messages in fake.calls:
            self.assertEqual(call_messages[0]["role"], "system")
            self.assertEqual(call_messages[1]["role"], "user")
        final = fake.calls[-1]
        for i, message in enumerate(final):
            if message["role"] == "assistant" and message.get("tool_calls"):
                following = final[i + 1 : i + 1 + len(message["tool_calls"])]
                self.assertEqual(len(following), len(message["tool_calls"]))
                for call, tool_msg in zip(message["tool_calls"], following):
                    self.assertEqual(tool_msg["role"], "tool")
                    self.assertEqual(tool_msg["tool_call_id"], call["id"])
        self.assertIn("工具返回", final[0]["content"])


class TestEntryPoints(AgentTestCase):
    def test_handle_miss_creates_memory_end_to_end(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="greeting/wave", label="wave", description="挥手打招呼")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="greeting/wave", title="挥手问好", reply_text="你好呀")]),
                assistant("你好呀，很高兴见到你", [tool_call("c3", "finish", summary="新建挥手记忆")]),
            ]
        )
        result = brain.handle_miss("请记住这个问候语")
        self.assertEqual(result["index_path"], "greeting/wave")
        self.assertIsNotNone(result["memory_id"])
        self.assertEqual(self.store.find_memories("greeting/wave")[0]["title"], "挥手问好")
        self.assertEqual(result["reply_text"], "你好呀，很高兴见到你")
        self.assertEqual(self.store.recent_agent_jobs()[0]["trigger"], "miss")

    def test_organize_changes_and_store_mutations(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_index("greeting/hello", "hello", "")  # 空 description
        kept = self.store.create_memory("greeting/hello", "问好", reply_text="你好呀")
        duplicate = self.store.create_memory("greeting/hello", "问好", reply_text="你好呀")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "search_memory", query="问好")]),
                assistant(None, [tool_call("c2", "update_memory", memory_id=duplicate, title="问好（重复待合并）")]),
                assistant(None, [tool_call("c3", "update_index_node", path="greeting/hello", description="说你好")]),
                assistant("整理好了", [tool_call("c4", "finish", summary="改名 1 条、补 1 条描述")]),
            ]
        )
        result = brain.organize(trigger="manual")
        ops = {change["op"] for change in result["changes"]}
        self.assertIn("update_memory", ops)
        self.assertIn("update_index_node", ops)
        self.assertEqual(self.store.get_memory(duplicate)["title"], "问好（重复待合并）")
        self.assertEqual(self.store.get_memory(kept)["title"], "问好")
        self.assertEqual(self.store.get_index("greeting/hello")["description"], "说你好")
        self.assertEqual(result["summary"], "改名 1 条、补 1 条描述")
        self.assertEqual(self.store.recent_agent_jobs()[0]["trigger"], "manual")


class TestJobs(AgentTestCase):
    def test_agent_job_written_on_success(self):
        brain, _ = self.brain(script=[assistant("完成", [tool_call("c1", "finish", summary="一切顺利")])])
        result = brain.run("你好", trigger="manual")
        jobs = self.store.recent_agent_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], result["job_id"])
        self.assertEqual(jobs[0]["status"], "done")
        self.assertEqual(jobs[0]["summary"], "一切顺利")
        self.assertIn("finish", jobs[0]["transcript"])

    def test_agent_job_failed_on_llm_error(self):
        brain, _ = self.brain(error=AgentLLMError("api down"))
        with self.assertRaises(AgentLLMError):
            brain.handle_miss("你好")
        jobs = self.store.recent_agent_jobs()
        self.assertEqual(jobs[0]["status"], "failed")
        self.assertIn("AgentLLMError: api down", jobs[0]["summary"])


class TestClientConstruction(AgentTestCase):
    def test_client_factory_receives_thinking_enabled(self):
        factory = RecordingFactory
        brain = AgentBrain(self.store, client_factory=factory, config={"agent": {"model": "test-model"}})
        result = brain.handle_miss("你好")
        self.assertEqual(result["reply_text"], "ok")
        kwargs = brain._client.kwargs
        self.assertEqual(kwargs["thinking"], "enabled")
        self.assertEqual(kwargs["model"], "test-model")

    def test_tool_schema_names(self):
        self.assertEqual(
            {tool["function"]["name"] for tool in AGENT_TOOLS},
            {
                "list_index_tree", "remember", "search_memory", "find_similar_memories",
                "get_index_node", "create_index_node", "update_index_node", "create_memory",
                "update_memory", "delete_memory", "merge_memories", "build_action",
                "build_expression", "finish",
                # 0012b build_expression；0024 find_similar_memories/merge_memories；
                # 0031 remember（复合工具）
            },
        )


# ---- 0012b：表情接进 agent（create/update_memory expression + build_expression） ----

class TestExpressionTools(AgentTestCase):
    def test_create_memory_with_expression_name(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="g", label="g", description="G")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="g", title="t", expression="happy")]),
                assistant("好", [tool_call("c3", "finish", summary="ok")]),
            ]
        )
        result = brain.run("记一下")
        memory = self.store.find_memories("g")[0]
        self.assertEqual(memory["expression"]["name"], "happy")
        self.assertEqual(result["expression"]["name"], "happy")  # 回声进 run 结果

    def test_create_memory_invalid_expression_errors_not_raises(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="g", label="g", description="G")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="g", title="t", expression={"name": "x"})]),
                assistant("我重试一下"),
            ]
        )
        result = brain.run("记一下")
        # 取**最后一条** tool 消息：脚本里第一个工具调用是 create_index_node，
        # 它的结果排在第 0 位（原测试取 [0] 拿到的正是它，才误判成没报错）。
        content = tool_messages(fake.calls[-1])[-1]["content"]
        self.assertIn('"validation_errors"', content)
        self.assertIn("label", content)
        self.assertEqual(self.store.find_memories("g"), [])  # 没写入
        self.assertEqual(result["reply_text"], "我重试一下")

    def test_create_memory_unknown_name_error(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="g", label="g", description="G")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="g", title="t", expression="nope")]),
                assistant("知道了"),
            ]
        )
        brain.run("记一下")
        content = tool_messages(fake.calls[-1])[-1]["content"]  # 同上：要看最后一条 tool 消息
        self.assertIn("unknown expression name", content)
        self.assertIn("happy", content)  # known 列表提示

    def test_build_expression_returns_valid(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "build_expression", description="被夸了很开心", name_hint="happy")]),
                assistant("好", [tool_call("c2", "finish", summary="ok")]),
            ]
        )
        result = brain.run("开心一下")
        self.assertEqual(result["expression"]["name"], "happy")
        self.assertEqual(validate_expression(result["expression"]), [])

    def test_build_expression_overrides_applied(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "build_expression", description="垂头丧气",
                                           name_hint="sad", overrides={"eyes": {"openness": 0.2}})]),
                assistant("好", [tool_call("c2", "finish", summary="ok")]),
            ]
        )
        result = brain.run("丧")
        self.assertEqual(result["expression"]["eyes"]["openness"], 0.2)
        self.assertEqual(validate_expression(result["expression"]), [])

    def test_run_expression_none_by_default(self):
        brain, _ = self.brain(script=[assistant("好", [tool_call("c1", "finish", summary="ok")])])
        result = brain.run("你好")
        self.assertIsNone(result["expression"])


# ---- 0018：空闲整理索引路径 bug + finish reply_text/summary 回归 ----

def collect_tree_paths(nodes: list) -> list:
    """递归收集一棵 roots 树里出现过的全部 path。"""
    paths = []
    for node in nodes:
        paths.append(node.get("path"))
        paths.extend(collect_tree_paths(node.get("children") or []))
    return paths


class TestIndexPathHygiene(AgentTestCase):
    """0018 A：模型拿到的每个 path 都必须真实可用；坏路径回错误字符串且不抛。"""

    def test_list_index_tree_has_no_virtual_root(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_index("greeting/hello", "hello", "说你好")
        brain, fake = self.brain(
            script=[assistant(None, [tool_call("c1", "list_index_tree")]), assistant("看过了")]
        )
        brain.run("看看索引")
        payload = json.loads(tool_messages(fake.calls[-1])[0]["content"])
        self.assertTrue(payload["ok"])
        self.assertIn("memory_count", payload)
        all_paths = collect_tree_paths(payload["roots"])
        self.assertNotIn("", all_paths)  # 合成根（path=""）不得再出现
        self.assertIn("greeting", all_paths)
        self.assertIn("greeting/hello", all_paths)

    def test_update_index_node_empty_path_errors_without_raising(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_index_node", path="", label="x")]),
                assistant("好的，我换个真实路径"),
            ]
        )
        result = brain.run("整理", trigger="manual")  # 不抛、循环继续
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("path is required", content)
        self.assertEqual(result["reply_text"], "好的，我换个真实路径")

    def test_update_index_node_root_path_errors_without_raising(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_index_node", path="root", label="x")]),
                assistant("root 不存在，我先列一下索引"),
            ]
        )
        result = brain.run("整理", trigger="manual")  # 循环继续，不抛
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("index node does not exist", content)
        self.assertEqual(result["reply_text"], "root 不存在，我先列一下索引")

    def test_organize_summary_reports_tool_failures(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_index("greeting/hello", "hello", "")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_index_node", path="root", label="x")]),
                assistant(None, [tool_call("c2", "update_index_node", path="greeting/hello", description="说你好")]),
                assistant("整理好了", [tool_call("c3", "finish", summary="补了 1 条描述")]),
            ]
        )
        result = brain.organize(trigger="idle")
        self.assertEqual(result["tool_failures"], 1)
        self.assertEqual(result["summary"], "补了 1 条描述（本次 1 次工具调用失败）")
        self.assertEqual(self.store.get_index("greeting/hello")["description"], "说你好")
        self.assertIn("本次 1 次工具调用失败", self.store.recent_agent_jobs()[0]["summary"])


class TestFinishReplyContract(AgentTestCase):
    """0018 B：reply_text 只能来自 finish.reply_text 或收尾 content，绝不拿 summary。"""

    def test_finish_reply_and_summary_kept_separate(self):
        brain, _ = self.brain(
            script=[assistant(None, [tool_call("c1", "finish", reply_text="你好呀，我是小a",
                                               summary="新建了 greeting/hello 记忆")])]
        )
        result = brain.run("你好")
        self.assertEqual(result["reply_text"], "你好呀，我是小a")
        self.assertEqual(result["summary"], "新建了 greeting/hello 记忆")
        self.assertNotEqual(result["reply_text"], result["summary"])

    def test_summary_never_becomes_reply_text(self):
        meta = "用户只是打招呼，判定不值得建新记忆，直接简短回复"
        brain, _ = self.brain(script=[assistant(None, [tool_call("c1", "finish", summary=meta)])])
        result = brain.run("你好")
        self.assertNotEqual(result["reply_text"], meta)
        self.assertEqual(result["reply_text"], DEFAULT_MISS_REPLY)
        self.assertEqual(result["summary"], meta)

    def test_finish_without_reply_uses_last_content(self):
        brain, _ = self.brain(
            script=[assistant("你好呀，见到你真开心", [tool_call("c1", "finish", summary="没建记忆")])]
        )
        result = brain.run("你好")
        self.assertEqual(result["reply_text"], "你好呀，见到你真开心")
        self.assertEqual(result["summary"], "没建记忆")
        self.assertNotEqual(result["reply_text"], result["summary"])

    def test_no_reply_no_content_falls_back_to_default(self):
        brain, _ = self.brain(script=[assistant(None, [tool_call("c1", "finish", summary="ok")])])
        result = brain.handle_miss("在吗")  # content=None → last_content 为空
        self.assertEqual(result["reply_text"], DEFAULT_MISS_REPLY)

    def test_finish_schema_requires_reply_text(self):
        finish = next(t for t in AGENT_TOOLS if t["function"]["name"] == "finish")
        self.assertIn("reply_text", finish["function"]["parameters"]["required"])
        self.assertNotIn("summary", finish["function"]["parameters"]["required"])


# ---- 0020：动作规则写死（R2）+ memory_created 显式回传（R1） ----

class TestActionRules(AgentTestCase):
    def test_system_prompt_contains_joint_rules(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.run("你好")
        system_content = fake.calls[0][0]["content"]
        self.assertIn("left_arm_abduct", system_content)
        self.assertIn("head_lift", system_content)
        self.assertIn("head_yaw", system_content)  # 左右转头是独立的第六关节
        self.assertIn("linear", system_content)

    def test_build_action_tool_description_contains_joint_rules(self):
        build_action = next(t for t in AGENT_TOOLS if t["function"]["name"] == "build_action")
        description = build_action["function"]["description"]
        self.assertIn("head_yaw", description)
        self.assertIn("head_lift", description)

    def test_build_action_unknown_joint_returns_error_not_raise(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "build_action", description="使用不存在的腰部转轴",
                                           spec={"name": "unknown_axis", "duration_ms": 500,
                                                 "keyframes": [{"t": 0, "joints": {"waist_yaw": 90}}]})]),
                assistant(None, [tool_call("c2", "finish", reply_text="已摇头",
                                           summary="硬件不支持左右转头",
                                           decline_action=True,
                                           decline_reason="硬件没有 waist_yaw，未执行腰部转动")]),
            ]
        )
        result = brain.run("把头转向左边")  # 不抛、循环继续
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"validation_errors"', content)
        self.assertIn("waist_yaw", content)
        self.assertIsNone(result["action"])
        self.assertEqual(result["action_status"], "not_executed")
        self.assertTrue(result["required_action_missing"])
        self.assertTrue(result["explicit_action_decline"])
        self.assertEqual(result["reply_text"], "未执行：硬件没有 waist_yaw，未执行腰部转动")


class TestMemoryCreatedFlag(AgentTestCase):
    def test_reply_only_run_reports_memory_created_false(self):
        before = self.store.stats()["memories"]
        brain, _ = self.brain(
            script=[assistant(None, [tool_call("c1", "finish", reply_text="你好呀，我在呢",
                                               summary="寒暄，不值得建记忆")])]
        )
        result = brain.handle_miss("你好呀")
        self.assertIs(result["memory_created"], False)
        self.assertIsNone(result["memory_id"])
        self.assertEqual(self.store.stats()["memories"], before)  # store 没新增

    def test_create_memory_run_reports_memory_created_true(self):
        before = self.store.stats()["memories"]
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="greeting/wave", label="wave", description="挥手打招呼")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="greeting/wave", title="挥手问好", reply_text="你好呀")]),
                assistant(None, [tool_call("c3", "finish", reply_text="你好呀，很高兴见到你", summary="新建挥手记忆")]),
            ]
        )
        result = brain.handle_miss("请记住这个问候语")
        self.assertIs(result["memory_created"], True)
        self.assertIsNotNone(result["memory_id"])
        self.assertEqual(self.store.stats()["memories"], before + 1)
        self.assertEqual(self.store.find_memories("greeting/wave")[0]["title"], "挥手问好")

    def test_memory_creation_visible_in_job_transcript(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="g", label="g", description="G")]),
                assistant(None, [tool_call("c2", "create_memory", index_path="g", title="t")]),
                assistant("好", [tool_call("c3", "finish", reply_text="好", summary="建了记忆")]),
            ]
        )
        result = brain.run("记一下")
        job = self.store.recent_agent_jobs()[0]
        self.assertEqual(job["id"], result["job_id"])
        self.assertIn("create_memory", job["transcript"])
        self.assertIn(str(result["memory_id"]), job["transcript"])  # transcript 可复盘


# ---- 0024：记忆查重/合并工具 ----

class TestMemoryDedupeTools(AgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.create_index("greeting", "greeting", "打招呼类")
        self.store.create_index("greeting/hello", "hello", "说你好")
        self.keep_id = self.store.create_memory("greeting/hello", "打个招呼", reply_text="好呀", keywords="打招呼")
        self.dup_id = self.store.create_memory("greeting/hello", "打个招呼呀", reply_text="好呀好呀")

    def test_maintenance_profiles_allow_read_but_block_merge(self):
        probe = AgentBrain(self.store)
        names = {t["function"]["name"] for t in probe._tools_for_trigger("manual")}
        self.assertIn("find_similar_memories", names)
        self.assertNotIn("merge_memories", names)
        self.assertNotIn("delete_memory", names)
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "find_similar_memories", text="打个招呼呀")]),
                assistant(None, [tool_call("c2", "merge_memories", keep_id=self.keep_id, merge_ids=[self.dup_id])]),
                assistant("整理完了", [tool_call("c3", "finish", reply_text="整理完了", summary="合并 1 条")]),
            ]
        )
        result = brain.organize(trigger="manual")
        content = tool_messages(fake.calls[1])[0]["content"]  # 第二轮看到 find 的返回
        self.assertIn('"candidates"', content)
        self.assertIn("打个招呼", content)
        self.assertEqual(result["changes"], [])
        self.assertIsNotNone(self.store.get_memory(self.dup_id))
        self.assertIsNotNone(self.store.get_memory(self.keep_id))

    def test_find_similar_returns_candidates_structure(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "find_similar_memories", text="打个招呼呀")]),
                assistant("有相似的", [tool_call("c2", "finish", reply_text="有相似的", summary="ok")]),
            ]
        )
        brain.run("查一下", trigger="manual")
        payload = json.loads(tool_messages(fake.calls[-1])[0]["content"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["threshold"], 0.75)
        self.assertTrue(payload["candidates"])
        # 候选顺序取决于相似度得分，不锁定第 0 位，只断言包含关系
        titles = [c["memory"]["title"] for c in payload["candidates"]]
        self.assertIn("打个招呼", titles)
        self.assertGreaterEqual(payload["candidates"][0]["score"], 0.75)

    def test_merge_invalid_id_errors_without_raising(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "merge_memories", keep_id=999, merge_ids=[self.dup_id])]),
                assistant("id 不存在，我先查一下索引"),
            ]
        )
        result = brain.run("合并", trigger="manual")  # 手动维护不提供自动合并工具
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("tool unavailable for manual: merge_memories", content)
        self.assertEqual(result["reply_text"], "id 不存在，我先查一下索引")
        self.assertIsNotNone(self.store.get_memory(self.dup_id))  # 没被误删

    def test_find_similar_empty_text_errors(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "find_similar_memories", text="   ")]),
                assistant("我需要一段文本"),
            ]
        )
        brain.run("查", trigger="manual")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn("text is required", content)

    def test_organize_prompt_mentions_merge_and_tools(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.organize(trigger="idle")
        system_content = fake.calls[0][0]["content"]
        self.assertIn("description", system_content)
        self.assertIn("不要自动合并", system_content)
        self.assertNotIn("merge_memories", system_content)

    def test_miss_prompt_mentions_dedupe_and_tool(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        system_content = fake.calls[0][0]["content"]
        self.assertNotIn("find_similar_memories", system_content)

    def test_find_similar_scopes_by_index_path_and_threshold(self):
        self.store.create_index("motion", "motion", "运动类")
        spin_id = self.store.create_memory("motion", "转个圈", reply_text="好，转一圈")
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "find_similar_memories", text="转个圈圈",
                                           index_path="motion", threshold=0.5)]),
                assistant("找到了", [tool_call("c2", "finish", reply_text="找到了", summary="ok")]),
            ]
        )
        brain.run("查", trigger="manual")
        payload = json.loads(tool_messages(fake.calls[-1])[0]["content"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["threshold"], 0.5)  # 参数传到 store
        self.assertEqual([c["memory"]["id"] for c in payload["candidates"]], [spin_id])

    def test_dedupe_flow_updates_instead_of_creates(self):
        # 模型按新流程：先查重 → update_memory 补 keywords，不新建 → memories 数量不变
        before = self.store.stats()["memories"]
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "find_similar_memories", text="打个招呼哈")]),
                assistant(None, [tool_call("c2", "update_memory", memory_id=self.keep_id, keywords="打招呼,问好")]),
                assistant("你好呀", [tool_call("c3", "finish", reply_text="你好呀", summary="更新了已有记忆")]),
            ]
        )
        result = brain.handle_miss("打个招呼哈")
        self.assertEqual(self.store.stats()["memories"], before)  # 没新建
        self.assertIsNone(result["memory_id"])
        self.assertEqual(self.store.get_memory(self.keep_id)["keywords"], "打招呼,问好")


# ---- 0028：索引节点 description 写入约束 ----

class TestIndexDescriptionRequired(AgentTestCase):
    def test_create_index_node_empty_description_errors_not_raises(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="motion", label="motion")]),
                assistant("我补一句描述再建"),
            ]
        )
        result = brain.run("建个分类")  # 不抛、循环继续
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("description is required", content)
        self.assertIsNone(self.store.get_index("motion"))  # 没有创建
        self.assertEqual(result["reply_text"], "我补一句描述再建")

    def test_create_index_node_with_description_succeeds(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_index_node", path="motion", label="motion",
                                           description="移动指令")]),
                assistant("建好了", [tool_call("c2", "finish", reply_text="建好了", summary="建了索引")]),
            ]
        )
        brain.run("建个分类")
        self.assertEqual(self.store.get_index("motion")["description"], "移动指令")

    def test_update_index_node_cannot_blank_description(self):
        self.store.create_index("greeting", "greeting", "打招呼类")
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_index_node", path="greeting", description="   ")]),
                assistant("描述不能清空，我换个值"),
            ]
        )
        result = brain.run("清空描述", trigger="manual")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("description cannot be empty", content)
        self.assertEqual(self.store.get_index("greeting")["description"], "打招呼类")  # 未被清空
        self.assertEqual(result["reply_text"], "描述不能清空，我换个值")


# ---- 0029：索引描述要能区分兄弟节点 ----

class TestDescriptionDistinctiveness(AgentTestCase):
    def test_create_index_node_tool_description_mentions_distinction(self):
        create_index = next(t for t in AGENT_TOOLS if t["function"]["name"] == "create_index_node")
        description = create_index["function"]["description"]
        self.assertIn("兄弟节点", description)
        self.assertIn("区分", description)

    def test_miss_prompt_requires_distinction_note(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        system_content = fake.calls[0][0]["content"]
        self.assertIn("区别", system_content)


# ---- 0031：remember 复合工具 + 步数收紧 ----

class TestRememberTool(AgentTestCase):
    def test_remember_creates_index_and_memory_in_one_call(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="motion/spin", label="spin",
                                           description="转圈动作", title="转个圈", reply_text="好，转一圈",
                                           keywords="转圈")]),
                assistant("好，记住啦", [tool_call("c2", "finish", reply_text="好，记住啦", summary="建了记忆")]),
            ]
        )
        result = brain.handle_miss("转个圈")
        node = self.store.get_index("motion/spin")
        self.assertIsNotNone(node)                              # 索引一次建出
        self.assertEqual(node["description"], "转圈动作")
        memories = self.store.find_memories("motion/spin")
        self.assertEqual(len(memories), 1)                      # 记忆同轮写入
        self.assertEqual(memories[0]["reply_text"], "好，转一圈")
        self.assertTrue(result["memory_created"])
        self.assertEqual(result["memory_id"], memories[0]["id"])
        self.assertIn({"op": "remember", "target": f"memory:{memories[0]['id']}"}, result["changes"])

    def test_remember_existing_node_keeps_description(self):
        self.store.ensure_path("greeting", description="打招呼类")
        self.store.create_index("greeting/hello", "hello", "说你好")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="greeting/hello",
                                           title="再问好", reply_text="嗨呀")]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        brain.run("记一下")
        self.assertEqual(self.store.get_index("greeting/hello")["description"], "说你好")  # 不覆盖
        self.assertEqual(len(self.store.find_memories("greeting/hello")), 1)

    def test_remember_backfills_empty_description_only(self):
        self.store.ensure_path("greeting/empty")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="greeting/empty",
                                           description="补上的描述", title="x")]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        brain.run("记一下")
        self.assertEqual(self.store.get_index("greeting/empty")["description"], "补上的描述")

    def test_remember_missing_params_error_not_raise(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", title="只有标题")]),
                assistant("index_path 不能少"),
            ]
        )
        result = brain.run("记一下")  # 不抛、循环继续
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("index_path and title are required", content)
        self.assertEqual(result["reply_text"], "index_path 不能少")

    def test_remember_new_node_requires_label_and_description(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="brand/new", title="x")]),
                assistant("我补上 label 和 description"),
            ]
        )
        brain.run("记一下")
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn("label and description are required", content)
        self.assertIsNone(self.store.get_index("brand/new"))  # 没建出空描述节点

    def test_remember_memory_findable(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="苹果偏好",
                                           reply_text="你喜欢苹果", keywords="苹果")]),
                assistant("记住了", [tool_call("c2", "finish", reply_text="记住了", summary="ok")]),
            ]
        )
        brain.handle_miss("记住我喜欢吃苹果")
        memories = self.store.find_memories("g")
        self.assertEqual(len(memories), 1)
        self.assertEqual(memories[0]["title"], "苹果偏好")


class TestMaxStepsAndPrompt(AgentTestCase):
    def test_max_steps_default_is_four(self):
        brain = AgentBrain(self.store)
        self.assertEqual(brain._max_steps, 4)
        self.assertEqual(load_agent_config({})["max_steps"], 4)

    def test_max_steps_reads_config_when_not_explicit(self):
        brain = AgentBrain(self.store, config={"agent": {"max_steps": 6}})
        self.assertEqual(brain._max_steps, 6)

    def test_prompt_contains_speed_constraints(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        system_content = fake.calls[0][0]["content"]
        self.assertIn("remember", system_content)  # 实现措辞是「优先使用 remember」，断言关键词即可
        self.assertIn("不要重复调用同一个工具", system_content)
        self.assertIn("立刻 finish", system_content)


# ---- 0032：action 归一化共用 helper（remember / create_memory / update_memory） ----

class TestActionArgResolution(AgentTestCase):
    def test_remember_with_builtin_name_writes_valid_action(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="挥手", action="wave")]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        result = brain.handle_miss("挥手")
        memory = self.store.find_memories("g")[0]
        self.assertEqual(memory["action"]["name"], "wave")
        self.assertEqual(validate_action(memory["action"]), [])  # 补全成完整合法 spec
        self.assertEqual(result["memory_id"], memory["id"])      # 返回 id 可查且动作正确

    def test_remember_with_name_shorthand_dict(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="点头", action={"name": "nod"})]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        brain.handle_miss("点点头")
        memory = self.store.find_memories("g")[0]
        self.assertEqual(memory["action"]["name"], "nod")
        self.assertEqual(validate_action(memory["action"]), [])

    def test_remember_with_full_spec_passthrough(self):
        spec = {"name": "custom_move", "label": "自定义动作", "duration_ms": 500,
                "keyframes": [{"t": 0, "joints": {"head_lift": 90}},
                              {"t": 500, "joints": {"head_lift": 120}}]}
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="自定义动作", action=spec)]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        brain.handle_miss("抬头")
        self.assertEqual(self.store.find_memories("g")[0]["action"], spec)  # 原样写入

    def test_remember_unknown_action_name_error_not_raise(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="x", action="不存在的动作")]),
                assistant("我换成 wave 重试"),
            ]
        )
        result = brain.handle_miss("记一下")  # 不抛、循环继续
        content = tool_messages(fake.calls[-1])[0]["content"]
        self.assertIn('"error"', content)
        self.assertIn("unknown action name", content)
        self.assertIn("wave", content)  # 错误里列出可用内置动作名
        self.assertEqual(self.store.find_memories("g"), [])  # 没写入

    def test_remember_without_action_writes_memory(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="纯文本记忆")]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        result = brain.handle_miss("记一下")
        memory = self.store.find_memories("g")[0]
        self.assertIsNone(memory["action"])       # 动作可为 None
        self.assertIsNone(result["action"])

    def test_create_memory_and_remember_parse_identically(self):
        self.store.create_index("g", "g", "G 类")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "create_memory", index_path="g", title="a", action="nod")]),
                assistant(None, [tool_call("c2", "remember", index_path="g", title="b", action={"name": "nod"})]),
                assistant("好", [tool_call("c3", "finish", reply_text="好", summary="ok")]),
            ]
        )
        brain.run("点头，记两条")
        first, second = self.store.find_memories("g")
        self.assertEqual(first["action"], second["action"])  # 同一 helper → 解析一致
        self.assertEqual(validate_action(first["action"]), [])

    def test_update_memory_action_shorthand(self):
        self.store.create_index("g", "g", "G 类")
        mid = self.store.create_memory("g", "问好", reply_text="你好呀")
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "update_memory", memory_id=mid, action="nod")]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        brain.run("点头", trigger="manual")
        memory = self.store.get_memory(mid)
        self.assertEqual(memory["action"]["name"], "nod")
        self.assertEqual(validate_action(memory["action"]), [])

    def test_remember_returns_findable_memory_id(self):
        brain, _ = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="g", label="g",
                                           description="G 类", title="挥手", action="wave")]),
                assistant("好", [tool_call("c2", "finish", reply_text="好", summary="ok")]),
            ]
        )
        result = brain.handle_miss("挥手")
        memory = self.store.get_memory(result["memory_id"])
        self.assertIsNotNone(memory)
        self.assertEqual(memory["action"]["name"], "wave")
        self.assertEqual(validate_action(memory["action"]), [])


# ---- 0035：description 要含用户可能说的例子 ----

class TestDescriptionExamplesRequired(AgentTestCase):
    def test_tool_descriptions_ask_for_user_phrase_examples(self):
        create_index = next(t for t in AGENT_TOOLS if t["function"]["name"] == "create_index_node")
        remember = next(t for t in AGENT_TOOLS if t["function"]["name"] == "remember")
        self.assertIn("例子", create_index["function"]["description"])
        self.assertIn("例子", remember["function"]["description"])

    def test_miss_prompt_asks_for_user_phrase_examples(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        self.assertIn("用户可能说的例子", fake.calls[0][0]["content"])


# ---- 0038：keywords 覆盖要求（prompt 与工具描述） ----

class TestKeywordsGuidance(AgentTestCase):
    def test_miss_prompt_requires_quantity_and_coverage(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("5~8", prompt)
        self.assertIn("英文逗号", prompt)
        self.assertIn("同义说法", prompt)
        self.assertIn("口语变体", prompt)

    def test_miss_prompt_has_keyword_examples(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("转个圈", prompt)
        self.assertIn("往前走", prompt)

    def test_miss_prompt_rules_against_single_char_and_punctuation(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("你好")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("长度 ≥ 2", prompt)
        self.assertIn("不要写标点", prompt)

    def test_organize_prompt_has_keywords_guidance(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.organize(trigger="idle")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("5~8", prompt)
        self.assertIn("口语变体", prompt)

    def test_tool_descriptions_require_keyword_coverage(self):
        for name in ("remember", "create_memory", "update_memory"):
            tool = next(t for t in AGENT_TOOLS if t["function"]["name"] == name)
            description = tool["function"]["parameters"]["properties"]["keywords"]["description"]
            self.assertIn("同义说法", description, name)
            self.assertIn("5~8", description, name)

    def test_tool_schema_names_unchanged(self):
        self.assertEqual(
            {t["function"]["name"] for t in AGENT_TOOLS},
            {
                "list_index_tree", "remember", "search_memory", "find_similar_memories",
                "get_index_node", "create_index_node", "update_index_node", "create_memory",
                "update_memory", "delete_memory", "merge_memories", "build_action",
                "build_expression", "finish",
            },
        )


if __name__ == "__main__":
    unittest.main()


class TestExpressionJsonStringArg(unittest.TestCase):
    """0039c：模型常把 build_expression 返回的对象**序列化成 JSON 字符串**再传给
    create_memory / update_memory / remember。旧实现把它当"表情名"查库，报
    unknown expression name: {"name": "happy", ...}，白费一步（拖慢 agent，
    有时步数用尽还会丢掉动作）。实测 transcript 里就是这么炸的。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = MemoryStore(os.path.join(self.dir, "m.db"))
        self.store.ensure_path(["g"], description="测试")
        self.brain = AgentBrain(self.store, config={"agent": {"api_key": "k", "base_url": "http://x"}})

    def tearDown(self):
        self.store.close()

    def _spec(self):
        return expression_model.resolve_expression("happy")

    def test_create_memory_accepts_json_string_expression(self):
        payload = json.dumps(self._spec(), ensure_ascii=False)
        result = self.brain._tool_create_memory(
            {"index_path": "g", "title": "打招呼", "expression": payload}
        )
        self.assertNotIn("error", result)
        mid = result["memory_id"]
        self.assertEqual(self.store.get_memory(mid)["expression"]["name"], "happy")

    def test_update_memory_accepts_json_string_expression(self):
        mid = self.store.create_memory("g", "打招呼")
        payload = json.dumps(self._spec(), ensure_ascii=False)
        result = self.brain._tool_update_memory({"memory_id": mid, "expression": payload})
        self.assertNotIn("error", result)
        self.assertEqual(self.store.get_memory(mid)["expression"]["name"], "happy")

    def test_remember_accepts_json_string_expression(self):
        payload = json.dumps(self._spec(), ensure_ascii=False)
        result = self.brain._tool_remember(
            {"index_path": "g", "title": "打招呼", "expression": payload}
        )
        self.assertNotIn("error", result)
        self.assertEqual(self.store.get_memory(result["memory_id"])["expression"]["name"], "happy")

    def test_builtin_name_still_works(self):
        result = self.brain._tool_create_memory(
            {"index_path": "g", "title": "打招呼", "expression": "happy"}
        )
        self.assertNotIn("error", result)
        self.assertEqual(self.store.get_memory(result["memory_id"])["expression"]["name"], "happy")

    def test_malformed_json_string_still_errors_without_raising(self):
        result = self.brain._tool_create_memory(
            {"index_path": "g", "title": "打招呼", "expression": '{"name": "happy"'}
        )
        self.assertIn("error", result)
        self.assertEqual(self.store.find_memories("g"), [])

    def test_invalid_json_spec_reports_validation_errors(self):
        payload = json.dumps({"name": "custom"}, ensure_ascii=False)  # 缺必填字段
        result = self.brain._tool_create_memory(
            {"index_path": "g", "title": "打招呼", "expression": payload}
        )
        self.assertIn("validation_errors", result)


class TestActionJsonStringArg(unittest.TestCase):
    """0039c：与 expression 对称——模型也会把 build_action 返回的对象序列化成
    JSON 字符串传进 action 参数（实测 transcript: unknown action name: {"name": "forward"}）。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = MemoryStore(os.path.join(self.dir, "m.db"))
        self.store.ensure_path(["g"], description="测试")
        self.brain = AgentBrain(self.store, config={"agent": {"api_key": "k", "base_url": "http://x"}})

    def tearDown(self):
        self.store.close()

    def test_action_json_string_is_parsed(self):
        payload = json.dumps({"name": "wave"}, ensure_ascii=False)
        self.brain._active_user_text = "挥手"
        result = self.brain._tool_create_memory(
            {"index_path": "g", "title": "挥手", "action": payload}
        )
        self.assertNotIn("error", result)
        action = self.store.get_memory(result["memory_id"])["action"]
        self.assertEqual(action["name"], "wave")
        self.assertEqual(validate_action(action), [])  # 解析成**完整**合法 spec

    def test_action_json_full_spec_is_parsed(self):
        from action_model import builtin_actions
        payload = json.dumps(builtin_actions()["nod"], ensure_ascii=False)
        self.brain._active_user_text = "点头"
        result = self.brain._tool_remember(
            {"index_path": "g", "title": "点头", "action": payload}
        )
        self.assertNotIn("error", result)
        self.assertEqual(self.store.get_memory(result["memory_id"])["action"]["name"], "nod")

    def test_malformed_action_json_still_errors(self):
        result = self.brain._tool_create_memory(
            {"index_path": "g", "title": "挥手", "action": '{"name": "wave"'}
        )
        self.assertIn("error", result)


class TestBuildActionPartialSpec(unittest.TestCase):
    """0039c：spec 参数改为**在选中的内置动作之上合并**，不是整体替换。
    模型常只给不完整的 spec（例如只有 keyframes），旧实现直接校验失败、白费一步。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = MemoryStore(os.path.join(self.dir, "m.db"))
        self.store.ensure_path(["g"], description="测试")
        self.brain = AgentBrain(self.store, config={"agent": {"api_key": "k", "base_url": "http://x"}})

    def tearDown(self):
        self.store.close()

    def test_partial_spec_is_completed_from_builtin(self):
        result = self.brain._tool_build_action({
            "description": "快速前进",
            "name_hint": "forward",
            "spec": {"keyframes": [{"t": 0, "tracks": {"linear": 0.9}}, {"t": 500, "tracks": {"linear": 0.9}}]},
        })
        self.assertNotIn("error", result)
        spec = result["action"]
        self.assertEqual(validate_action(spec), [])       # 补全成完整合法 spec
        self.assertGreater(spec["duration_ms"], 0)        # 缺失字段由内置动作补上
        self.assertEqual(spec["keyframes"][0]["tracks"]["linear"], 0.9)  # 模型给的值优先

    def test_full_spec_still_wins(self):
        from action_model import builtin_actions
        full = builtin_actions()["nod"]
        result = self.brain._tool_build_action({"description": "点头", "spec": full})
        self.assertNotIn("error", result)
        self.assertEqual(result["action"]["name"], "nod")
        self.assertEqual(result["action"]["duration_ms"], full["duration_ms"])


# ---- 0045：闲聊/笑话不建记忆 + keywords 必须含短核心词 ----

class TestMissPromptMemoryScope(AgentTestCase):
    """0045：讲笑话/闲聊不写记忆；只有「产生动作」和「明确要求记住」才建；
    keywords 必须包含 2~4 字短核心词，否则换个说法就回忆不起来。"""

    def test_miss_prompt_says_only_two_cases_create_memory(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("讲个笑话")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("只有两类情况才建记忆", prompt)
        self.assertIn("产生了动作", prompt)
        self.assertIn("明确要求记住", prompt)

    def test_miss_prompt_names_joke_and_chitchat_as_no_memory(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("讲个笑话")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("讲笑话", prompt)
        self.assertIn("闲聊", prompt)
        self.assertIn("寒暄", prompt)

    def test_miss_prompt_forbids_reply_text_into_memory(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("讲个笑话")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("不要把回复原文写进记忆", prompt)

    def test_miss_prompt_requires_short_core_keywords(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.handle_miss("讲个笑话")
        prompt = fake.calls[0][0]["content"]
        self.assertIn("必须包含 2~4 字短核心词", prompt)

    def test_remember_and_create_memory_tools_carry_no_chitchat_rule(self):
        remember = next(t for t in AGENT_TOOLS if t["function"]["name"] == "remember")
        self.assertIn("只有两类情况才建记忆", remember["function"]["description"])
        self.assertIn("不要把回复原文", remember["function"]["description"])
        create_memory = next(t for t in AGENT_TOOLS if t["function"]["name"] == "create_memory")
        self.assertIn("只有两类情况才建记忆", create_memory["function"]["description"])
        self.assertIn("不要把回复原文", create_memory["function"]["description"])


# ---- 0052：idle 隐式事实提取（extract_implicit_facts） ----------------------

class TestImplicitFacts(AgentTestCase):
    TURNS = [
        {"role": "user", "content": "我最近在学吉他"},
        {"role": "assistant", "content": "酷呀，学多久啦"},
    ]

    def test_extract_implicit_facts_runs_loop_and_counts_created(self):
        brain, fake = self.brain(
            script=[
                assistant(None, [tool_call("c1", "remember", index_path="user_info/likes",
                                           label="likes", description="用户喜欢的东西",
                                           title="在学吉他", reply_text="用户最近在学吉他",
                                           keywords="吉他,学吉他,爱好,喜欢")]),
                assistant(None, [tool_call("c2", "finish", reply_text="好的",
                                           summary="新增 1 条：在学吉他")]),
            ]
        )
        result = brain.extract_implicit_facts(list(self.TURNS))
        self.assertEqual(result["created"], 1)                 # 一条 remember → created=1
        self.assertEqual(result["summary"], "新增 1 条：在学吉他")
        self.assertEqual(result["steps"], 2)
        memories = self.store.find_memories("user_info/likes")
        self.assertEqual(len(memories), 1)                     # 记忆真的写进了 user_info 下
        self.assertEqual(memories[0]["title"], "在学吉他")
        # 对话原文进了 prompt（能看到用户原话）
        self.assertTrue(any("我最近在学吉他" in str(m.get("content") or "") for m in fake.calls[0]))
        self.assertEqual(self.store.recent_agent_jobs()[0]["trigger"], "implicit_scan")

    def test_implicit_scan_prompt_demands_selective_memory(self):
        brain, fake = self.brain(script=[assistant("好")])
        brain.extract_implicit_facts(list(self.TURNS))
        prompt = fake.calls[0][0]["content"]  # system prompt
        self.assertIn("没有明确要求记住", prompt)
        self.assertIn("不要记", prompt)
        self.assertNotIn("find_similar_memories", prompt)
        self.assertIn("user_info", prompt)                     # 索引落点
        self.assertIn("无新增", prompt)                         # 空手而归的出口

    def test_empty_turns_return_zero_without_model_call(self):
        brain, fake = self.brain(script=[assistant("不应被调到")])
        result = brain.extract_implicit_facts([])
        self.assertEqual(result["created"], 0)
        self.assertEqual(fake.calls, [])                       # 没调模型
        # 全是无效轮次同样不调
        result = brain.extract_implicit_facts(
            [{"role": "user", "content": "   "}, {"role": "system", "content": "x"}]
        )
        self.assertEqual(result["created"], 0)
        self.assertEqual(fake.calls, [])

    def test_llm_error_returns_error_dict_without_raising(self):
        brain, _ = self.brain(error=AgentLLMError("api down"))
        result = brain.extract_implicit_facts(list(self.TURNS))  # 不抛
        self.assertEqual(result["created"], 0)
        self.assertIn("error", result)
        self.assertIn("AgentLLMError", result["error"])

    def test_model_writes_nothing_reports_created_zero(self):
        before = self.store.stats()["memories"]
        brain, _ = self.brain(
            script=[assistant(None, [tool_call("c1", "finish", reply_text="好的",
                                               summary="无新增")])]
        )
        result = brain.extract_implicit_facts([{"role": "user", "content": "今天天气不错"}])
        self.assertEqual(result["created"], 0)
        self.assertEqual(self.store.stats()["memories"], before)  # 一条都没写


class TestActionAuthorizationRepair(AgentTestCase):
    def test_remember_returns_authorized_action_on_first_turn(self):
        brain, _ = self.brain(script=[
            assistant(None, [tool_call("r1", "remember", index_path="motions/forward",
                                       label="前进动作", description="按请求向前行驶",
                                       title="前进", keywords="前进,往前走",
                                       reply_text="可以。", action="forward")]),
            assistant(None, [tool_call("f1", "finish", reply_text="好", summary="记忆前进动作")]),
        ])
        result = brain.run("前进")
        self.assertEqual(result["action_status"], "ready")
        self.assertEqual(result["action"]["name"], "forward")
        self.assertEqual(result["action_rejections"], 0)

    def test_rejected_memory_action_is_repaired_within_budget(self):
        right_only = {"name": "right_raise", "duration_ms": 200, "loop": False,
                      "keyframes": [{"t": 0, "joints": {"right_arm_lift": 90}},
                                    {"t": 200, "joints": {"right_arm_lift": 130}}]}
        brain, fake = self.brain(script=[
            assistant(None, [tool_call("r1", "remember", index_path="motions/raise",
                                       label="举手动作", description="按要求抬起指定手臂",
                                       title="抬手", keywords="抬手,举手",
                                       reply_text="动作记忆", action="wave")]),
            assistant(None, [tool_call("b1", "build_action", description="抬起右手",
                                       spec=right_only)]),
            assistant(None, [tool_call("f1", "finish", reply_text="完成", summary="保存动作")]),
        ])
        result = brain.run("抬起右手")
        self.assertEqual(result["action_status"], "ready")
        self.assertEqual(result["action"]["name"], "right_raise")
        self.assertEqual(result["action_rejections"], 1)
        self.assertIn("head_lift", result["action_rejection_reason"])
        self.assertIn("head_lift", " ".join(m["content"] for m in tool_messages(fake.calls[1])))
        self.assertLessEqual(result["steps"], 4)

    def test_finish_cannot_claim_success_without_authorized_action(self):
        brain, fake = self.brain(script=[
            assistant(None, [tool_call("f1", "finish", reply_text="我已经挥手了", summary="完成")]),
            assistant(None, [tool_call("f2", "finish", reply_text="我已经挥手了", summary="完成")]),
        ])
        result = brain.run("挥手")
        self.assertIsNone(result["action"])
        self.assertEqual(result["action_status"], "not_executed")
        self.assertTrue(result["required_action_missing"])
        self.assertIn("没有执行", result["reply_text"])
        self.assertEqual(result["tool_failures"], 2)
        self.assertTrue(any('"error"' in m["content"] for call in fake.calls for m in tool_messages(call)))
