"""Decision agent: thinking-ON tool-calling loop over the memory store
(ROBOT-PROCESSING-STAGE §6).

Trigger points: MISS (create index/memory/action), idle & manual organizing,
and the idle implicit-fact scan (0052, trigger ``implicit_scan``: re-read the
conversation since the last scan and remember what was never asked to be
remembered but is worth keeping).
Every run writes an ``agent_job``
row (``failed`` on exceptions too) via :class:`memory_store.MemoryStore`.

Two pieces:

* :class:`AgentLLMClient` — NON-streaming OpenAI-compatible chat completions
  with ``tools``/``tool_choice="auto"`` and ``extra_body={"thinking":
  {"type": "enabled"}}`` (the agent MUST think; the plain replier in
  :mod:`llm_reply` is the opposite).  Prefers the ``openai`` package, falls
  back to stdlib urllib (mirroring :mod:`llm_cloud`).
* :class:`AgentBrain` — the tool-call loop: system prompt per trigger, strict
  OpenAI message ordering (every assistant ``tool_calls`` message is followed
  by matching ``role="tool"`` messages), tool results folded back as JSON
  strings, loop ends on ``finish`` / content-only reply / ``max_steps``.

Stdlib only plus the in-repo :mod:`memory_store` / :mod:`action_model`.
"""

from __future__ import annotations

import copy
import json
import logging
import socket
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Mapping, Sequence

import action_model
import expression_model
import memory_store
from memory_store import MemoryStore

log = logging.getLogger("xiaozhi.agent")

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_MODEL = "doubao-seed-2-1-lite-260915"
DEFAULT_TEMPERATURE = 0.3
DEFAULT_TIMEOUT = 60.0
# 兜底回复：模型没给出可用 reply_text 时对用户说的话（0016）
DEFAULT_MISS_REPLY = "好呀，我在呢。"

AGENT_SYSTEM_PROMPT = (
    "你是履带机器人小a 的决策 agent，可以调用工具查看和修改记忆库"
    "（建索引、写记忆、造动作/表情、整理重复）。所有结论只依据工具返回的事实，不要编造。"
    "给用户的回复要短、口语化，通常 50 字以内。"
    "回复要配一个合适的表情：可调用 build_expression 生成，或在 create_memory/update_memory "
    "的 expression 参数里直接用内置表情名；表情要跟语气一致。"
    "索引路径形如 greeting/hello（斜杠分层），没有 root 这种节点，也不能为空；"
    "改动或查看索引前必须先调 list_index_tree，只能使用其返回里出现过的 path。"
    + action_model.JOINT_RULES_TEXT  # 0020 (R2)：关节/履带能力边界写死，单一来源
    + "节奏要求：能一步完成就别分多步；不要重复调用同一个工具；"
    "不确定索引路径时才调 list_index_tree（树小不用先探查）；"
    "建完记忆/给完回复就立刻 finish。建记忆优先用 remember（一次调用完成建索引+写记忆）。"
)
# 0038：keywords 覆盖要求（miss/organize prompt 与工具描述共用，避免漂移）。
# 确定性匹配按「输入包含 keyword 子串」命中（0045 起另有共享 2 字组的宽松
# 兜底，但短核心词仍是最可靠的命中方式）——keywords 越全命中率越高。
KEYWORDS_GUIDE = (
    "写 keywords 时必须覆盖用户可能的多种说法：至少 5~8 个、用英文逗号分隔；"
    "必须包含用户原话本身、去掉修饰语的核心动词短语、同义说法、口语变体；"
    "**必须包含 2~4 字短核心词**（如：生日、名字、猫、喜好、颜色、地址），"
    "不要把长短语当唯一写法——反例：只写「我的生日是3月5日」，用户问「我生日是哪天」"
    "就匹配不上；正例：用户说「记住我的生日是3月5日」→ keywords 写 "
    "生日,我的生日,3月5日,生日是哪天（短核心词+原话+变体都要有）；"
    "每个 keyword 长度 ≥ 2（单字会被匹配忽略），不要写标点、不要写整句长句"
    "（匹配按子串进行，长句反而匹配不到）；例如用户说「跟我转个圈」→ keywords 写 "
    "转个圈,转圈,转一圈,旋转,转一下,原地转圈；用户说「往前走」→ keywords 写 "
    "往前走,向前走,前进,往前,向前,往前走一点。"
)
TRIGGER_INSTRUCTIONS: dict[str, str] = {
    "miss": "用户刚才的话没有命中任何记忆。**只有两类情况才建记忆**：(a) 本轮**产生了动作**（动作记忆）；(b) 用户**明确要求记住某条信息**（如「记住我的生日是3月5日」「我叫小明」）。**其它一律不建记忆**——讲笑话、闲聊、寒暄、问天气、问时间、问「你是谁」这类都不建；也**不要把回复原文写进记忆**（尤其是笑话、故事、闲聊内容——写进去，下次会把同一个笑话再讲一遍）。属于这两类时：先用 find_similar_memories 查重——已有相似度 ≥ 0.75 的记忆就 update_memory 更新它（补 keywords/notes/更好的 reply_text），不要新建；没有相似记忆才建记忆：**优先用 remember 一步完成建索引+写记忆**（不要拆成 create_index_node+create_memory 两步），需要单独建索引用 create_index_node；建索引节点时必须同时给出 description（空描述会让路由失败），且 description 要写明区别——与已有兄弟节点语义接近时，必须写清什么时候选它、不选谁；description 里还要给出 2~4 个用户可能说的例子（如：用户说 往前走 / 前进 / 再走一次 时选这个）。" + KEYWORDS_GUIDE + "收尾**必须**调用 finish：reply_text 写「你要直接对用户说的那句话」（口语、50 字以内、不要提记忆/索引/工具这些内部词），summary 写你做了什么改动。",
    "idle": "现在是空闲整理时间。请：合并同义或近似的记忆条目（先用 find_similar_memories 找相似度 ≥ 0.75 的候选，再用 merge_memories 合并，summary 里报告合并了几条）、给空 description 的索引节点补描述（description 不能留空，新建索引节点也必须同时给 description，否则路由会失败）、给缺 keywords 的记忆补关键词——" + KEYWORDS_GUIDE + "删除明显重复的索引节点；用工具实际修改，最后用 finish 汇总。",
    "manual": "用户手动触发了整理。请：合并同义或近似的记忆条目（先用 find_similar_memories 找相似度 ≥ 0.75 的候选，再用 merge_memories 合并，summary 里报告合并了几条）、给空 description 的索引节点补描述（description 不能留空，新建索引节点也必须同时给 description，否则路由会失败）、给缺 keywords 的记忆补关键词——" + KEYWORDS_GUIDE + "删除明显重复的索引节点；用工具实际修改，最后用 finish 汇总。",
    # 0052：idle 隐式事实提取——任务书与 miss/organize 完全不同（不是整理既有记忆，
    # 而是从对话里找"没被要求记住但值得记住"的信息）。
    "implicit_scan": (
        "现在做的是隐式记忆提取：随后的用户消息里是你上次整理之后到现在的全部对话。"
        "请从中找出用户**没有明确要求记住**、但**值得长期记住**的信息：喜好、习惯、"
        "饮食禁忌、个人信息（名字/生日/住址/工作）、约定与计划。"
        "不要记：寒暄、笑话原文、一次性问答、你自己的回复、纯粹的情绪表达。"
        "对每条值得记的信息，用 remember 工具写入记忆：index_path 用 user_info 下的合适节点"
        "（如 user_info/likes、user_info/birthday、user_info/profile），"
        "keywords 要含 2~4 字短核心词。"
        "不要重复写入已有记忆：每条写入前先调 find_similar_memories 查重，"
        "有相似度 ≥ 0.75 的候选就跳过（或 update_memory 补充），绝不新建重复条目。"
        "没有值得记的就什么都不要写，直接 finish 并在 summary 里说明「无新增」。"
        "收尾必须调用 finish：summary 写本次新增了几条记忆、各是什么。"
    ),
}


class AgentLLMError(RuntimeError):
    """Raised when the agent LLM request fails (never swallowed)."""


# --- non-streaming tool-calling client -------------------------------------

class AgentLLMClient:
    """Sync ``POST /chat/completions`` with tools; openai package or urllib."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = DEFAULT_TEMPERATURE,
        thinking: str = "enabled",
        timeout: float = DEFAULT_TIMEOUT,
        max_tokens: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.temperature = temperature
        self.thinking = thinking
        self.timeout = timeout
        self.max_tokens = max_tokens

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """One non-streaming call; returns a normalized assistant message."""
        try:
            from openai import OpenAI  # lazy: optional dependency
        except ImportError:
            return self._complete_urllib(messages, tools)
        try:
            client = OpenAI(base_url=self.base_url or None, api_key=self.api_key, timeout=self.timeout)
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature,
                "stream": False,
                "extra_body": {"thinking": {"type": self.thinking}},
            }
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
            if self.max_tokens is not None:
                kwargs["max_tokens"] = self.max_tokens
            response = client.chat.completions.create(**kwargs)
            # 0048：把 agent 侧的 token 用量也累加进同一个统计器（本地导入避免循环依赖）
            try:
                from llm_cloud import record_usage
                record_usage(getattr(response, "usage", None))
            except Exception:  # noqa: BLE001 - 统计绝不能影响对话
                pass
            message = self._normalize_object_message(response.choices[0].message)
            # 0049：空回复（既没内容也没工具调用）重试一次——Ark/GLM 偶发空返回，
            # 否则 agent 会直接把"没回话"当成结束条件，白白浪费整轮。
            if not (message.get("content") or message.get("tool_calls")):
                response = client.chat.completions.create(**kwargs)
                try:
                    from llm_cloud import record_usage as _ru
                    _ru(getattr(response, "usage", None))
                except Exception:  # noqa: BLE001
                    pass
                message = self._normalize_object_message(response.choices[0].message)
            return message
        except AgentLLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AgentLLMError(f"agent LLM request failed: {exc}") from exc

    def _complete_urllib(self, messages: list[dict], tools: list[dict] | None) -> dict:
        url = self.base_url + "/chat/completions"
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
            "thinking": {"type": self.thinking},  # extra_body 键平铺进 body
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if self.max_tokens is not None:
            body["max_tokens"] = self.max_tokens
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            raise AgentLLMError(f"agent LLM HTTP {exc.code}: {detail or exc.reason}") from exc
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            raise AgentLLMError(f"agent LLM request failed: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgentLLMError(f"agent LLM returned invalid JSON: {exc}") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            raise AgentLLMError("agent LLM response has no choices")
        return self._normalize_dict_message(choices[0].get("message") or {})

    @staticmethod
    def _normalize_object_message(message: Any) -> dict:
        tool_calls = []
        for call in getattr(message, "tool_calls", None) or []:
            fn = getattr(call, "function", None)
            tool_calls.append(
                {
                    "id": getattr(call, "id", "") or "",
                    "type": getattr(call, "type", "function") or "function",
                    "function": {
                        "name": getattr(fn, "name", "") or "",
                        "arguments": getattr(fn, "arguments", "") or "",
                    },
                }
            )
        return {"role": "assistant", "content": getattr(message, "content", None), "tool_calls": tool_calls}

    @staticmethod
    def _normalize_dict_message(message: Mapping[str, Any]) -> dict:
        tool_calls = []
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            tool_calls.append(
                {
                    "id": str(call.get("id") or ""),
                    "type": str(call.get("type") or "function"),
                    "function": {"name": str(fn.get("name") or ""), "arguments": str(fn.get("arguments") or "")},
                }
            )
        return {"role": "assistant", "content": message.get("content"), "tool_calls": tool_calls}


# --- tool schemas ------------------------------------------------------------

def _tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


AGENT_TOOLS: list[dict] = [
    _tool(
        "list_index_tree",
        "列出全部真实索引节点（roots 列表，每个节点带 path/label/description/children/memory_count；"
        "不含虚拟根节点，返回里出现的每个 path 都可直接用于 get/update）",
        {},
    ),
    _tool(
        "remember",
        "一步完成「确保索引节点存在 + 写入记忆」——MISS 建记忆的优先选择，"
        "比 create_index_node+create_memory 少 1~2 次往返。索引已存在时不覆盖已有 description"
        "（原描述为空时才用新描述补上）；节点不存在时 label/description 必填。"
        "action 可以是内置动作名（如 \"wave\"）、{\"name\": \"wave\"} 简写或完整 ActionSpec；"
        "description 里要给出 2~4 个用户可能说的例子。"
        "只有两类情况才建记忆：本轮产生了动作，或用户明确要求记住某条信息；"
        "讲笑话、闲聊、寒暄这类一律不建，也不要把回复原文（笑话、故事、闲聊内容）写进记忆",
        {
            "index_path": {"type": "string", "description": "索引路径，如 greeting/hello"},
            "label": {"type": "string", "description": "给路由用的短标识（英文/拼音）；节点已存在可省略"},
            "description": {"type": "string",
                            "description": "给路由用的中文描述（要能区分兄弟节点）；节点已存在可省略"},
            "title": {"type": "string"},
            "reply_text": {"type": "string", "description": "可复用的回复"},
            "keywords": {"type": "string",
                         "description": "逗号分隔的关键词，至少 5~8 个：用户原话、核心动词短语、同义说法、口语变体；"
                                        "每个长度 ≥ 2，不要标点与整句（例：转个圈,转圈,转一圈,旋转,转一下,原地转圈）"},
            "action": {"type": ["string", "object"],
                       "description": "内置动作名（如 \"wave\"）、{\"name\": \"wave\"} 简写或完整 ActionSpec；可省略（记忆不一定有动作）"},
            "expression": {"type": ["string", "object"],
                           "description": "内置表情名（happy/sad/angry/sleepy 等）或完整 expression spec；省略＝无表情"},
            "notes": {"type": "string"},
        },
        ["index_path", "title"],
    ),
    _tool(
        "search_memory",
        "按关键词子串搜索记忆条目",
        {"query": {"type": "string", "description": "搜索词"}, "limit": {"type": "integer", "description": "上限，默认 5"}},
        ["query"],
    ),
    _tool(
        "find_similar_memories",
        "记忆查重：找与给定文本相似（标题或回复文本相似度达阈值）的既有记忆；"
        "create_memory 之前必须先调用，有 ≥0.75 的候选就 update_memory 更新、不要新建",
        {
            "text": {"type": "string", "description": "要查重的文本（准备建的标题或用户原话）"},
            "index_path": {"type": "string", "description": "可选；只在该索引节点（含子孙）下找"},
            "threshold": {"type": "number", "description": "相似度阈值，默认 0.75"},
        },
        ["text"],
    ),
    _tool("get_index_node", "查看单个索引节点详情", {"path": {"type": "string", "description": "索引路径"}}, ["path"]),
    _tool(
        "create_index_node",
        "创建索引节点；缺失的父层会自动补建。description 必须能把该节点与兄弟节点区分开："
        "写清「什么时候该选我」，并给出 2~4 个用户可能说的例子，例如："
        "motion/forward → 用户说 往前走 / 前进 / 再走一次 时选这个；"
        "motion/turn_left → 用户说 左转 / 往左拐 时选这个（不是前进）",
        {
            "path": {"type": "string", "description": "索引路径，如 greeting/hello"},
            "label": {"type": "string", "description": "给路由用的短标识（英文/拼音）"},
            "description": {"type": "string", "description": "给路由用的中文描述"},
            "parent_path": {"type": "string", "description": "可省略；父路径（默认从 path 推导）"},
        },
        ["path", "label", "description"],
    ),
    _tool(
        "update_index_node",
        "更新索引节点的 label/description；path 必须是 list_index_tree 返回里出现过的"
        "真实路径（形如 greeting/hello；没有 root 这种节点，也不能为空）",
        {"path": {"type": "string"}, "label": {"type": "string"}, "description": {"type": "string"}},
        ["path"],
    ),
    _tool(
        "create_memory",
        "往某个索引节点下写一条记忆。只有两类情况才建记忆：本轮产生了动作，"
        "或用户明确要求记住某条信息；讲笑话、闲聊、寒暄这类一律不建，"
        "也不要把回复原文（笑话、故事、闲聊内容）写进记忆",
        {
            "index_path": {"type": "string", "description": "已存在的索引路径"},
            "title": {"type": "string"},
            "reply_text": {"type": "string", "description": "可复用的回复"},
            "keywords": {"type": "string",
                         "description": "逗号分隔的关键词，至少 5~8 个：用户原话、核心动词短语、同义说法、口语变体；"
                                        "每个长度 ≥ 2，不要标点与整句（例：转个圈,转圈,转一圈,旋转,转一下,原地转圈）"},
            "action": {"type": "object", "description": "ActionSpec，可省略（记忆不一定有动作）"},
            "expression": {"type": ["string", "object"],
                           "description": "表情：内置表情名（happy/sad/angry/sleepy 等）或完整 expression spec；省略＝无表情"},
            "need_agent": {"type": "boolean", "description": "该记忆是否强制走 agent"},
            "notes": {"type": "string"},
        },
        ["index_path", "title"],
    ),
    _tool(
        "update_memory",
        "更新记忆字段（title/keywords/reply_text/action/expression/need_agent/notes）",
        {
            "memory_id": {"type": "integer"},
            "title": {"type": "string"},
            "keywords": {"type": "string",
                         "description": "逗号分隔的关键词，至少 5~8 个：用户原话、核心动词短语、同义说法、口语变体；"
                                        "每个长度 ≥ 2，不要标点与整句（例：转个圈,转圈,转一圈,旋转,转一下,原地转圈）"},
            "reply_text": {"type": "string"},
            "action": {"type": "object", "description": "ActionSpec 或 null（清除动作）"},
            "expression": {"type": ["string", "object", "null"],
                           "description": "内置表情名/spec；null＝清除表情"},
            "need_agent": {"type": "boolean"},
            "notes": {"type": "string"},
        },
        ["memory_id"],
    ),
    _tool("delete_memory", "删除一条记忆", {"memory_id": {"type": "integer"}}, ["memory_id"]),
    _tool(
        "merge_memories",
        "合并同义/近似记忆：把 merge_ids 的记忆并入 keep_id（hit_count 求和、keywords 并集、"
        "空字段补齐）并删除被合并条目；整理时合并近似条目用这个",
        {
            "keep_id": {"type": "integer", "description": "要保留的记忆 id"},
            "merge_ids": {"type": "array", "description": "要被合并删除的记忆 id 列表"},
        },
        ["keep_id", "merge_ids"],
    ),
    _tool(
        "build_action",
        "生成动作：先用内置动作做基底（name_hint 指定，或按 description 语义挑选），"
        "可用 spec 覆盖关键帧；产出必须通过校验，不通过会把错误列表返回给你重试。"
        + action_model.JOINT_RULES_TEXT,  # 0020 (R2)：能力边界单一来源
        {
            "description": {"type": "string", "description": "想要的动作描述"},
            "name_hint": {"type": "string", "description": "内置动作名提示（wave/nod/forward…）"},
            "spec": {"type": "object", "description": "完整 ActionSpec 覆盖（给了就以它为准）"},
        },
        ["description"],
    ),
    _tool(
        "build_expression",
        "生成表情：按 description 从内置表情里挑最贴切的做基底（name_hint 可指定），可用 overrides 微调 eyes/mouth/color/animation 字段；产出必须通过校验，不通过会把错误列表返回给你重试",
        {
            "description": {"type": "string", "description": "想要的表情描述，如“被夸了很开心”"},
            "name_hint": {"type": "string", "description": "内置表情名提示（happy/angry/sleepy…）"},
            "overrides": {"type": "object", "description": "字段微调，如 {\"eyes\":{\"openness\":0.4},\"color\":\"#FFB84D\"}"},
        },
        ["description"],
    ),
    _tool(
        "finish",
        "收尾：提交你要对用户说的话 + 本次任务的内部总结",
        {
            "reply_text": {
                "type": "string",
                "description": "你要直接对用户说的那一句话（口语、简短、50 字以内；不要提记忆/索引/工具这些内部词）",
            },
            "summary": {
                "type": "string",
                "description": "给日志看的内部总结：你做了哪些改动。这不是对用户说的话",
            },
        },
        ["reply_text"],
    ),
]


# --- helpers -----------------------------------------------------------------

def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_text(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    result = text.strip()
    for left, right in (('"', '"'), ("“", "”")):
        if len(result) >= 2 and result.startswith(left) and result.endswith(right):
            result = result[1:-1].strip()
            break
    while "\n\n" in result:
        result = result.replace("\n\n", "\n")
    return result


def _history_turns(history: Sequence[Mapping[str, str]] | None) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for turn in history or []:
        if not isinstance(turn, Mapping):
            continue
        role = turn.get("role")
        content = turn.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            turns.append((role, content.strip()))
    return turns


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def should_run_idle(last_run_ts: Any, now_ts: Any, interval_sec: Any) -> bool:
    """True when an idle organize run is due (design §6).  Never ran / bad
    timestamps / non-positive interval all mean "run it"."""
    try:
        interval = float(interval_sec)
    except (TypeError, ValueError):
        return True
    if interval <= 0:
        return True
    last = _to_datetime(last_run_ts)
    if last is None:
        return True
    now = _to_datetime(now_ts) or datetime.now()
    return (now - last).total_seconds() >= interval


# 0021 (R6)：idle 整理触发间隔的默认值与最短下限——错填小值会频繁整理烧额度。
MIN_IDLE_INTERVAL_SEC = 60
DEFAULT_IDLE_INTERVAL_SEC = 600

# 0031：agent 单轮最大步数默认值（原 8，收紧到 5 以压耗时）。
DEFAULT_MAX_STEPS = 5


def normalize_idle_interval(value: Any) -> int:
    """Idle 间隔归一化：非法/缺失 → 默认 600；数字（含数字字符串）先取整；
    小于 60 夹到 60。bool 一律视为非法。"""
    if isinstance(value, bool):
        return DEFAULT_IDLE_INTERVAL_SEC
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_IDLE_INTERVAL_SEC
    if number < MIN_IDLE_INTERVAL_SEC:
        return MIN_IDLE_INTERVAL_SEC
    return number


def load_agent_config(config: Mapping[str, Any] | None = None, path: str = "config.json") -> dict:
    """Merge config.json's ``agent`` section over module defaults; missing
    pieces never raise.  NOTE: the ``thinking`` key is ignored — the agent
    forces ``"enabled"``."""
    section: Any = {}
    if isinstance(config, Mapping):
        section = config.get("agent", {})
    else:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                full = json.load(fh)
        except (OSError, json.JSONDecodeError):
            full = {}
        if isinstance(full, dict):
            section = full.get("agent", {})
    if not isinstance(section, dict):
        section = {}
    # 凭证回退：真实 config.json 里通常只有 llm 段（agent 段是可选的）。
    # agent 段没给 base_url/api_key/model 时沿用 llm 段，否则 agent 会拿空 key 直接失败
    # （Lead 用真 ARK key 冒烟时踩到：AgentLLMError: Missing credentials）。
    _source = config if isinstance(config, Mapping) else (full if isinstance(full, dict) else {})
    _cand = _source.get("llm") if isinstance(_source, dict) else None
    llm_section: dict[str, Any] = _cand if isinstance(_cand, dict) else {}
    merged: dict[str, Any] = {
        "base_url": DEFAULT_BASE_URL,
        "api_key": "",
        "model": DEFAULT_MODEL,
        "temperature": DEFAULT_TEMPERATURE,
        "timeout": DEFAULT_TIMEOUT,
        "max_tokens": None,
        "max_steps": DEFAULT_MAX_STEPS,  # 0031
    }
    for key, default in merged.items():
        value = section.get(key)
        if value is None and key in ("base_url", "api_key", "model"):
            value = llm_section.get(key)
        if value is None:
            continue
        merged[key] = value
    try:
        merged["temperature"] = float(merged["temperature"])
    except (TypeError, ValueError):
        merged["temperature"] = DEFAULT_TEMPERATURE
    try:
        merged["timeout"] = float(merged["timeout"])
    except (TypeError, ValueError):
        merged["timeout"] = DEFAULT_TIMEOUT
    if merged["max_tokens"] is not None:
        try:
            merged["max_tokens"] = int(merged["max_tokens"])
        except (TypeError, ValueError):
            merged["max_tokens"] = None
    return merged


# --- the brain ---------------------------------------------------------------

_MUTATION_TOOLS = frozenset(
    {"create_index_node", "update_index_node", "create_memory", "update_memory", "delete_memory"}
)


class AgentBrain:
    """Tool-calling agent over :class:`memory_store.MemoryStore` (design §6)."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        client: Any = None,
        config: Mapping[str, Any] | None = None,
        client_factory: Any = None,
        max_steps: int | None = None,
    ) -> None:
        self._store = store
        self._client = client
        self._config = config
        self._client_factory = client_factory
        # 0031：max_steps 未显式给定时，读 config.agent.max_steps，再兜底 DEFAULT_MAX_STEPS
        if max_steps is None:
            agent_cfg = config.get("agent") if isinstance(config, Mapping) else None
            if isinstance(agent_cfg, Mapping):
                max_steps = agent_cfg.get("max_steps")
        try:
            max_steps = int(max_steps)
        except (TypeError, ValueError):
            max_steps = DEFAULT_MAX_STEPS
        self._max_steps = max(1, max_steps)
        self._handlers: dict[str, Any] = {
            "list_index_tree": self._tool_list_index_tree,
            "remember": self._tool_remember,
            "search_memory": self._tool_search_memory,
            "find_similar_memories": self._tool_find_similar_memories,
            "get_index_node": self._tool_get_index_node,
            "create_index_node": self._tool_create_index_node,
            "update_index_node": self._tool_update_index_node,
            "create_memory": self._tool_create_memory,
            "update_memory": self._tool_update_memory,
            "delete_memory": self._tool_delete_memory,
            "merge_memories": self._tool_merge_memories,
            "build_action": self._tool_build_action,
            "build_expression": self._tool_build_expression,
            "finish": self._tool_finish,
        }

    # --- entry points ------------------------------------------------------

    def run(self, user_text: str, *, trigger: str = "miss", context: Mapping[str, Any] | None = None,
            history: Sequence[Mapping[str, str]] | None = None) -> dict:
        """Core loop; writes an agent_job row (done / failed) around it."""
        job_id = self._store.start_agent_job(trigger)
        try:
            result, transcript = self._run_loop(user_text, trigger=trigger, context=context, history=history)
        except BaseException as exc:  # noqa: BLE001 - job must be closed as failed
            try:
                self._store.finish_agent_job(job_id, "failed", f"{type(exc).__name__}: {exc}", "")
            except Exception:  # noqa: BLE001 - never mask the original error
                log.exception("failed to close agent job %s", job_id)
            raise
        summary = result["summary"]
        self._store.finish_agent_job(job_id, "done", summary, json.dumps(transcript, ensure_ascii=False))
        result["job_id"] = job_id
        return result

    def handle_miss(self, user_text: str, *, history: Sequence[Mapping[str, str]] | None = None) -> dict:
        return self.run(user_text, trigger="miss", history=history)

    def organize(self, trigger: str = "idle") -> dict:
        return self.run("", trigger=trigger)

    def extract_implicit_facts(self, turns: Sequence[Mapping[str, Any]] | None) -> dict:
        """0052：idle 隐式事实提取——扫描「上次整理之后到现在」的对话，把用户
        没明确要求记住、但值得长期记住的信息（喜好/习惯/饮食禁忌/个人信息/约定）
        由模型用 remember 写进记忆。``turns`` 是 ``[{"role", "content"}, ...]``
        （时间正序，来自 memory_store 的 conversation 表）。

        返回 ``{"created": n, "summary": str, "steps": n}``（created = 本次新建的
        记忆条数，按 changes 里的 remember/create_memory 计）。绝不抛：空对话
        不调模型直接返回 0；任何异常返回 ``{"created": 0, "error": "..."}``，
        由调用方决定是否推进水位线。"""
        try:
            lines: list[str] = []
            for turn in turns or []:
                if not isinstance(turn, Mapping):
                    continue
                role = turn.get("role")
                content = turn.get("content")
                if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                    lines.append(f"{role}: {content.strip()}")
            if not lines:
                return {"created": 0, "summary": "没有可扫描的对话", "steps": 0}
            user_content = (
                "下面是你上次整理之后到现在的全部对话：\n\n"
                + "\n".join(lines)
                + "\n\n请按系统提示做隐式记忆提取，最后用 finish 汇总。"
            )
            result = self.run(user_content, trigger="implicit_scan")
            changes = result.get("changes") if isinstance(result, dict) else None
            created = sum(
                1 for change in changes or []
                if isinstance(change, Mapping) and change.get("op") in ("remember", "create_memory")
            )
            summary = str(result.get("summary") or "") if isinstance(result, dict) else ""
            try:
                steps = max(0, int(result.get("steps") or 0)) if isinstance(result, dict) else 0
            except (TypeError, ValueError):
                steps = 0
            return {"created": created, "summary": summary, "steps": steps}
        except Exception as exc:  # noqa: BLE001 - 隐式提取绝不把异常抛给 idle
            log.exception("implicit fact extraction failed")
            return {"created": 0, "error": f"{type(exc).__name__}: {exc}"}

    # --- loop ----------------------------------------------------------------

    def _system_prompt(self, trigger: str) -> str:
        return AGENT_SYSTEM_PROMPT + TRIGGER_INSTRUCTIONS.get(trigger, "")

    def _build_user_content(self, user_text: str, trigger: str, context: Mapping[str, Any] | None) -> str:
        context = context or {}
        if trigger in ("idle", "manual"):
            return "请开始整理记忆库，用工具实际修改，并用 finish 汇总你做的每一处修改。"
        if trigger == "implicit_scan":
            # 0052：user_text 已由 extract_implicit_facts 拼好（对话原文 + 指令），原样下发
            return user_text
        return f"用户说：{user_text}"

    def _ensure_client(self) -> Any:
        if self._client is None:
            cfg = load_agent_config(self._config)
            factory = self._client_factory or AgentLLMClient
            self._client = factory(
                base_url=cfg["base_url"],
                api_key=cfg["api_key"],
                model=cfg["model"],
                temperature=cfg["temperature"],
                thinking="enabled",  # 硬约束：agent 必须 thinking on（与普通回复相反）
                timeout=cfg["timeout"],
                max_tokens=cfg["max_tokens"],
            )
        return self._client

    def _run_loop(self, user_text: str, *, trigger: str, context: Mapping[str, Any] | None,
                  history: Sequence[Mapping[str, str]] | None) -> tuple[dict, list[dict]]:
        messages: list[dict] = [{"role": "system", "content": self._system_prompt(trigger)}]
        for role, content in _history_turns(history):
            messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": self._build_user_content(user_text, trigger, context)})
        client = self._ensure_client()

        steps = 0
        finished = False
        finish_summary = ""
        finish_reply = ""
        last_content = ""
        action: dict | None = None
        expression: dict | None = None
        memory_id: int | None = None
        memory_created = False  # 0020 (R1)：本次循环 create_memory 是否成功
        index_path: str | None = None
        changes: list[dict] = []
        tool_failures = 0  # 0018：统计返回 error 的工具调用，organize 收尾写进 summary
        steps_exhausted = False
        while not finished:
            if steps >= self._max_steps:
                steps_exhausted = True
                break
            steps += 1
            response = client.complete(messages, tools=AGENT_TOOLS)
            tool_calls = response.get("tool_calls") or []
            content = response.get("content")
            if isinstance(content, str) and content.strip():
                last_content = content.strip()
            if not tool_calls:
                messages.append({"role": "assistant", "content": content or ""})
                break  # 没有 tool_calls：用 content 收尾
            messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
            for call in tool_calls:
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                result_str = self._execute_tool(name, fn.get("arguments") or "")
                messages.append({"role": "tool", "tool_call_id": str(call.get("id") or ""), "content": result_str})
                try:
                    parsed = json.loads(result_str)
                except json.JSONDecodeError:
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}
                if parsed.get("error"):
                    tool_failures += 1
                if name == "finish":
                    finished = True
                    finish_summary = _clean_str(parsed.get("summary"))
                    finish_reply = _clean_str(parsed.get("reply_text"))
                elif parsed.get("ok") is True:
                    if name in ("create_memory", "remember"):
                        memory_id = parsed.get("memory_id")
                        memory_created = True
                        changes.append({"op": name, "target": f"memory:{memory_id}"})
                        if isinstance(parsed.get("expression"), dict):
                            expression = parsed["expression"]
                    elif name == "create_index_node":
                        index_path = parsed.get("path")
                        changes.append({"op": name, "target": f"{index_path}"})
                    elif name == "update_index_node":
                        node = parsed.get("node") or {}
                        changes.append({"op": name, "target": f"{node.get('path')}"})
                    elif name == "update_memory":
                        memory = parsed.get("memory") or {}
                        changes.append({"op": name, "target": f"memory:{memory.get('id')}"})
                        if isinstance(memory.get("expression"), dict):
                            expression = memory["expression"]
                    elif name == "delete_memory":
                        changes.append({"op": name, "target": f"memory:{parsed.get('deleted')}"})
                    elif name == "merge_memories":
                        changes.append({
                            "op": name,
                            "target": f"memory:{parsed.get('kept')}<-{parsed.get('merged')}",
                        })
                    elif name == "build_action":
                        action = parsed.get("action")
                    elif name == "build_expression":
                        expression = parsed.get("expression")

        summary = finish_summary or last_content or ("达到最大步数上限，提前收尾" if steps_exhausted else "")
        # 0018：organize 收尾不许静默——工具失败次数必须出现在 summary 里。
        if trigger in ("idle", "manual") and tool_failures:
            note = f"本次 {tool_failures} 次工具调用失败"
            summary = f"{summary}（{note}）" if summary else note
        # 0016 bug 修复：reply_text 只能来自 finish 的 reply_text，或收尾那条 content 消息。
        # 绝不拿 summary —— 那是「我做了什么」的元叙述，念给用户听会变成
        # “用户只是打招呼，判定不值得建新记忆，直接简短回复即可”这种怪话。
        reply_text = finish_reply or _clean_text(last_content) or DEFAULT_MISS_REPLY
        result = {
            "reply_text": reply_text,
            "action": action,
            "expression": expression,
            "memory_id": memory_id,
            "memory_created": memory_created,  # 0020 (R1)：是否真的写了记忆（agent 自决的显式回传）
            "index_path": index_path,
            "summary": summary,
            "steps": steps,
            "steps_exhausted": steps_exhausted,
            "changes": changes,
            "tool_failures": tool_failures,
        }
        return result, messages

    # --- tool execution ------------------------------------------------------

    def _execute_tool(self, name: str, arguments_json: str) -> str:
        """Run one tool; EVERY outcome (including errors) comes back as a JSON
        string for the model — the loop itself must never crash."""
        try:
            args = json.loads(arguments_json) if arguments_json else {}
        except json.JSONDecodeError:
            return json.dumps({"error": "invalid JSON arguments"}, ensure_ascii=False, separators=(",", ":"))
        if not isinstance(args, dict):
            args = {}
        handler = self._handlers.get(name)
        if handler is None:
            return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False, separators=(",", ":"))
        try:
            result = handler(args)
        except Exception as exc:  # noqa: BLE001 - reported to the model, not raised
            log.warning("agent tool %s failed: %s: %s", name, type(exc).__name__, exc)
            result = {"error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    # --- tool implementations -----------------------------------------------

    def _tool_list_index_tree(self, args: dict) -> dict:
        # 0018：不给合成根——store.tree() 的 path="" 虚拟节点曾被模型当成真实节点
        # 去 update（日志每轮刷 "index path must be a non-empty string" / "'root'"）。
        # 只返回真实节点列表，每个 path 都可直接用于 get/update。
        tree = self._store.tree()
        return {"ok": True, "roots": tree["children"], "memory_count": tree["memory_count"]}

    def _tool_search_memory(self, args: dict) -> dict:
        query = _clean_str(args.get("query"))
        if not query:
            return {"error": "query must be a non-empty string"}
        try:
            limit = int(args.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        return {"ok": True, "memories": self._store.search_memories(query, limit=max(1, limit))}

    def _tool_find_similar_memories(self, args: dict) -> dict:
        text = _clean_str(args.get("text"))
        if not text:
            return {"error": "text is required"}
        index_path = _clean_str(args.get("index_path")) or None
        try:
            threshold = float(args.get("threshold") or 0.75)
        except (TypeError, ValueError):
            threshold = 0.75
        try:
            candidates = self._store.find_similar_memories(
                text, index_path=index_path, threshold=threshold
            )
        except ValueError as exc:
            return {"error": str(exc)}
        return {"ok": True, "query": text, "threshold": threshold, "candidates": candidates}

    def _tool_merge_memories(self, args: dict) -> dict:
        # 非法 id：store 抛 ValueError → 回错误字符串不抛，循环继续
        try:
            result = self._store.merge_memories(args.get("keep_id"), args.get("merge_ids"))
        except ValueError as exc:
            return {"error": str(exc)}
        return {"ok": True, **result}

    def _tool_remember(self, args: dict) -> dict:
        """0031：复合工具——一步完成「确保索引节点存在 + 写入记忆」。

        description 覆盖规则：节点已存在时**不覆盖**已有非空 description（保持路由
        稳定）；原描述为空时才用本次传入的描述补上（0028：空描述破坏路由）。
        任一步失败回错误字符串（不抛）。"""
        index_path = _clean_str(args.get("index_path"))
        title = _clean_str(args.get("title"))
        if not index_path or not title:
            return {"error": "index_path and title are required"}
        node = self._store.get_index(index_path)
        if node is None:
            label = _clean_str(args.get("label"))
            description = str(args.get("description") or "")
            if not label or not description.strip():
                return {"error": "label and description are required when the index node does not exist"}
            created = self._tool_create_index_node(
                {"path": index_path, "label": label, "description": description}
            )
            if created.get("error"):
                return created
        elif not str(node.get("description") or "").strip() and _clean_str(args.get("description")):
            self._store.update_index(index_path, description=_clean_str(args.get("description")))
        result = self._tool_create_memory(args)
        if result.get("error"):
            return result
        return {
            "ok": True,
            "memory_id": result.get("memory_id"),
            "path": index_path,
            "expression": result.get("expression"),
        }

    def _tool_get_index_node(self, args: dict) -> dict:
        path = _clean_str(args.get("path"))
        node = self._store.get_index(path) if path else None
        if node is None:
            return {"error": f"index node not found: {path or '（空）'}"}
        return {"ok": True, "node": node}

    def _tool_create_index_node(self, args: dict) -> dict:
        path = _clean_str(args.get("path"))
        label = _clean_str(args.get("label"))
        description = str(args.get("description") or "")
        if not path or not label:
            return {"error": "path and label are required"}
        if not description.strip():
            # 0028：空描述会让该节点在路由竞争中必败——回错误字符串让模型补一句描述
            return {"error": "description is required: 每个索引节点都必须给出非空 description，"
                             "否则路由会失败；请补一句中文描述后重试"}
        node_path = memory_store.normalize_path(path)
        derived_parent = node_path.rsplit("/", 1)[0] if "/" in node_path else None
        parent_arg = _clean_str(args.get("parent_path"))
        if parent_arg and memory_store.normalize_path(parent_arg) != (derived_parent or ""):
            return {"error": f"parent_path mismatch: path {node_path!r} derives parent {derived_parent!r}"}
        # MISS 流程常新建整棵子树：缺失的父层自动补建（label=段名，描述留空待整理）。
        if derived_parent and self._store.get_index(derived_parent) is None:
            segments = derived_parent.split("/")
            for i in range(1, len(segments) + 1):
                ancestor = "/".join(segments[:i])
                if self._store.get_index(ancestor) is None:
                    self._store.create_index(ancestor, segments[i - 1], "")
        created = self._store.create_index(node_path, label, description)
        return {"ok": True, "path": created}

    def _tool_update_index_node(self, args: dict) -> dict:
        path = _clean_str(args.get("path"))
        if not path:
            return {"error": "path is required"}
        patch = {key: str(args[key]) for key in ("label", "description") if args.get(key) is not None}
        if not patch:
            return {"error": "nothing to update (label/description)"}
        if "description" in patch and not patch["description"].strip():
            # 0028：不允许把 description 更新成空字符串（路由会失败）
            return {"error": "description cannot be empty: 把 description 更新为空会让路由失败，请给出新的描述"}
        node = self._store.update_index(path, **patch)
        return {"ok": True, "node": node}

    def _resolve_action_arg(self, value: Any) -> tuple[dict | None, str | None]:
        """0032：把模型给的 action 参数归一化成完整 ActionSpec（create_memory /
        update_memory / remember 共用，避免再次漂移）。

        支持：None → None；完整 spec（dict，校验通过原样返回）；内置动作名（str，
        查 action_model.builtin_actions()）；{"name": "wave"} 名字简写（用内置动作
        补全成完整 spec）。解析失败返回 (None, 错误字符串)——错误里列出可用内置
        动作名方便模型纠正；不抛。"""
        if value is None:
            return None, None
        builtins = action_model.builtin_actions()
        known = "；可用内置动作：" + "、".join(sorted(builtins))
        if isinstance(value, str):
            name = value.strip()
            if name in builtins:
                return copy.deepcopy(builtins[name]), None
            # 0039c：模型也会把 build_action 刚返回的对象**序列化成 JSON 字符串**再传进来
            # （实测 transcript：unknown action name: {"name": "forward"}），白费一步。
            # 与 expression 侧对称处理：先尝试按 JSON 解析，成功就递归走 dict 分支。
            if name.startswith("{"):
                parsed: Any = None
                try:
                    parsed = json.loads(name)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    return self._resolve_action_arg(parsed)
            return None, f"unknown action name: {name}{known}；也可以传完整 ActionSpec"
        if isinstance(value, dict):
            if action_model.validate_action(value) == []:
                return copy.deepcopy(value), None
            name = str(value.get("name") or "").strip()
            if name in builtins:
                merged = copy.deepcopy(builtins[name])
                merged.update(value)  # 名字简写：内置动作补全，模型给的键覆盖
                if action_model.validate_action(merged) == []:
                    return merged, None
            return None, f"invalid action spec: {'; '.join(action_model.validate_action(value))}{known}"
        return None, f"action must be a builtin name string or an ActionSpec object, got {type(value).__name__}"

    def _resolve_expression_arg(self, value: Any) -> tuple[dict | None, dict | None]:
        """0039c：把模型给的 expression 参数归一化成完整表情 spec（create_memory /
        update_memory / remember 共用，与 _resolve_action_arg 对称）。

        支持：None → None；完整 spec（dict，校验通过原样返回）；内置表情名（str）；
        **JSON 文本形式的 spec** —— 实测模型常把 build_expression 刚返回的对象
        **序列化成字符串**再传进来，旧实现当成"表情名"去查库，于是报
        ``unknown expression name: {"name": "happy", ...}`` 白费一步（拖慢 agent、
        有时还会因为步数用尽而丢掉动作）。解析失败返回 (None, 错误字符串)，
        错误以**结构化 payload** 返回（``{"error": ..., "validation_errors": [...]}``），
        调用方直接 ``return`` 即可，与原实现的响应形状保持一致。"""
        if value is None:
            return None, None
        known = "；可用内置表情：" + "、".join(sorted(expression_model.BUILTIN_LIBRARY))
        if isinstance(value, dict):
            errors = expression_model.validate_expression(value)
            if errors:
                return None, {"error": "invalid expression spec", "validation_errors": errors}
            return copy.deepcopy(value), None
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("{"):
                parsed: Any = None
                try:
                    parsed = json.loads(text)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    errors = expression_model.validate_expression(parsed)
                    if errors:
                        return None, {"error": "invalid expression spec", "validation_errors": errors}
                    return parsed, None
            if text in expression_model.BUILTIN_LIBRARY:
                return expression_model.resolve_expression(text), None
            return None, {
                "error": f"unknown expression name: {text}{known}",
                "known": sorted(expression_model.BUILTIN_LIBRARY),
            }
        return None, {
            "error": (
                f"expression must be a builtin name string or a spec object, got {type(value).__name__}"
            )
        }

    def _tool_create_memory(self, args: dict) -> dict:
        index_path = _clean_str(args.get("index_path"))
        title = _clean_str(args.get("title"))
        if not index_path or not title:
            return {"error": "index_path and title are required"}
        action, action_error = self._resolve_action_arg(args.get("action"))
        if action_error:
            return {"error": action_error}
        expression, expression_error = self._resolve_expression_arg(args.get("expression"))
        if expression_error:
            return expression_error
        memory_id = self._store.create_memory(
            index_path,
            title,
            reply_text=str(args.get("reply_text") or ""),
            keywords=str(args.get("keywords") or ""),
            action=action,
            need_agent=bool(args.get("need_agent") or 0),
            notes=str(args.get("notes") or ""),
            expression=expression,
        )
        return {"ok": True, "memory_id": memory_id, "expression": expression}

    def _tool_update_memory(self, args: dict) -> dict:
        try:
            memory_id = int(args.get("memory_id"))
        except (TypeError, ValueError):
            return {"error": "memory_id must be an integer"}
        patch: dict[str, Any] = {}
        for key in ("title", "keywords", "reply_text", "notes"):
            if args.get(key) is not None:
                patch[key] = str(args[key])
        if "action" in args:
            action, action_error = self._resolve_action_arg(args["action"])
            if action_error:
                return {"error": action_error}
            patch["action"] = action
        if "expression" in args:
            if args["expression"] is None:
                patch["expression"] = None  # null＝清除表情
            else:
                resolved, expression_error = self._resolve_expression_arg(args["expression"])
                if expression_error:
                    return expression_error
                patch["expression"] = resolved
        if args.get("need_agent") is not None:
            patch["need_agent"] = bool(args["need_agent"])
        if not patch:
            return {"error": "no updatable fields provided"}
        memory = self._store.update_memory(memory_id, **patch)
        return {"ok": True, "memory": memory}

    def _tool_delete_memory(self, args: dict) -> dict:
        try:
            memory_id = int(args.get("memory_id"))
        except (TypeError, ValueError):
            return {"error": "memory_id must be an integer"}
        self._store.delete_memory(memory_id)
        return {"ok": True, "deleted": memory_id}

    def _tool_build_action(self, args: dict) -> dict:
        description = _clean_str(args.get("description"))
        name_hint = args.get("name_hint")
        override = args.get("spec")
        base = self._pick_builtin(description, name_hint)
        if isinstance(override, dict):
            # 0039c：spec 过去是**整体替换** base，模型给一个不完整的 spec（例如只写了
            # keyframes、没写 duration_ms）就直接报 invalid action spec，白费一步，
            # 步数用尽时还会丢掉动作（实测 transcript 里就是这样）。
            # 改为**在 base 之上合并**：模型明确给的键覆盖 base，缺的键由 base 补全，
            # 与 _resolve_action_arg 处理 {"name": "wave"} 简写的方式保持一致。
            spec = copy.deepcopy(base)
            spec.update({k: v for k, v in override.items()})
            if not _clean_str(spec.get("name")):
                hint = name_hint if isinstance(name_hint, str) and name_hint.strip() else base["name"]
                spec["name"] = hint.strip()
            if not _clean_str(spec.get("label")) and description:
                spec["label"] = description
        else:
            spec = copy.deepcopy(base)
            if isinstance(name_hint, str) and name_hint.strip():
                spec["name"] = name_hint.strip()
            if description:
                spec["label"] = description
        errors = action_model.validate_action(spec)
        if errors:
            # 不抛：把校验错误回给模型，让它重试。
            return {"error": "invalid action spec", "validation_errors": errors}
        return {"ok": True, "action": spec}

    def _pick_builtin(self, description: str, name_hint: Any) -> dict:
        builtins = action_model.builtin_actions()
        hint = name_hint.strip() if isinstance(name_hint, str) else ""
        if hint and hint in builtins:
            return builtins[hint]
        best_name = ""
        best_score = -1
        for name, spec in builtins.items():
            haystack = name + _clean_str(spec.get("label"))
            score = sum(1 for ch in set(description) if ch in haystack)
            if score > best_score:
                best_score = score
                best_name = name
        return builtins[best_name or "standby"]

    def _tool_build_expression(self, args: dict) -> dict:
        description = _clean_str(args.get("description"))
        name_hint = args.get("name_hint")
        overrides = args.get("overrides")
        spec = self._pick_expression(description, name_hint)
        if isinstance(overrides, dict):
            for section in ("eyes", "mouth", "animation"):
                if isinstance(overrides.get(section), dict):
                    merged = dict(spec.get(section) or {})
                    merged.update(overrides[section])
                    spec[section] = merged
            for key in ("color", "ttl_ms"):
                if key in overrides:
                    spec[key] = overrides[key]
        errors = expression_model.validate_expression(spec)
        if errors:
            # 不抛：把校验错误回给模型，让它重试。
            return {"error": "invalid expression spec", "validation_errors": errors}
        return {"ok": True, "expression": spec}

    def _pick_expression(self, description: str, name_hint: Any) -> dict:
        lib = expression_model.builtin_expressions()
        hint = name_hint.strip() if isinstance(name_hint, str) else ""
        if hint and hint in lib:
            return lib[hint]
        best_name = ""
        best_score = -1
        for name, spec in lib.items():
            haystack = name + _clean_str(spec.get("label"))
            score = sum(1 for ch in set(description) if ch in haystack)
            if score > best_score:
                best_score = score
                best_name = name
        return lib[best_name or "neutral"]

    def _tool_finish(self, args: dict) -> dict:
        return {
            "ok": True,
            "reply_text": _clean_str(args.get("reply_text")),
            "summary": _clean_str(args.get("summary")),
        }
