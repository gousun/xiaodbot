"""Small, conservative parser for common robot action requests.

This is deliberately a finite command grammar, not a general Chinese NLU.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Literal

import action_policy

IntentStatus = Literal["no_action", "unsupported", "ambiguous", "planning", "ready"]


@dataclass(frozen=True)
class IntentClause:
    kind: str
    direction: str | None = None
    body_part: str | None = None
    speed: str | None = None
    duration_ms: int | None = None
    relation: str = "sequential"


@dataclass(frozen=True)
class ActionIntent:
    status: IntentStatus
    raw_text: str
    clauses: tuple[IntentClause, ...] = ()
    components: tuple[IntentClause, ...] = ()
    clarification: str | None = None
    rejection_reason: str | None = None
    expression: str | None = None
    stop: bool = False


_SPLIT_SEQUENTIAL = re.compile(r"然后|接着|再|之后|随后")
_BARE_AND = r"(?<!合)并(?!不|非)"
_SPLIT_PARALLEL = re.compile(rf"同时|一边|并且|{_BARE_AND}|和")
_MOTION = (
    ("forward", ("前进", "往前走", "向前走", "往前", "向前", "前行", "朝前走")),
    ("backward", ("后退", "往后", "向后", "往后走", "向后走", "往回走", "向回走", "倒车")),
    ("left", ("左转", "左拐", "向左转", "往左转", "向左边拐", "往左边拐", "朝左边拐", "朝左拐")),
    ("right", ("右转", "右拐", "向右转", "往右转", "向右边拐", "往右边拐", "朝右边拐", "朝右拐")),
)


def _modifiers(text: str) -> tuple[str | None, int | None]:
    speed = "slow" if re.search(r"慢慢|慢一点|慢速|缓慢", text) else None
    if re.search(r"快速|快一点|快点|迅速", text):
        speed = "fast"
    duration = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(毫秒|秒|分钟)", text)
    if m:
        n = float(m.group(1))
        duration = int(n * {"毫秒": 1, "秒": 1000, "分钟": 60000}[m.group(2)])
        if duration <= 0 or duration > 30_000:
            return "unsupported", None
    return speed, duration


_HAPPY_EXPRESSION = re.compile(
    r"(?:装作|假装|表现得|看起来|表达得?)(?:特别|非常|很|有点|十分|格外|真)?(?:高兴|开心)(?:的样子)?"
)

def _parameter_error(text: str) -> str | None:
    duration_match = re.search(r"(\d+(?:\.\d+)?)\s*(毫秒|秒|分钟)", text)
    if duration_match:
        n = float(duration_match.group(1))
        duration = int(n * {"毫秒": 1, "秒": 1000, "分钟": 60000}[duration_match.group(2)])
        if duration <= 0 or duration > 30_000:
            return "请求时长超出模板范围（1–30000 毫秒）"
    if re.search(r"\d+(?:\.\d+)?\s*(?:度|厘米|公分|米|次|遍)", text) or re.search(
        r"(?:两|三|四|五|六|七|八|九|十)次", text
    ):
        return "角度、距离或重复次数参数暂不支持模板规划"
    return None


_ARM_RAISE_WITHOUT_SIDE = re.compile(
    r"^(?:(?:小a|小A|小d|小D|小第|小弟|机器人)[，,、\s]*)?(?:请|麻烦)?(?:先)?(?:你)?(?:把|将)?"
    r"(?:小)?(?:手|手臂|胳膊)(?:(?:稍微|轻轻(?:地)?|小小地|稍稍|高一点|高些|高点|举高点|一下|一小下)){0,2}"
    r"(?:举|抬)(?:起来|起|高|高一点|高些|高点|一下|一小下)?(?:小)?(?:手|手臂)?$|"
    r"^(?:(?:小a|小A|小d|小D|小第|小弟|机器人)[，,、\s]*)?(?:请|麻烦)?(?:先)?(?:你)?"
    r"(?:(?:稍微|稍稍|轻轻(?:地)?|缓慢(?:地)?|慢慢(?:地)?|小心(?:地)?))?"
    r"(?:抬|举)(?:起)?(?:(?:一下|一小下|高一点|高些|高点|小|小小地|稍微|轻轻(?:地)?|缓慢(?:地)?|慢慢(?:地)?)){0,2}"
    r"(?:小)?(?:手|手臂|胳膊)(?:起来|高一点|高些|高点)?$"
)
def _command_text(text: str) -> str:
    """Keep imperative fragments while dropping leading addressee framing."""
    parts = re.split(rf"(然后|接着|之后|随后|再|同时|一边|并且|{_BARE_AND}|和|[，,。；;])", text)
    commands = []
    for part in parts:
        if part in ("然后", "接着", "之后", "随后", "再", "同时", "一边", "并且", "并", "和", "，", ",", "。", "；", ";"):
            commands.append(part)
            continue
        value = part.strip()
        value = re.sub(r"^(?:(?:我想让你|我希望你|让你|请你|麻烦你|小a|小A|小d|小D|小第|小弟|机器人|你)[，,、\s]*)?(?:请|麻烦)?(?:先)?", "", value, flags=re.I)
        commands.append(value.strip())
    return "".join(commands)


def _has_ambiguous_arm_raise(raw: str) -> bool:
    affirmative = action_policy._affirmative_clauses(raw)
    if not affirmative:
        return False
    clauses = re.split(r"[，,。；;]|然后|接着|再|之后|随后", _command_text(affirmative))
    for part in clauses:
        normalized = part.strip().strip(" \t\r\n，,。；;！!")
        normalized = re.sub(r"(?:一下|吧|了)+$", "", normalized).strip()
        if normalized and _ARM_RAISE_WITHOUT_SIDE.fullmatch(normalized):
            return True
    return False


def _atom(clause: str, relation: str, *, expressive_actions_enabled: bool = False) -> IntentClause | None:
    t = clause.strip()
    t = re.sub(r"^(?:(?:我想让你|我希望你|让你|请你|麻烦你|小a|小A|小d|小D|小第|小弟|机器人|你)[，,、\s]*)?(?:请|麻烦)?(?:先)?", "", t, flags=re.I)
    speed, duration = _modifiers(t)
    if speed == "unsupported":
        return None
    if any(x in t for x in ("摇头", "摇摇头", "左右摇头")):
        return IntentClause("shake_head", body_part="head_yaw", speed=speed, duration_ms=duration, relation=relation)
    if any(x in t for x in ("点头", "点个头", "点点头")):
        return IntentClause("nod", body_part="head_lift", speed=speed, duration_ms=duration, relation=relation)
    if "低头" in t:
        return IntentClause("head_down", body_part="head_lift", speed=speed, duration_ms=duration, relation=relation)
    if any(x in t for x in ("抬头", "仰起脸")):
        return IntentClause("head_up", body_part="head_lift", speed=speed, duration_ms=duration, relation=relation)
    if re.search(r"(?:看向|望向|朝向|转头看向)(?:左|左边|左侧)|(?:向|往|朝)左(?:边|侧)?看", t):
        return IntentClause("look", direction="left", body_part="head_yaw", speed=speed, duration_ms=duration, relation=relation)
    if re.search(r"(?:看向|望向|朝向|转头看向)(?:右|右边|右侧)|(?:向|往|朝)右(?:边|侧)?看", t):
        return IntentClause("look", direction="right", body_part="head_yaw", speed=speed, duration_ms=duration, relation=relation)
    for direction, cues in _MOTION:
        if any(cue in t for cue in cues):
            return IntentClause("move" if direction in ("forward", "backward") else "turn",
                                direction=direction, speed=speed, duration_ms=duration, relation=relation)
    if re.search(r"(?:左手|左臂|左胳膊).*(?:抬|举)|(?:抬|举).*(?:左手|左臂|左胳膊)", t):
        return IntentClause("raise_arm", body_part="left_arm", speed=speed, duration_ms=duration, relation=relation)
    if re.search(r"(?:右手|右臂|右胳膊).*(?:抬|举)|(?:抬|举).*(?:右手|右臂|右胳膊)", t):
        return IntentClause("raise_arm", body_part="right_arm", speed=speed, duration_ms=duration, relation=relation)
    if re.search(r"(?:双手|双臂|两只手|两手).*(?:抬|举)|(?:抬|举).*(?:双手|双臂|两只手|两手)", t):
        return IntentClause("raise_arm", body_part="both_arms", speed=speed, duration_ms=duration, relation=relation)
    if expressive_actions_enabled and _ARM_RAISE_WITHOUT_SIDE.fullmatch(t.rstrip("吧了。！？!?")):
        # Under the opt-in motion-first mode, a vague raise gets a modest
        # single-arm gesture instead of stopping for a clarification.
        return IntentClause("raise_arm", body_part="right_arm", speed=speed,
                            duration_ms=duration, relation=relation)
    if any(x in t for x in ("挥手", "招手")):
        return IntentClause("wave", body_part="unspecified_arm", speed=speed, duration_ms=duration, relation=relation)
    # “举手/抬手/把手举起来” without a side must never imply both arms.
    if re.search(r"(?:举|抬)(?:起)?手|手(?:举|抬)起来", t):
        return None
    if _HAPPY_EXPRESSION.search(t):
        return IntentClause("expression_happy", speed=None, duration_ms=duration, relation=relation)
    return None


def parse_action_intent(text: str, *, expressive_actions_enabled: bool = False) -> ActionIntent:
    raw = str(text or "").strip()
    if not raw:
        return ActionIntent("no_action", raw, rejection_reason="empty input")
    effective = action_policy.strip_unadopted_quotes(raw)
    if effective != raw:
        return replace(parse_action_intent(effective, expressive_actions_enabled=expressive_actions_enabled), raw_text=raw)
    if re.search(r"(?:^|[，,。；;])\s*并(?:不|非)\s*(?:前进|后退|往前|往后|向前|向后|往回走|向回走|左转|右转|抬头|低头|点头|摇头)", raw):
        return ActionIntent("no_action", raw, rejection_reason="negated action phrasing")
    if action_policy.is_stop_request(raw):
        return ActionIntent("planning", raw, stop=True)
    if re.match(r"^(?:请)?(?:教我|告诉我怎么|怎么|如何)(?:做|挥|抬|举|点头|摇头|前进|后退|左转|右转)?", raw):
        return ActionIntent("no_action", raw, rejection_reason="instructional or ability-seeking request")
    if re.match(r"^(?:我朋友|我的朋友|朋友|他|她|我家人|家人).{0,8}(?:喜欢|爱|习惯|经常|平时).*(?:举|抬).{0,3}(?:手|手臂|胳膊)", raw):
        return ActionIntent("no_action", raw, rejection_reason="reported preference is not an action command")
    if _has_ambiguous_arm_raise(raw) and not expressive_actions_enabled:
        return ActionIntent("ambiguous", raw, clarification="你想举哪只手，还是两只手？")
    # Existing policy remains the authority for question, quotation and negation.
    affirmative_probe = action_policy._affirmative_clauses(raw)
    command_probe = _command_text(affirmative_probe)
    location_command = bool(affirmative_probe and any(
        re.fullmatch(r"(?:回到原位|回原位|回家|回到家)(?:一下|吧|呀|呗)?", part.strip())
        for part in re.split(r"[，,。；;]|然后|接着|之后|随后|再", command_probe)
    ))
    if affirmative_probe and re.search(r"我朋友|我的朋友|我爸|我妈|我家人|他|她|小说|故事|他说|她说|我在写", affirmative_probe) and re.search(r"站好|站直|转圈|转一圈|张开|展开|走\d+步", affirmative_probe) and not re.search(r"(?:我想让你|我希望你|让你|请你|麻烦你)", affirmative_probe):
        return ActionIntent("no_action", raw, rejection_reason="reported or descriptive text is not a command")
    custom_action_cue = bool(affirmative_probe and re.search(
        r"站好|站直|站稳|摆好姿势|(?:原地)?转(?:(?:一|两|三|四|五|六|七|八|九|十|\d+)圈(?:儿)?|圈(?:儿)?)|转圈|旋转|"
        r"\d+\s*步|(?:一|两|三|四|五|六|七|八|九|十)步|"
        r"(?:张开|展开|打开).{0,3}(?:手指|手掌|手心|胳膊|手臂)|(?:手指|手掌|手心|胳膊|手臂).{0,3}(?:张开|展开|打开)",
        command_probe) or location_command)
    if not action_policy.has_action_intent(raw) and not custom_action_cue:
        # Deliberately expressive prompts are a supported non-motion intent.
        affirmative = action_policy._affirmative_clauses(raw)
        if affirmative and _HAPPY_EXPRESSION.search(affirmative):
            c = IntentClause("expression_happy")
            return ActionIntent("planning", raw, (c,), (c,), expression="happy")
        return ActionIntent("no_action", raw, rejection_reason="no explicit affirmative action")
    affirmative = action_policy._affirmative_clauses(raw)
    command_affirmative = _command_text(affirmative)
    command_raw = _command_text(raw)
    if not affirmative:
        return ActionIntent("no_action", raw, rejection_reason="no explicit affirmative action")
    # These verbs have no calibrated deterministic template. Resolve them before
    # the general agent path so a free-form reply cannot promise motion.
    if re.search(r"站好|站直|站稳|摆好姿势", command_affirmative):
        return ActionIntent("ambiguous", raw, clarification="你希望我调整哪个部位、到什么姿势？")
    if re.search(r"(?:原地)?转(?:(?:一|两|三|四|五|六|七|八|九|十|\d+)圈(?:儿)?|圈(?:儿)?)|转圈|旋转", command_affirmative):
        return ActionIntent("ambiguous", raw, clarification="整圈转动尚未标定；请说明方向和持续时间。")
    if re.search(r"\d+\s*步|(?:一|两|三|四|五|六|七|八|九|十)步", command_affirmative):
        return ActionIntent("ambiguous", raw, clarification="步数无法换算为已标定动作时长；请改为指定持续时间。")
    if location_command:
        return ActionIntent("ambiguous", raw,
                            clarification="我没有定位或地图信息，无法判断原位或家的位置；请指定明确的移动方向和时长。")
    if re.search(r"(?:张开|展开|打开).{0,3}(?:手指|手掌|手心)|(?:手指|手掌|手心).{0,3}(?:张开|展开|打开)", command_affirmative):
        return ActionIntent("unsupported", raw, rejection_reason="当前没有手指或手掌动作能力")
    if re.search(r"(?:左手|右手|双手|两只手).{0,4}(?:张开|展开|打开)|(?:张开|展开|打开).{0,4}(?:左手|右手|双手|两只手)", command_affirmative):
        return ActionIntent("unsupported", raw, rejection_reason="手部张开可能指手指，当前没有手指动作能力")
    # A compound without an explicit relation/order cannot be reduced to the
    # first recognized atom (e.g. raise a hand and look up).
    has_explicit_order = bool(re.search(rf"然后|接着|之后|随后|再|同时|一边|并且|{_BARE_AND}|和", command_raw))
    if not has_explicit_order and re.search(r"(?:举|抬).{0,3}(?:手|胳膊|手臂).{0,5}(?:抬头|低头|点头|摇头|看向|望向)|(?:抬头|低头|点头|摇头|看向|望向).{0,5}(?:举|抬).{0,3}(?:手|胳膊|手臂)", command_affirmative):
        return ActionIntent("ambiguous", raw, clarification="这句话包含多个动作；请说明先后顺序，或一次只指定一个动作。")
    if re.search(r"(?:张开|展开|打开)(?:胳膊|手臂)|(?:胳膊|手臂)(?:张开|展开|打开)", command_affirmative) and not re.search(r"(?:左|右|双|两只)(?:边)?(?:胳膊|手臂)", command_affirmative):
        return ActionIntent("ambiguous", raw, clarification="你想张开哪只手臂，还是双臂？")
    if re.search(r"(?:张开|展开|打开)(?:(?:左|右|双|两只)(?:边)?)(?:臂|胳膊|手臂)|(?:左|右|双|两只)(?:边)?(?:臂|胳膊|手臂)(?:张开|展开|打开)", command_affirmative):
        return ActionIntent("unsupported", raw, rejection_reason="当前没有已标定的手臂张开动作模板")
    if any(part in raw for part in ("踢腿", "抬腿", "蹲下", "弯腰")):
        return ActionIntent("unsupported", raw, rejection_reason="requested body part is outside declared joint capability")
    parameter_error = _parameter_error(raw)
    if parameter_error:
        return ActionIntent("planning", raw, rejection_reason=parameter_error)
    if re.search(r"然后|接着|再|之后|随后", raw) and re.search(rf"同时|一边|并且|{_BARE_AND}|和", raw):
        return ActionIntent("planning", raw, rejection_reason="mixed sequential and simultaneous grouping is not supported")
    clauses: list[IntentClause] = []
    # Preserve separators so each atom records whether it follows or overlaps.
    pieces = re.split(rf"([，,。；;]|然后|接着|再|之后|随后|同时|一边|并且|{_BARE_AND}|和)", command_raw)
    relation = "sequential"
    for piece in pieces:
        if not piece:
            continue
        if piece in ("同时", "一边", "并且", "并", "和"):
            relation = "simultaneous"
            continue
        if piece in ("然后", "接着", "再", "之后", "随后", "，", ",", "。", "；", ";"):
            relation = "sequential"
            continue
        atom = _atom(piece, relation, expressive_actions_enabled=expressive_actions_enabled)
        if atom is not None:
            clauses.append(atom)
        elif _HAPPY_EXPRESSION.search(piece):
            clauses.append(IntentClause("expression_happy", relation=relation))
        elif _ARM_RAISE_WITHOUT_SIDE.fullmatch(piece.strip()):
            return ActionIntent("ambiguous", raw, tuple(clauses), tuple(clauses),
                                clarification="你想举哪只手？")
        elif piece.strip() and len(pieces) > 1:
            # Keep an unknown clause visible to the planner; never execute the parsed prefix.
            return ActionIntent("planning", raw, tuple(clauses), tuple(clauses),
                                rejection_reason="one or more clauses are not understood")
    if not clauses:
        return ActionIntent("planning", raw, rejection_reason="explicit action needs Agent planning")
    if re.search(rf"同时|一边|并且|{_BARE_AND}|和", raw) and len(clauses) > 1:
        clauses = [IntentClause(c.kind, c.direction, c.body_part, c.speed,
                                c.duration_ms, "simultaneous") for c in clauses]
    # An unparsed content clause makes the whole compound non-executable.
    content = [p.strip() for p in re.split(rf"[，,。；;]|然后|接着|再|之后|随后|同时|一边|并且|{_BARE_AND}|和", raw) if p.strip()]
    recognized = sum(1 for p in content if _atom(p, "sequential", expressive_actions_enabled=expressive_actions_enabled) is not None or
                     _HAPPY_EXPRESSION.search(p))
    if recognized < len(content):
        return ActionIntent("planning", raw, tuple(clauses), tuple(clauses),
                            rejection_reason="one or more clauses are not understood")
    return ActionIntent("planning", raw, tuple(clauses), tuple(clauses),
                        expression="happy" if any(c.kind == "expression_happy" for c in clauses) else None)
