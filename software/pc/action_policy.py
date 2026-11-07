"""Conservative, deterministic authorization for robot actions.

Recall answers what an action resembles; this module checks whether the user
actually authorized that action in the current utterance.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Mapping

import action_model

_NEG = ("不要", "别", "不许", "禁止", "不准", "不用", "无需", "不想", "不需要", "不")
_ASK = ("吗", "么", "呢", "会不会", "能不能", "可以吗", "怎么", "如何", "为什么", "什么意思", "是什么")
_STOP_WORDS = ("停止", "停下", "停下来", "停", "别动", "不要动", "别再动", "不要再动", "取消动作", "中止")
_NOD = ("点头", "点个头", "点一下头", "点点头")
_FORWARD = ("往前", "向前", "前进", "前行", "向前走", "朝前", "go forward", "forward")
_BACK = ("后退", "往后", "向后", "往回走", "向回走", "倒退", "往回退", "往回倒", "倒车", "倒回", "倒着走", "退一下")
_LEFT = ("左转", "左拐", "往左拐", "向左拐", "往左边拐", "向左边拐", "朝左边拐", "左边拐", "向左转", "往左转", "朝左转")
_RIGHT = ("右转", "右拐", "往右拐", "向右拐", "往右边拐", "向右边拐", "朝右边拐", "右边拐", "向右转", "往右转", "朝右转")
_SPIN = ("转一圈", "转个圈", "转圈", "原地转圈", "原地打转", "自己转", "旋转", "打转")
_HEAD_SHAKE = ("摇头", "摇摇头", "左右摇头", "左右转头")

_QUOTED_SPAN = re.compile(r"“[^”]*”|「[^」]*」|『[^』]*』|‘[^’]*’|\"[^\"]*\"")
_QUOTE_AUTHORIZATION_BEFORE = re.compile(
    r"(?:请|麻烦|拜托)?(?:执行(?:这句(?:话)?|这个动作|动作|指令)?|照着做|照做|按这句(?:话)?|"
    r"按原话|按照这句(?:话)?|照此|做一下)(?:[^，,。；;！？!?]{0,6})[:：，,、\s]*$"
)
_QUOTE_AUTHORIZATION_AFTER = re.compile(
    r"^\s*(?:请|麻烦|就)?(?:照着做|照做|执行|按这句(?:话)?(?:去做)?|按原话(?:去做)?|照办|做一下)"
)


def strip_unadopted_quotes(text: str) -> str:
    """Remove quoted content unless an explicit outer command adopts it.

    This must run before clause splitting so punctuation inside an untrusted
    quote cannot split off an imperative and make it look user-authorized.
    """
    value = str(text or "")
    output: list[str] = []
    cursor = 0
    for match in _QUOTED_SPAN.finditer(value):
        prefix = value[max(0, match.start() - 24):match.start()]
        suffix = value[match.end():match.end() + 16]
        reported = bool(re.search(
            r"(?:曾|刚才|之前)?(?:引用|转述|提到|说过|他说|她说|同事说|朋友说)"
            r"[^，,。；;！？!?]{0,20}$", prefix
        ))
        adopted_before = bool(_QUOTE_AUTHORIZATION_BEFORE.search(prefix)) and not reported
        adopted_after = bool(_QUOTE_AUTHORIZATION_AFTER.search(suffix))
        output.append(value[cursor:match.start()])
        # Adopted quoted commands become ordinary text for all downstream
        # checks; unadopted quotations are omitted in full.
        if adopted_before or adopted_after:
            output.append(match.group(0)[1:-1])
        cursor = match.end()
    output.append(value[cursor:])
    return " ".join(part for part in output if part).strip()


def _head_yaw_request(intent: str) -> str | None:
    if any(cue in intent for cue in _HEAD_SHAKE):
        return "shake"
    left_head = re.search(
        r"(?:头|脑袋|脸)[^，,。；;！？!?]{0,7}(?:转向?左(?:边|侧)?|(?:向|往|朝)?左(?:边|侧)?.{0,3}(?:转|偏|看|望))|"
        r"(?:向|往|朝)左(?:边|侧)?转(?:头|脑袋)|"
        r"(?:转头|转脑袋)(?:看|望)?(?:向|往|朝)?左(?:边|侧)?|"
        r"看向左(?:边|侧)?|(?:往|朝|向)左(?:边|侧)?(?:看看|看|望)", intent)
    if left_head:
        return "left"
    right_head = re.search(
        r"(?:头|脑袋|脸)[^，,。；;！？!?]{0,7}(?:转向?右(?:边|侧)?|(?:向|往|朝)?右(?:边|侧)?.{0,3}(?:转|偏|看|望))|"
        r"(?:向|往|朝)右(?:边|侧)?转(?:头|脑袋)|"
        r"(?:转头|转脑袋)(?:看|望)?(?:向|往|朝)?右(?:边|侧)?|"
        r"看向右(?:边|侧)?|(?:往|朝|向)右(?:边|侧)?(?:看看|看|望)", intent)
    if right_head:
        return "right"
    return None


def _strip_head_yaw_from_track_text(intent: str) -> str:
    """Remove explicit head-turn clauses while preserving track-only turns."""
    for pattern in (
        r"左右转头",
        r"(?:把|将)?(?:头|脑袋|脸)[^，,。；;！？!?]{0,7}?(?:转向?(?:左|右)(?:边|侧)?|(?:向|往|朝)?(?:左|右)(?:边|侧)?.{0,3}(?:转|偏|看|望))",
        r"(?:向|往|朝)(?:左|右)(?:边|侧)?转(?:头|脑袋)",
        r"(?:转头|转脑袋)(?:看|望)?(?:向|往|朝)?(?:左|右)(?:边|侧)?",
    ):
        intent = re.sub(pattern, " ", intent)
    return intent


def _action_head_yaw_directions(action: Mapping[str, Any]) -> set[str]:
    directions: set[str] = set()
    for frame in action.get("keyframes", []):
        joints = frame.get("joints", {}) if isinstance(frame, Mapping) else {}
        angle = joints.get("head_yaw") if isinstance(joints, Mapping) else None
        if isinstance(angle, (int, float)) and angle != action_model.JOINT_NEUTRAL:
            directions.add("left" if angle > action_model.JOINT_NEUTRAL else "right")
    return directions


def is_stop_request(text: str) -> bool:
    """Return true only for an unquoted, affirmative stop/cancel command."""
    s = str(text or "").strip().lower()
    # A stop that follows a requested motion is a plan terminator, not an
    # instruction to cancel the whole turn before the planned motion starts.
    if _is_sequential_stop_plan(s):
        return False
    command = re.compile(
        r"^(?:(?:机器人|小a|小A|小d|小D|小第|小弟)[，,、\s]*)?(?:请|现在|马上|立刻|立即|快|给我|你)?"
        r"(?:停止|停下来|停下|停一下|停住|站住|停|别再动|不要再动|别动|不要动|"
        r"取消动作|取消|中止|停车)(?:动作)?(?:吧|了)?$"
    )
    motion_hold = re.compile(
        r"^(?:(?:机器人|小a|小A|小d|小D|小第|小弟)[，,、\s]*)?(?:(?:请|先|现在|马上|立刻|立即)*)"
        r"(?:别|不要|不许|不准)(?:再|继续)?(?:往前走|向前走|往后走|向后走|"
        r"前进|后退|走|移动|动)(?:吧|了)?$|"
        r"^(?:(?:请|现在|马上|立刻|立即)*)原地(?:待着|不动)(?:别动|不要动)?(?:吧|了)?$"
    )
    for clause in _utterance_clauses(s):
        if _is_question(clause) or _is_report_or_quote(clause):
            continue
        if re.match(r"^(?:不要|别|不许|禁止|不准|不想|不需要)[^，。；]{0,5}(?:停|取消|中止)", clause):
            continue
        clause = clause.strip(" \t\r\n，,。；;.!！")
        if clause and motion_hold.match(clause):
            return True
        if re.fullmatch(r'(?:请)?(?:取消|解除)(?:低头|头部)?保持|(?:不用|不再)保持(?:低头)?了?',clause):
            return True
        if clause and command.match(clause):
            return True
    return False


def _is_sequential_stop_plan(text: str) -> bool:
    return bool(re.search(
        r"(?:往前|向前|前进|前行|朝前|go forward|往后|向后|后退|倒车|"
        r"左转|左拐|右转|右拐|转一圈|转个圈|移动|走).{0,16}(?:然后|接着)"
        r"(?:请|再|就)?(?:停止|停下来|停下|停住|站住|停一下)", text
    ))


def _utterance_clauses(text: str) -> list[str]:
    """Split clauses while keeping terminal punctuation on the clause it qualifies."""
    text = strip_unadopted_quotes(text)
    sentences = re.findall(r"[^，,。；;！？!?]+[，,。；;！？!?]*", text)
    clauses: list[str] = []
    for sentence in sentences:
        clauses.extend(re.split(r"然后|接着", sentence))
    return [clause.strip() for clause in clauses if clause.strip()]


def _is_question(clause: str) -> bool:
    if any(mark in clause for mark in ("?", "？")) or any(q in clause for q in _ASK):
        return True
    return bool(re.search(r"\b(?:can|could|would|will|do|does|did|is|are)\s+(?:you|it|robot)\b", clause))


def _is_report_or_quote(clause: str) -> bool:
    if re.search(r"[“\"「『].*[”\"」』]", clause):
        prefix = clause.split("“", 1)[0].split('"', 1)[0].split("「", 1)[0].split("『", 1)[0]
        # Quotes can carry an imperative only when the surrounding text explicitly
        # asks to perform the quoted phrase (e.g. 请执行“前进”).
        if not re.search(r"(?:请|麻烦|执行|做|来个|帮我|请你|让你)\s*$", prefix):
            return True
    return bool(re.search(r"(?:他说|她说|有人说|你说|医生说|护士说|朋友说|同事说|家人说|"
                          r"他刚才说|她刚才说|刚才说|说过|提到|提及)", clause))


def _is_personal_action_preference(clause: str) -> bool:
    """Do not reinterpret a first-person habit/preference as an imperative."""
    text = re.sub(r"^(?:请|麻烦)?(?:记住|保存|记录)(?:一下)?", "", clause.strip())
    return bool(re.match(
        r"^(?:我|本人)(?:(?:最近|平时|通常|经常|一直|以前|偶尔)?(?:喜欢|爱|习惯)|"
        r"(?:最近|平时|通常|经常|一直|以前|偶尔))(?:做|去)?", text
    ))


def _affirmative_clauses(text: str) -> str:
    """Keep affirmative action clauses; discard questions/quotes/negated clauses."""
    text = str(text or "")
    text = re.sub(r"(摇摇头|摇头)(?:表示|表达)(?:不知道|不同意)", r"\1", text)
    # An explanatory “表示不，然后...” has two clauses: preserve 然后/接着.
    text = re.sub(r"(摇摇头|摇头)(?:表示|表达)不(?=然后|接着|[，,。；;.!！?？]|$)", r"\1", text)
    kept: list[str] = []
    for sentence in _utterance_clauses(text):
        for raw in re.split(r"并且|但是", sentence):
            clause = raw.strip()
            if not clause:
                continue
            # “摇摇头表示不知道” is an affirmative gesture plus explanation;
            # preserve any imperative negation outside that explanatory suffix.
            if any(cue in clause for cue in _HEAD_SHAKE):
                clause = re.sub(r"(?:表示|表达)(?:不知道|不(?:同意|然|要|可以|行))", "", clause)
            if _is_question(clause) or _is_report_or_quote(clause):
                continue
            if _is_personal_action_preference(clause):
                continue
            # 特别 contains the character 别 but is an intensifier, not negation.
            negation_text = clause.replace("特别", "")
            if any(n in negation_text for n in _NEG):
                contrast = re.search(r"(?:而是|改为|而改成|而要)\s*(.+)$", clause)
                if not contrast:
                    continue
                clause = contrast.group(1).strip()
            else:
                clause = re.sub(r"^(?:而是|而要)\s*", "", clause)
            if clause:
                kept.append(clause)
    return " ".join(kept)


def _direction(text: str) -> str | None:
    f = any(x in text for x in _FORWARD)
    b = any(x in text for x in _BACK)
    if f == b:
        return None
    return "forward" if f else "backward"


def _action_direction(action: Mapping[str, Any]) -> str | None:
    linear, turn = [], []
    for frame in action.get("keyframes", []) if isinstance(action.get("keyframes"), list) else []:
        tracks = frame.get("tracks", {}) if isinstance(frame, Mapping) else {}
        if isinstance(tracks, Mapping) and "linear" in tracks:
            linear.append(float(tracks["linear"]))
        if isinstance(tracks, Mapping) and "turn" in tracks:
            turn.append(float(tracks["turn"]))
    if linear and any(v != 0 for v in linear):
        positive, negative = any(v > 0 for v in linear), any(v < 0 for v in linear)
        if positive != negative:
            return "forward" if positive else "backward"
    if turn and any(v != 0 for v in turn):
        positive, negative = any(v > 0 for v in turn), any(v < 0 for v in turn)
        if positive != negative:
            return "left" if positive else "right"
    return None


def _action_directions(action: Mapping[str, Any]) -> set[str]:
    directions: set[str] = set()
    linear, turn = [], []
    for frame in action.get("keyframes", []) if isinstance(action.get("keyframes"), list) else []:
        tracks = frame.get("tracks", {}) if isinstance(frame, Mapping) else {}
        if not isinstance(tracks, Mapping):
            continue
        if "linear" in tracks:
            linear.append(float(tracks["linear"]))
        if "turn" in tracks:
            turn.append(float(tracks["turn"]))
    if any(v > 0 for v in linear):
        directions.add("forward")
    if any(v < 0 for v in linear):
        directions.add("backward")
    if any(v > 0 for v in turn):
        directions.add("left")
    if any(v < 0 for v in turn):
        directions.add("right")
    return directions


def _requested_turn_sequence(intent: str, source_text: str | None = None) -> list[str]:
    """Extract only an explicitly ordered command, never unordered side mentions."""
    source = str(source_text if source_text is not None else intent)
    if not re.search(r"先|再|然后|接着|之后|随后", source):
        return []
    sequence: list[str] = []
    for part in re.split(r"(?:然后|接着|再|之后|随后|\s+)", intent):
        has_left = any(cue in part for cue in _LEFT)
        has_right = any(cue in part for cue in _RIGHT)
        if has_left == has_right:
            continue
        direction = "left" if has_left else "right"
        if not sequence or sequence[-1] != direction:
            sequence.append(direction)
    return sequence if len(sequence) >= 2 and len(set(sequence)) > 1 else []


def _action_turn_sequence(action: Mapping[str, Any]) -> list[str]:
    """Read actual nonzero turn directions in keyframe time order."""
    frames = action.get("keyframes", [])
    if not isinstance(frames, list):
        return []
    frames = sorted(
        (frame for frame in frames if isinstance(frame, Mapping)),
        key=lambda frame: frame.get("t", 0),
    )
    sequence: list[str] = []
    for frame in frames:
        tracks = frame.get("tracks", {})
        value = tracks.get("turn", 0) if isinstance(tracks, Mapping) else 0
        if not isinstance(value, (int, float)) or value == 0:
            continue
        direction = "left" if value > 0 else "right"
        if not sequence or sequence[-1] != direction:
            sequence.append(direction)
    return sequence


def _is_builtin_action(action: Mapping[str, Any], name: str) -> bool:
    """Only grant builtin gesture shorthand when the actual spec is that builtin."""
    if action.get("name") != name:
        return False
    builtin = action_model.builtin_actions()[name]
    return all(action.get(key) == builtin.get(key) for key in ("duration_ms", "loop", "keyframes"))


def _joint_rest_value(joint: str) -> int:
    # Arms start in the existing standby pose; lift/head channels rest neutral.
    return 30 if joint.endswith("_abduct") else action_model.JOINT_NEUTRAL


def _active_action_joints(action: Mapping[str, Any]) -> set[str]:
    active: set[str] = set()
    for frame in action.get("keyframes", []):
        if not isinstance(frame, Mapping) or not isinstance(frame.get("joints"), Mapping):
            continue
        for joint, value in frame["joints"].items():
            if value != _joint_rest_value(joint):
                active.add(joint)
    return active


def _intent_channel_mismatches(text: str, action: Any) -> list[str]:
    """Return requested semantic channels absent from the candidate action.

    This helper is intentionally independent of authorize_action so both HIT
    coverage and generated-action authorization use the same channel contract.
    """
    if not isinstance(action, Mapping):
        return ["action"]
    intent = _affirmative_clauses(str(text or "").strip().lower())
    if not intent:
        return []
    track_intent = _strip_head_yaw_from_track_text(intent)
    active_joints = _active_action_joints(action)
    action_directions = _action_directions(action)
    missing: list[str] = []

    direction = _direction(track_intent)
    requested_directions = {direction} if direction else set()
    has_left = any(cue in track_intent for cue in _LEFT)
    has_right = any(cue in track_intent for cue in _RIGHT)
    if has_left:
        requested_directions.add("left")
    if has_right:
        requested_directions.add("right")
    if any(cue in track_intent for cue in _SPIN) and not has_left and not has_right:
        requested_directions.update(("left", "right"))
    if (requested_directions - {"left", "right"}) and not action_directions:
        missing.append("tracks")
    elif (requested_directions & {"left", "right"}) and not (action_directions & {"left", "right"}):
        missing.append("turn")
    requested_sequence = _requested_turn_sequence(track_intent, str(text or ""))
    if requested_sequence:
        actual_sequence = _action_turn_sequence(action)
        if action.get("loop") is True or actual_sequence != requested_sequence:
            missing.append("turn order " + " then ".join(requested_sequence))

    both = any(cue in intent for cue in ("双手", "双臂", "两只手", "两手"))
    left = any(cue in intent for cue in ("左手", "左臂", "左胳膊"))
    right = any(cue in intent for cue in ("右手", "右臂", "右胳膊"))
    explicit_arm_verb = bool(re.search(
        r"(?:手|臂|胳膊).{0,4}(?:挥|招|抬|举|升|张开|展开|打开)|"
        r"(?:挥|招|抬|举|升|张开|展开|打开).{0,4}(?:手|臂|胳膊)", intent))
    generic_raise = any(cue in intent for cue in ("举起", "抬起", "举高"))
    has_head_subject = any(cue in intent for cue in ("头", "脸"))
    arm_requested = any(cue in intent for cue in (
        "挥手", "招手", "挥挥左手", "挥挥右手", "抬手", "举手", "手臂向外展开",
        "张开左手", "张开右手", "展开左臂", "展开右臂",
    )) or explicit_arm_verb or left or right or both or (generic_raise and not has_head_subject)
    active_arms = {joint for joint in active_joints if joint.startswith(("left_arm_", "right_arm_"))}
    if arm_requested and not active_arms:
        missing.append("arm joints")
    if both:
        if not any(joint.startswith("left_arm_") for joint in active_arms):
            missing.append("left arm")
        if not any(joint.startswith("right_arm_") for joint in active_arms):
            missing.append("right arm")
    else:
        if left and not any(joint.startswith("left_arm_") for joint in active_arms):
            missing.append("left arm")
        if right and not any(joint.startswith("right_arm_") for joint in active_arms):
            missing.append("right arm")

    head_requested = any(cue in intent for cue in (
        "抬头", "抬起头", "把头抬起来", "头抬起来", "把头抬高", "低头", "低下头",
        "仰起脸", "把脸朝上", *_NOD,
    ))
    if head_requested and "head_lift" not in active_joints:
        missing.append("head_lift")
    yaw_request = _head_yaw_request(intent)
    if yaw_request:
        yaw_directions = _action_head_yaw_directions(action)
        if not yaw_directions:
            missing.append("head_yaw")
        elif yaw_request == "shake" and yaw_directions != {"left", "right"}:
            missing.append("head_yaw left/right shake")
        elif yaw_request in {"left", "right"} and yaw_request not in yaw_directions:
            missing.append(f"head_yaw {yaw_request}")
    angles = [frame.get("joints", {}).get("head_lift")
              for frame in action.get("keyframes", []) if isinstance(frame, Mapping)
              and isinstance(frame.get("joints"), Mapping)
              and isinstance(frame.get("joints", {}).get("head_lift"), (int, float))]
    if any(cue in intent for cue in ("低头", "低下头")):
        if not any(angle < action_model.JOINT_NEUTRAL for angle in angles) or any(
                angle > action_model.JOINT_NEUTRAL for angle in angles):
            missing.append("downward head direction")
    if any(cue in intent for cue in ("抬头", "抬起头", "把头抬起来", "头抬起来", "把头抬高", "仰起脸", "把脸朝上")):
        if not any(angle > action_model.JOINT_NEUTRAL for angle in angles) or any(
                angle < action_model.JOINT_NEUTRAL for angle in angles):
            missing.append("upward head direction")
    return list(dict.fromkeys(missing))


def _matches_explicit_nod_count(text: str, action: Mapping[str, Any]) -> bool:
    match = re.search(r'(?:点头|点点头|点一下头)\s*(10|[1-9]|一|二|两|三|四|五|六|七|八|九|十)(?:次|遍)', text)
    if not match or re.search(r'度|厘米|公分|米', text):
        return False
    numeral = match.group(1)
    requested = int(numeral) if numeral.isdigit() else {'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}[numeral]
    if action.get('duration_ms', 0) > 10000:
        return False
    count = 0
    lowered = False
    for frame in action.get('keyframes', []):
        angle = frame.get('joints', {}).get('head_lift')
        if angle is None:
            continue
        down = float(angle) <= action_model.JOINT_NEUTRAL - 5
        if down and not lowered:
            count += 1
        lowered = down
    return count == requested and not lowered


def _has_global_action_veto(text: str) -> bool:
    for clause in _utterance_clauses(str(text or '')):
        if _is_report_or_quote(clause):
            continue
        if re.search(r'(?:不要|别|不许|禁止|不准|无需|不用|不需要)(?:再|实际|真的)?'
                     r'(?:做|执行|进行)?(?:任何|实际|真的)?动作(?!太|过|很|那么|这么|幅度)', clause):
            return True
    return False


def _has_affirmative_action_intent(text: str) -> bool:
    if _has_global_action_veto(text):
        return False
    raw = str(text or "").strip().lower()
    intent = _affirmative_clauses(raw)
    if not intent:
        return False
    if re.search(r"(?:装作|表现得|看起来|表达得?)(?:特别|非常|很|有点|十分|格外|真)?(?:高兴|开心)(?:的样子)?", intent):
        return True
    cues = (*_FORWARD, *_BACK, *_LEFT, *_RIGHT, *_SPIN, "转弯", "移动", "走",
            "挥手", "招手", *_NOD, *_HEAD_SHAKE, "头向左转", "头向右转", "向左转头", "向右转头",
            "看向左边", "看向右边", "往左边看看", "往右边看看", "把头转向左边", "把头转向右边",
            "头转向左边", "头转向右边", "向左看", "往左看", "朝左看", "向右看", "往右看", "朝右看",
            "抬头", "低头", "抬手", "举手",
            "举起", "抬起", "举高", "放下", "抬左手", "举左手", "抬右手", "举右手",
            "抬左臂", "举左臂", "抬右臂", "举右臂", "仰起脸", "把脸朝上", "胳膊举高",
            "挥挥左手", "挥挥右手", "把左手张开", "把右手张开", "手臂向外展开", "低下头",
            "把头抬起来", "头抬起来", "抬起头", "把头抬高",
            "踢腿", "抬腿", "蹲下", "弯腰")
    local_intents = [_affirmative_clauses(clause) for clause in _utterance_clauses(raw)]
    if any(re.search(r"(?:左|右)(?:手|臂|胳膊).{0,8}(?:挥|招|张开|展开|打开)", part)
           for part in local_intents if part):
        return True
    if any(re.search(r"(?:挥|招|张开|展开|打开).{0,5}(?:左|右)(?:手|臂|胳膊)", part)
           for part in local_intents if part):
        return True
    return any(cue in intent for cue in cues)


def has_action_intent(text: str, *, expressive_actions_enabled: bool = False) -> bool:
    """Public classifier for affirmative action intent (ignores negated/question text)."""
    del expressive_actions_enabled  # Social auto-gestures are selected after reply generation.
    return _has_affirmative_action_intent(text)

def head_hold_requested(text: str) -> bool:
    """Explicit current-user head posture; quotations/negations grant nothing."""
    if re.search(r'翻译|假设|例如|解释|转述',str(text or '')):return False
    intent=_affirmative_clauses(str(text or ''))
    if re.search(r'(?:\d|[一二三四五六七八九十半]).{0,4}(?:秒|分钟|小时)',intent):return False
    return bool(intent and not is_stop_request(text) and not _has_global_action_veto(text)
        and re.search(r'保持|一直|别抬起来|不要抬起来|不要回正',intent)
        and re.search(r'低头|低下头',intent))

def prepare_head_posture(text: str, action: Any, *, holding=False):
    """Post-authorization constraints; never introduce a new motion channel."""
    if not isinstance(action,Mapping):return action
    head_explicit=bool(re.search(r'低头|低下头|抬头|抬起头|点头|摇头|头.*(?:左|右)|(?:左|右).*头',_affirmative_clauses(text)))
    frames=action.get('keyframes') or []
    if holding and not head_explicit and any('head_lift' in f.get('joints',{}) for f in frames):
        raise ValueError('held_head_overridden_by_expression')
    if not head_hold_requested(text):return action
    if any(set(f.get('joints',{}))!={'head_lift'} or any(f.get('tracks',{}).values()) for f in frames):
        raise ValueError('head_hold_must_be_head_only')
    angles=[f['joints']['head_lift'] for f in frames]
    if not angles or any(not 60<=a<=120 for a in angles):raise ValueError('head_hold_angle_bounds')
    lowered=[a for a in angles if 60<=a<=85]
    if not lowered:raise ValueError('head_hold_lowered_target_required')
    import copy
    result=copy.deepcopy(dict(action));result['hold_head']=True
    # A generated recovery-to-neutral tail is incompatible with "keep lowered".
    last_low=max(i for i,f in enumerate(frames) if f['joints']['head_lift']<=85)
    target=frames[last_low]['joints']['head_lift']
    for f in result['keyframes'][last_low:]:f['joints']['head_lift']=target
    return result


def action_covers_intent(text: str, action: Any, *, expressive_actions_enabled: bool = False) -> bool:
    """Whether a candidate covers the utterance's affirmative action intent.

    Non-command text (including questions, quotes, and negations) may still
    provide useful context for a textual memory reply, so it does not invalidate
    a candidate. When an affirmative action was requested, the candidate must
    exist and pass the same authorization checks as execution.
    """
    if not _has_affirmative_action_intent(text):
        return True
    if action is None:
        return False
    if authorize_action(text, action, expressive_actions_enabled=expressive_actions_enabled)[0] is None:
        return False
    if expressive_actions_enabled:
        # In the opt-in mode a valid action may answer the turn without matching
        # every word or every recognized body channel in the utterance.
        return True
    if _intent_channel_mismatches(text, action):
        return False
    intent = _affirmative_clauses(str(text or "").strip().lower())
    actual_joints = _active_action_joints(action) if isinstance(action, Mapping) else set()
    left_requested = any(c in intent for c in ("左手", "左臂", "左胳膊"))
    right_requested = any(c in intent for c in ("右手", "右臂", "右胳膊"))
    both_requested = any(c in intent for c in ("双手", "双臂", "两只手", "两手"))
    if both_requested:
        if not any(j.startswith("left_arm_") for j in actual_joints):
            return False
        if not any(j.startswith("right_arm_") for j in actual_joints):
            return False
    else:
        if left_requested and not any(j.startswith("left_arm_") for j in actual_joints):
            return False
        if right_requested and not any(j.startswith("right_arm_") for j in actual_joints):
            return False
    return True


def _expressive_action_candidate(text: str, action: Mapping[str, Any]) -> tuple[Any | None, str]:
    """Permit brief, low-amplitude joint gestures while keeping tracks explicit."""
    request = str(text or "").strip().lower()
    duration_request = re.search(r"(\d+(?:\.\d+)?)\s*(毫秒|秒|分钟)", request)
    if duration_request:
        value = float(duration_request.group(1)) * {"毫秒": 1, "秒": 1000, "分钟": 60_000}[duration_request.group(2)]
        if value <= 0 or value > 30_000:
            return None, "动作时长超出模板范围（1–30000 毫秒）"
    if (re.search(r"\d+(?:\.\d+)?\s*(?:度|厘米|公分|米|次|遍)", request)
            or re.search(r"(?:两|三|四|五|六|七|八|九|十)次", request)):
        return None, "角度、距离或重复次数参数暂不支持模板规划"
    candidate = copy.deepcopy(dict(action))
    original_duration = int(candidate["duration_ms"])
    duration = min(original_duration, 10_000)
    candidate["duration_ms"] = duration
    candidate["loop"] = False
    source_frames = list(candidate.get("keyframes") or [])
    frames = [copy.deepcopy(frame) for frame in source_frames if frame.get("t", 0) <= duration]
    if len(frames) > 31:
        frames = frames[:31]
    candidate["keyframes"] = frames
    track_values = [float(frame.get("tracks", {}).get(track, 0) or 0)
                    for frame in frames if isinstance(frame, Mapping)
                    and isinstance(frame.get("tracks", {}), Mapping)
                    for track in action_model.TRACKS]
    moving_tracks = any(value != 0.0 for value in track_values)
    denied_joints: set[str] = set()
    denials = (
        ("点头", {"head_lift"}), ("摇头", {"head_yaw"}),
        ("挥手", {"left_arm_lift", "left_arm_abduct", "right_arm_lift", "right_arm_abduct"}),
        ("招手", {"left_arm_lift", "left_arm_abduct", "right_arm_lift", "right_arm_abduct"}),
        ("抬头", {"head_lift"}), ("低头", {"head_lift"}),
        ("抬手", {"left_arm_lift", "right_arm_lift"}),
        ("举手", {"left_arm_lift", "right_arm_lift"}),
        ("动头", {"head_lift", "head_yaw"}),
        ("动手", {"left_arm_lift", "left_arm_abduct", "right_arm_lift", "right_arm_abduct"}),
        ("动胳膊", {"left_arm_lift", "left_arm_abduct", "right_arm_lift", "right_arm_abduct"}),
    )
    for verb, joints in denials:
        if re.search(r"(?:不要|别|不许|不准|禁止|拒绝|不想|不需要)[^，。；！？?]{0,5}" + re.escape(verb),
                     str(text or "")):
            denied_joints.update(joints)
    for side, name in (("left", r"(?:左手|左臂|左胳膊)"),
                       ("right", r"(?:右手|右臂|右胳膊)")):
        if re.search(r"(?:不要|别|不许|不准|禁止|拒绝|不想|不需要)[^，。；！？?]{0,5}" + name,
                     str(text or "")):
            denied_joints.update({f"{side}_arm_lift", f"{side}_arm_abduct"})
    active_joints = _active_action_joints(candidate)
    if denied_joints & active_joints:
        for frame in frames:
            if isinstance(frame, Mapping) and isinstance(frame.get("joints"), Mapping):
                for joint in denied_joints:
                    if joint in frame["joints"]:
                        frame["joints"].pop(joint, None)
        if not (_active_action_joints(candidate) - denied_joints):
            return None, "用户明确否定了该手势"
    if moving_tracks:
        affirmative = _affirmative_clauses(request)
        movement_words = (*_FORWARD, *_BACK, *_LEFT, *_RIGHT, *_SPIN, "转弯", "移动", "走")
        if not affirmative or not any(word in affirmative for word in movement_words):
            if not re.search(r'开心|高兴|兴奋|太好了|太棒|真棒|加油|难过|伤心|失落|害怕|紧张|胆怯|沮丧', request):
                return None, "表达动作不能启动履带"
            # Standing user authorization permits only brief linear emotion movement.
            old_duration = max(1, duration)
            duration = min(duration, 800)
            candidate['duration_ms'] = duration
            by_time = {}
            for frame in frames:
                frame['t'] = round(frame['t'] * duration / old_duration)
                frame['joints'] = {}
                frame['tracks'] = {'linear':max(-0.15,min(0.15,float(frame.get('tracks',{}).get('linear',0)))), 'turn':0.0}
                by_time[frame['t']] = frame
            frames = sorted(by_time.values(), key=lambda f:f['t'])
            candidate['keyframes'] = frames
        denied_directions: set[str] = set()
        for direction, cues in (("forward", _FORWARD), ("backward", _BACK),
                                ("left", _LEFT), ("right", _RIGHT)):
            if any(re.search(re.escape(neg) + r"[^，。；]{0,8}" + re.escape(cue), request)
                   for neg in _NEG for cue in cues):
                denied_directions.add(direction)
        actual_directions = _action_directions(candidate)
        if actual_directions & denied_directions or re.search(
                r"(?:不要|别|不许|不准|禁止)[^，。；]{0,6}(?:移动|走动|转弯)", request):
            return None, "用户明确否定了移动"
        for frame in frames:
            if not isinstance(frame, Mapping):
                continue
            if isinstance(frame.get("tracks"), Mapping):
                frame["tracks"] = {k: round(max(-0.6, min(0.6, float(v))), 3)
                                    for k, v in frame["tracks"].items()}
    else:
        # Directly prohibited gestures/body parts remain prohibited. A bare
        # negative opinion ("我不喜欢它") is not an action stop command.
        active_joints = _active_action_joints(candidate)
        for frame in frames:
            if not isinstance(frame, Mapping) or not isinstance(frame.get("joints"), Mapping):
                continue
            joints = frame["joints"]
            for joint, angle in list(joints.items()):
                if joint in active_joints:
                    deviation = max(-45.0, min(45.0, float(angle) - action_model.JOINT_NEUTRAL))
                    joints[joint] = round(action_model.JOINT_NEUTRAL + deviation)
            frame["tracks"] = {"linear": 0.0, "turn": 0.0}

    # Keep generated mixed-body movement within the same idempotent expressive
    # envelope as joint-only gestures. Clamping is stable on repeated authorize.
    for frame in frames:
        if not isinstance(frame, Mapping) or not isinstance(frame.get("joints"), Mapping):
            continue
        for joint, angle in list(frame["joints"].items()):
            deviation = max(-45.0, min(45.0, float(angle) - action_model.JOINT_NEUTRAL))
            frame["joints"][joint] = round(action_model.JOINT_NEUTRAL + deviation)

    # DeviceLink accepts at most 10 seconds / 32 frames. Append a bounded
    # neutral tail after the executable portion.
    terminal = {"t": duration,
                "joints": {joint: action_model.JOINT_NEUTRAL
                           for joint in {name for frame in frames for name in frame.get("joints", {})}},
                "tracks": {track: 0.0 for track in action_model.TRACKS}}
    if frames and frames[-1].get("t") == duration:
        frames[-1] = terminal
    else:
        if len(frames) >= 32:
            frames = frames[:31]
        if frames and duration <= frames[-1].get("t", -1):
            terminal["t"] = frames[-1]["t"] + 1
            candidate["duration_ms"] = terminal["t"]
        frames.append(terminal)
    candidate["keyframes"] = frames

    errors = action_model.validate_action(candidate)
    if errors:
        return None, "动作参数无效：" + "；".join(errors)
    return candidate, ""


def authorize_action(text: str, action: Any, *, cancelled: bool = False,
                     expressive_actions_enabled: bool = False) -> tuple[Any | None, str]:
    """Authorize a recalled/built ActionSpec against explicit user intent."""
    s = str(text or "").strip().lower()
    if cancelled:
        return None, "动作已取消"
    if action is None:
        return None, "没有可执行的动作"
    errors = action_model.validate_action(action)
    if errors:
        return None, "动作参数无效：" + "；".join(errors)
    if is_stop_request(s):
        # Stop is an authorization to halt, represented by no new action.
        return None, "已停止"
    if _has_global_action_veto(s):
        return None, "用户明确禁止执行动作"
    pitch_intent=_affirmative_clauses(s)
    explicit_pitch=bool(re.search(r'低头|低下头|抬头|抬起头|把头抬起来',pitch_intent)) and not any(cue in pitch_intent for cue in _NOD)
    # A directed posture must retain its target. The expressive gesture helper
    # adds a neutral tail and would erase a two-point head-lowering trajectory.
    if expressive_actions_enabled and isinstance(action, Mapping) and not explicit_pitch:
        expressive, expressive_reason = _expressive_action_candidate(s, action)
        if expressive is not None:
            return expressive, ""
        # A joint-only or expressly requested track candidate that exceeds the
        # low-risk expressive envelope may still be checked by the strict path.
        if (not expressive_reason.startswith("表达动作不能启动履带")
                and not (expressive_reason == "角度、距离或重复次数参数暂不支持模板规划"
                         and _matches_explicit_nod_count(s, action))):
            return None, expressive_reason
    intent = _affirmative_clauses(s)
    if not intent:
        if any(x in s for x in ("他说", "她说", "有人说", "你说")):
            return None, "这是引用或转述，不执行其中的动作"
        if any(x in s for x in _ASK):
            return None, "这是询问，不是动作指令"
        if any(n in s for n in _NEG) and any(
            cue in s for cue in (*_FORWARD, *_BACK, *_LEFT, *_RIGHT, *_SPIN,
                                 "挥手", "招手", *_NOD, "摇头", "抬手", "举手")
        ):
            return None, "用户明确否定了该动作"
        return None, "没有明确的肯定动作指令"
    s = intent

    if _is_sequential_stop_plan(str(text or "").strip().lower()):
        frames = action.get("keyframes") or []
        last_tracks = frames[-1].get("tracks") if isinstance(frames[-1], Mapping) else None
        if action.get("loop") is not False or not isinstance(last_tracks, Mapping) or any(
            float(last_tracks.get(channel, float("nan"))) != 0.0 for channel in action_model.TRACKS
        ):
            return None, "顺序停机计划必须使用非循环动作并以中性履带速度结束"

    action_directions = _action_directions(action)
    track_s = _strip_head_yaw_from_track_text(s)
    label = " ".join(str(action.get(k, "")) for k in ("name", "label")).lower()
    ud = _direction(track_s)
    requested_directions = {ud} if ud else set()
    if any(x in track_s for x in _LEFT) and not any(x in track_s for x in _RIGHT):
        requested_directions.add("left")
    elif any(x in track_s for x in _RIGHT) and not any(x in track_s for x in _LEFT):
        requested_directions.add("right")
    elif any(x in track_s for x in _LEFT) and any(x in track_s for x in _RIGHT):
        requested_directions.update(("left", "right"))
    if any(x in track_s for x in _FORWARD) and any(x in track_s for x in _BACK):
        requested_directions.update(("forward", "backward"))
    if any(x in track_s for x in _SPIN) and not any(x in track_s for x in (*_LEFT, *_RIGHT)):
        requested_directions.update(("left", "right"))
    # Negation applies across ordinary modifiers ("不要再往前走").
    movement_cues = (*_FORWARD, *_BACK, *_LEFT, *_RIGHT, *_SPIN, "转弯", "移动", "走")
    negated_cues = [cue for cue in movement_cues if re.search(
        r"(?:" + "|".join(map(re.escape, _NEG)) + r")[^，。；]{0,8}" + re.escape(cue), s
    )]
    negated = bool(negated_cues)
    contrast = re.search(r"(?:不要|别|不).*?(?:而是|改为|而改成|而要)\s*(.+)$", s)
    if contrast:
        wanted = _direction(contrast.group(1))
        if any(x in contrast.group(1) for x in _LEFT):
            wanted = "left"
        elif any(x in contrast.group(1) for x in _RIGHT):
            wanted = "right"
        if wanted:
            ud = wanted
            requested_directions = {wanted}
    if negated:
        denied = any(cue in s for cue in negated_cues)
        denied_direction = _direction(" ".join(negated_cues))
        if not contrast and (not action_directions or denied_direction is None or denied_direction in action_directions or denied):
            return None, "用户明确否定了该动作"
    spin_requested = any(x in s for x in _SPIN) and not any(x in s for x in (*_LEFT, *_RIGHT))
    if action_directions:
        if not requested_directions:
            return None, "动作方向未被本轮请求授权"
        if spin_requested:
            explicit = requested_directions - {"left", "right"}
            if not action_directions.issubset({"left", "right"} | explicit) or not explicit.issubset(action_directions):
                return None, "动作方向与本轮请求不一致"
        elif action_directions != requested_directions:
            return None, "动作方向与本轮请求不一致"
    # Reject ambiguous motion, while allowing clear gesture requests and ordinary salutations.
    moving = bool(action_directions) or any(
        isinstance(frame, Mapping) and isinstance(frame.get("tracks"), Mapping)
        and any(float(frame["tracks"].get(k, 0) or 0) != 0 for k in ("linear", "turn"))
        for frame in action.get("keyframes", [])
    )
    if moving and not requested_directions and any(x in track_s for x in (*_FORWARD, *_BACK, *_LEFT, *_RIGHT)):
        return None, "动作方向有歧义"
    if moving and not any(x in track_s for x in (*_FORWARD, *_BACK, *_LEFT, *_RIGHT, *_SPIN, "转弯", "走", "移动", "开")) and not _head_yaw_request(s):
        return None, "本轮没有明确授权移动"
    # Joint movement requires a body-part request, and denied body-part requests
    # must not be authorized just because the retrieved action has another name.
    joint_cues = {
        "left_arm_abduct": ("左手", "左臂", "左胳膊"), "left_arm_lift": ("左手", "左臂", "左胳膊"),
        "right_arm_abduct": ("右手", "右臂", "右胳膊"), "right_arm_lift": ("右手", "右臂", "右胳膊"),
        "head_lift": ("头", "抬头", "低头"),
    }
    active_joints = _active_action_joints(action)
    if active_joints:
        greeting = any(x in s for x in ("你好", "您好", "嗨", "hello", "早上好", "晚上好"))
        expressive = any(x in s for x in ("开心", "高兴", "欢迎", "谢谢", "再见", "难过", "沮丧", "伤心"))
        both_arms = any(x in s for x in ("雙手", "双手", "双臂", "两只手", "两手"))
        left_requested = any(x in s for x in ("左手", "左臂", "左胳膊"))
        right_requested = any(x in s for x in ("右手", "右臂", "右胳膊"))
        requested_joints: set[str] = set()
        arm_lift_intent = any(x in s for x in ("抬", "举", "举手", "举高"))
        arm_spread_intent = any(x in s for x in ("张开", "展开", "打开"))
        wave_intent = any(x in s for x in ("挥手", "招手", "挥挥左手", "挥挥右手"))
        for side, selected in (("left", left_requested or both_arms),
                               ("right", right_requested or both_arms)):
            if not selected:
                continue
            if arm_lift_intent:
                requested_joints.add(f"{side}_arm_lift")
            if arm_spread_intent:
                requested_joints.add(f"{side}_arm_abduct")
            if wave_intent and not _is_builtin_action(action, "wave"):
                requested_joints.update(j for j in active_joints if j.startswith(f"{side}_arm_"))
        pitch_requested = any(x in s for x in (
            "抬头", "抬起头", "把头抬起来", "头抬起来", "把头抬高", "低头", "低下头",
            "仰起脸", "把脸朝上", *_NOD))
        if pitch_requested:
            requested_joints.add("head_lift")
        yaw_request = _head_yaw_request(s)
        if yaw_request:
            requested_joints.add("head_yaw")
        generic_arms = any(x in s for x in ("胳膊", "手臂", "举手", "抬手", "举高")) or bool(re.search(
            r"(?:手|臂|胳膊).{0,4}(?:抬|举|升)|(?:抬|举|升).{0,4}(?:手|臂|胳膊)", s))
        if generic_arms and not (left_requested or right_requested or both_arms):
            active_sides = {"left" if j.startswith("left_arm_") else "right"
                            for j in active_joints if j.startswith(("left_arm_", "right_arm_"))}
            if len(active_sides) == 1:
                side = next(iter(active_sides))
                prefix = f"{side}_arm_"
                if arm_lift_intent:
                    requested_joints.update(j for j in active_joints if j.startswith(prefix) and j.endswith("_lift"))
                if arm_spread_intent:
                    requested_joints.update(j for j in active_joints if j.startswith(prefix) and j.endswith("_abduct"))
        if wave_intent:
            if _is_builtin_action(action, "wave") and not left_requested and not right_requested:
                expected = {j for f in action_model.builtin_actions()["wave"]["keyframes"]
                            for j, v in f.get("joints", {}).items() if v != action_model.JOINT_NEUTRAL}
                requested_joints.update(expected)
            else:
                if left_requested or right_requested:
                    if left_requested:
                        requested_joints.update(j for j in active_joints if j.startswith("left_arm_"))
                    if right_requested:
                        requested_joints.update(j for j in active_joints if j.startswith("right_arm_"))
                else:
                    sides = {"left" if j.startswith("left_arm_") else "right"
                             for j in active_joints if j.startswith(("left_arm_", "right_arm_"))}
                    if len(sides) == 1:
                        side = next(iter(sides))
                        requested_joints.update(j for j in active_joints if j.startswith(side + "_arm_"))
        if any(x in s for x in _NOD):
            requested_joints.add("head_lift")
        if _is_builtin_action(action, "wave") and greeting:
            expected = {j for f in action_model.builtin_actions()["wave"]["keyframes"]
                        for j, v in f.get("joints", {}).items() if v != action_model.JOINT_NEUTRAL}
            requested_joints.update(expected)
        expressive_builtin = next((name for name in ("happy", "sad")
                                   if _is_builtin_action(action, name)), None)
        if expressive and expressive_builtin:
            expected = {j for f in action_model.builtin_actions()[expressive_builtin]["keyframes"]
                        for j, v in f.get("joints", {}).items() if v != action_model.JOINT_NEUTRAL}
            requested_joints.update(expected)
        if active_joints and not active_joints.issubset(requested_joints):
            extras = ", ".join(sorted(active_joints - requested_joints))
            return None, "没有明确授权该关节动作" + (f"：{extras}" if extras else "")
        active_left = any(j.startswith("left_arm_") for j in active_joints)
        active_right = any(j.startswith("right_arm_") for j in active_joints)
        left_denied = any(re.search(re.escape(n) + r"[^，。；]{0,8}" + re.escape(c), s)
                          for n in _NEG for c in ("左手", "左臂", "左胳膊"))
        right_denied = any(re.search(re.escape(n) + r"[^，。；]{0,8}" + re.escape(c), s)
                           for n in _NEG for c in ("右手", "右臂", "右胳膊"))
        head_denied = any(re.search(re.escape(n) + r"[^，。；]{0,8}" + re.escape(c), s)
                          for n in _NEG for c in ("头", "脸", "抬头", "低头"))
        if ((active_left and left_denied) or (active_right and right_denied)
                or ("head_lift" in active_joints and head_denied)):
            return None, "用户明确否定了该关节动作"
    missing_channels = _intent_channel_mismatches(str(text or ""), action)
    if missing_channels:
        return None, "动作方案未覆盖请求通道：" + ", ".join(missing_channels)
    # If user specifically negates a gesture, reject it. Known builtin labels/names are useful cues.
    gestures = {"wave": ("挥手", "招手"), "nod": _NOD, "shake_head": ("摇头",)}
    for name, cues in gestures.items():
        if name in label and any(c in s for c in cues) and any(n + c in s for n in _NEG for c in cues):
            return None, "用户明确否定了该动作"
    return action, ""
