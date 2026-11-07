"""Low-latency social gestures selected from the current reply.

This module only chooses among existing joint-only actions.  It never adds
track movement and intentionally leaves uncertain/follow-up replies still.
"""
from __future__ import annotations

import copy
import re
from typing import Any

import action_model
import action_policy


_GREETINGS = re.compile(r"你好|您好|嗨|早上好|晚上好|欢迎|再见|拜拜|hello|hi\b", re.I)
_CELEBRATION = re.compile(r"恭喜|成功|完成了|太好了|好消息|真棒|庆祝|开心|高兴|喜悦")
_NEGATIVE_REPLY = re.compile(r"不对|不是|不行|不能|不可以|没有|没找到|无法|暂时做不到|抱歉.{0,8}(?:不能|无法|没法)")
_FOLLOW_UP = re.compile(r"[？?]|你觉得呢|你想要|要不要|方便说|请问")
_OPERATIONAL = re.compile(r"急停|紧急停止|取消动作|停止动作|ota|升级固件|刷机|手动控制", re.I)


def select_social_action(user_text: str, reply_text: str) -> dict[str, Any] | None:
    """Choose a brief gesture from the assistant's stance, with a nod default.

    Text from the reply takes precedence over sentiment words in user facts:
    for example, a reply acknowledging a dislike still gets a polite nod.
    """
    user = str(user_text or "").strip()
    reply = str(reply_text or "").strip()
    if not user or not reply or _OPERATIONAL.search(user):
        return None
    if action_policy.is_stop_request(user):
        return None

    # The assistant's present position chooses the sign of the gesture.  This
    # does not treat an ordinary "不喜欢" in the user's statement as a stop.
    if _NEGATIVE_REPLY.search(reply):
        name = "shake_head"
    elif _GREETINGS.search(user) or _GREETINGS.search(reply):
        name = "wave"
    elif _CELEBRATION.search(reply) or _CELEBRATION.search(user):
        name = "happy"
    elif re.search(r"让我想想|我思考一下|我查一下|我确认一下", reply):
        name = "head_left"
    elif _FOLLOW_UP.search(reply):
        return None
    else:
        # A short nod is the default conversational acknowledgement and works
        # for ordinary answers without requiring an explicit gesture verb.
        name = "nod"

    spec = copy.deepcopy(action_model.builtin_actions()[name])
    spec["loop"] = False
    # The authorization layer applies the same bounded amplitude scaling to
    # generated and selected actions.
    for frame in spec.get("keyframes", []):
        joints = frame.get("joints", {})
        frame["tracks"] = {"linear": 0.0, "turn": 0.0}
    return spec
