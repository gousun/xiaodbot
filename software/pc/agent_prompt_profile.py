"""Compact, description-only variants of the agent's legacy prompt material."""

from __future__ import annotations

import copy
from typing import Any


SHORT_KEYWORDS_GUIDE = (
    "keywords 用英文逗号分隔写 5~8 个，包含用户原话、核心动词短语、同义说法和口语变体；"
    "必须包含 2~4 字短核心词；每个 keyword 长度 ≥ 2，不要写标点或整句长句（如转个圈→转圈、往前走→前进）。"
)


# Values replace descriptions only. The shape, ordering and execution surface stay legacy-identical.
TOOL_DESCRIPTIONS = {
    "remember": "确保索引节点存在并写入记忆；MISS 优先使用。已有节点的 description 不覆盖，只有为空时补充；新节点的 label/description 必填。仅动作或用户明确要求记住时写入，不记录闲聊/回复原文。action 支持内置名、{\"name\":\"wave\"} 简写或 ActionSpec。description 写明区别并给出 2~4 个用户说法例子。",
    "create_memory": "向已有索引写记忆。只有两类情况才建记忆：本轮产生了动作，或用户明确要求记住某条信息；闲聊不建，也不要把回复原文写进记忆。",
    "update_memory": "更新指定记忆字段。",
    "build_action": "生成动作。name_hint 可选内置动作；spec 可为完整 ActionSpec 或仅含内置 name 的简写。规范字段为 keyframes 与 t（毫秒），不支持 frames/time；自定义帧按原样校验，不被内置帧覆盖。缺失或非法值会返回错误供修正。关节仅六个允许字段、履带仅 linear/turn，范围由 schema 校验。",
    "finish": "结束本轮并提交回复与内部总结。动作无法执行时可设 decline_action=true 并填写 decline_reason；不得借此绕过仍可安全执行的请求。",
}

PROPERTY_DESCRIPTIONS = {
    "remember": {
        "keywords": "逗号分隔 5~8 个词，含用户原话、核心、同义和口语说法；含 2~4 字短核心词；每词至少 2 字，不写标点或整句。",
        "action": "内置动作名、{\"name\":\"wave\"} 简写或完整 ActionSpec；可省略。",
    },
    "create_memory": {
        "keywords": "逗号分隔 5~8 个词，含用户原话、核心、同义和口语说法；含 2~4 字短核心词；每词至少 2 字，不写标点或整句。",
        "action": "ActionSpec，可省略。",
    },
    "update_memory": {
        "keywords": "逗号分隔 5~8 个词，含用户原话、核心、同义和口语说法；含 2~4 字短核心词；每词至少 2 字，不写标点或整句。",
    },
    "finish": {
        "decline_action": "仅动作确实无法执行时设 true；不能绕过仍可安全执行的请求。",
        "decline_reason": "decline_action=true 时必填，说明硬件限制及未执行原因。",
    },
}


def compact_tools(legacy_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return an isolated deep copy with only selected description values changed."""
    tools = copy.deepcopy(legacy_tools)
    for tool in tools:
        function = tool.get("function", {})
        name = function.get("name")
        if name in TOOL_DESCRIPTIONS:
            function["description"] = TOOL_DESCRIPTIONS[name]
        overrides = PROPERTY_DESCRIPTIONS.get(name, {})
        properties = function.get("parameters", {}).get("properties", {})
        for key, description in overrides.items():
            if key in properties:
                properties[key]["description"] = description
    return tools
