"""Deterministic helpers for conversational rules and TTS mode selection."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence


_SINGING_ACTION = re.compile(r"(?:唱|哼)")
_NEGATED = re.compile(
    r"(?:别|不要|不许|停止|停下|别再|不要再|拒绝|不想|不用|(?<!能)不能|不会|不可以)"
    r"(?:再|给我|听你|听|让你|你)?(?:唱|哼)"
)
_QUOTED = re.compile(r"[“‘\"「『](.*?)[”’\"」』]")
_NON_REQUEST = re.compile(
    r"(?:教我|教你|教他|学唱|怎么唱|如何唱|唱歌是什么|什么是唱歌|"
    r"唱歌的意思|唱歌是什么意思|他说|她说|他们说|有人说|提到|讨论|介绍)"
)
_CAPABILITY_QUESTION = re.compile(
    r"(?:你)?(?:会不会|会|能不能|能|可以不可以|可以)唱"
    r"(?:歌|一首歌|首歌)?(?:吗|么|呢)?[?？]*$"
)
_DIRECT_REQUEST = re.compile(r"(?:给我|为我|替我|帮我|想听(?:你)?|想让你|请你|请|来)?(?:唱|哼)")
_BARE_COMMAND = re.compile(
    r"(?:再唱(?:一下|一段|几句)|唱(?:歌(?:一下)?|一下|一段|一首歌|首歌|个歌|几句)|哼(?:一下|一段|几句))"
)
_QUESTION_OR_INFO = re.compile(r"(?:是什么|什么是|什么意思|怎么|如何|为什么|[吗么呢?？])")
_HARDWARE_QUESTION_CUE = re.compile(r"(?:能不能|可不可以|会不会|能否|可否|是否|有没有|能|可以|会|支持)")
_HARDWARE_QUESTION_FORM = re.compile(r"(?:吗|么|呢|[?？]|什么)\s*$")
_USER_OR_OTHER_PERSON = re.compile(r"(?:我|我的|我家|用户|主人|朋友|他|她|他们|她们)")
_HEAD_HARDWARE = re.compile(r"(?:你的头|你头|头部|(?:小a|小A|小d|小D|小第|小弟).{0,4}头|头能|头可以|头会|头支持|头能不能|左右转头|左右转动头部)")
_HEAD_AXES = re.compile(r"(?:左右|左转|右转|转头|转动|摇头|俯仰|上下|抬头|低头)")
_SCREEN_HARDWARE = re.compile(r"(?:圆屏|屏幕|屏上|显示屏)")
_SCREEN_DISPLAY = re.compile(r"(?:显示|眨眼|表情|眼睛|调试信息|屏幕.*能|圆屏.*能)")
_ACTION_COMMAND = re.compile(r"^(?:请|帮我|给我|现在|立刻|把|让你|先|然后).*(?:转头|抬头|低头|摇头|眨眼|打拍|挥手|伴舞)")
_MIXED_ACTION_REQUEST = re.compile(
    r"(?:帮我|给我|请你|转一下|抬一下|低一下|摇一下|现在转|马上转|立刻转).{0,8}(?:转头|转动|抬头|低头|摇头|左转|右转)|"
    r"(?:转头|转动|抬头|低头|摇头|左转|右转).{0,3}一下|"
    r"(?:挥手|举手|抬手|抬臂|点头|伴舞|前进|后退|移动|走两步)"
)


def answer_hardware_capability_question(text: str) -> str | None:
    """Return a canonical answer for narrow, explicit current-device questions.

    This is intended to run before legacy memory/keyword reply routing, where a
    stale stored answer could otherwise override current hardware specs. It
    deliberately excludes commands, personal facts, and incidental mentions.
    """
    if not isinstance(text, str):
        return None
    value = text.strip()
    if (not value or _ACTION_COMMAND.search(value) or _MIXED_ACTION_REQUEST.search(value)
            or _USER_OR_OTHER_PERSON.search(value)):
        return None
    question_form = bool(_HARDWARE_QUESTION_FORM.search(value))
    screen_status_question = bool(
        _SCREEN_HARDWARE.search(value)
        and re.search(r"(?:显示什么|屏上是什么|当前显示|现在显示)", value)
    )
    if not question_form or (not _HARDWARE_QUESTION_CUE.search(value) and not screen_status_question):
        return None
    if _HEAD_HARDWARE.search(value) and _HEAD_AXES.search(value):
        return "能，头部支持左右转动，也能上下俯仰。"
    if _SCREEN_HARDWARE.search(value) and _SCREEN_DISPLAY.search(value):
        if re.search(r"(?:能|可以|会|支持).{0,8}(?:眨眼|表情|随歌|打拍|伴舞)", value):
            return "圆屏当前显示调试信息，没有接入表情动画控制。"
        if re.search(r"(?:显示什么|屏上是什么|当前显示|现在显示)", value):
            return "圆屏当前显示调试信息。"
    return None


def answer_device_speech_capability_question(text: str) -> str | None:
    """Answer explicit questions about the robot's speaker and singing ability.

    These are factual capability answers, not requests to synthesize audio. A
    true singing request must continue through :func:`detect_singing_request`.
    """
    if not isinstance(text, str):
        return None
    value = text.strip()
    if not value or _QUOTED.sub("", value) != value:
        return None
    if _USER_OR_OTHER_PERSON.search(value):
        return None
    no_mouth_question = bool(
        re.search(r"(?:没(?:有)?嘴|没有嘴).{0,10}(?:怎么|如何).{0,8}(?:说话|发声|讲话)", value)
        or re.search(r"(?:怎么|如何).{0,8}(?:说话|发声|讲话).{0,10}(?:没(?:有)?嘴|没有嘴)", value)
    )
    if no_mouth_question:
        return "我通过扬声器说话。"
    if _CAPABILITY_QUESTION.fullmatch(value):
        return "可以，我能通过扬声器唱歌。"
    return None


def detect_singing_request(text: str, history: Sequence[Mapping[str, str]] | None = None) -> bool:
    """Return True only for a direct singing request or an explicit continuation.

    Bare commands (``唱歌``, ``唱一下``, ``唱一段``) and direct forms such as
    ``给我唱歌`` are accepted. Capability/information questions, teaching asks,
    incidental or quoted mentions, and negations remain ordinary speech.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    source = _QUOTED.sub(" ", text).strip()
    if _NEGATED.search(source) or _NON_REQUEST.search(source):
        return False
    explicit_request = re.search(r"(?:给我|为我|替我|帮我|想听|想让你|请你|请)", source)
    if _CAPABILITY_QUESTION.search(source) and not explicit_request:
        return False
    # Elliptical follow-up is accepted only when the immediately preceding user
    # turn explicitly requested singing.
    if re.search(r"(?:再来(?:一个|一段|一首)?|继续|再来点|还要)", source):
        for turn in reversed(history or ()):
            if not isinstance(turn, Mapping) or turn.get("role") != "user":
                continue
            prior = turn.get("content")
            if isinstance(prior, str) and prior.strip() == text.strip():
                # The pipeline history can already contain the current turn.
                continue
            if isinstance(prior, str) and detect_singing_request(prior):
                return True
            break
    if not _SINGING_ACTION.search(source):
        return False
    compact = re.sub(r"[\s，。！？!?、~～]+$", "", source)
    compact = re.sub(r"(?:吧|好吗|好不好|给我听)$", "", compact)
    if _BARE_COMMAND.fullmatch(compact):
        return True
    if explicit_request and _DIRECT_REQUEST.search(source):
        # A request can be phrased as a question ("请唱一段好吗"), but an
        # information request ("教我唱歌") was filtered above.
        return not _QUESTION_OR_INFO.search(source) or bool(re.search(r"(?:好吗|好不好|[?？])$", source))
    return False


SPEECH_OUTPUT_RULES = (
    "普通语音回答长度按问题和内容需要决定：简单问题直接简答；用户想详细了解时给足相关信息，不设固定字数上限，也不要为了变长而重复。"
    "复杂内容先给核心，再围绕重点自然承接成可听完的完整小段；避免无边界扩写，也不要机械地每次反问或拆成多轮续讲。"
    "按语意分成清楚的句子和段落，每句表达一个主要意思；在自然停顿处使用逗号、分号和句号。普通回答使用自然口语纯文本，不要用 Markdown、分句编号、JSON、SSML 或控制标签。"
    "用户本轮明确指定的回答长短和格式优先。本规则只覆盖旧人格或配置中遗留的固定短答、固定字数或短句要求；身份、称呼和用户偏好仍按人格与记忆保持。"
)


CONVERSATION_CAPABILITY_RULES = (
    "日常口味和审美问题，直接聊具体风味、质感或审美角度并给自然观点；不必先解释没嘴、没法品尝或自我介绍。"
    "只有用户明确问你是否亲自吃过或经历过时，才说明没有真实经历；不要编造亲历。闲聊顺着话题给有内容的回答，少反问和机械自介。"
    "圆屏外观不妨碍你通过扬声器说话或唱歌；谈到唱歌时自然回应，不自我弱化没嘴，也不主动献唱。只有用户明确要求时才唱一小段原创歌词。控制标记只用于合成音频，不要念给用户。"
    + SPEECH_OUTPUT_RULES
)
