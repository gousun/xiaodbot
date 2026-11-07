"""Deterministic, deliberately small person and preference parser.

The parser only promotes direct user statements with an explicit person anchor.
It is not a general Chinese NLP system; ambiguous or unsupported wording is
ignored rather than guessed.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any


QUALIFIERS = ("同事", "邻居", "朋友", "同学", "室友", "同伴", "同学", "家人", "表亲", "客户", "老师", "同组成员")
_Q = "|".join(sorted(set(QUALIFIERS), key=len, reverse=True))
_SKIP = re.compile(r"[?？“”‘’「」『』\"]|假设|如果|比如|例如|引用[:：]|他说|她说|听说|可能|也许|什么|哪种|哪一个|谁|是不是|吗(?:[，。！!？?]|$)")
_CJK_NAME = r"[\u4e00-\u9fff]{2,3}"


def normalize_term(value: str) -> str:
    return unicodedata.normalize("NFKC", " ".join(str(value).split())).casefold()


def stable_entity_id(source_identity: str, turn_id: int, qualifier: str, name: str) -> str:
    raw = f"{source_identity}\0{turn_id}\0{normalize_term(qualifier)}\0{normalize_term(name)}"
    return "person-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def source_hash(row: dict[str, Any]) -> str:
    payload = "\0".join(str(row.get(key) or "") for key in
                        ("id", "role", "text", "ts", "memory_id", "outcome"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_user_text(text: str) -> list[dict[str, Any]]:
    """Return conservative event dictionaries for one user utterance."""
    text = str(text or "")
    if not text.strip() or _SKIP.search(text):
        return []
    events: list[dict[str, Any]] = []
    intro_pattern = re.compile(rf"(?:我的|我)(?P<q>{_Q})(?P<n>{_CJK_NAME}?)(?=(?:是|叫|喜欢|不喜欢|最喜欢|和|以及|、|，|,|。|；|$))")
    reverse_pattern = re.compile(rf"(?P<n>{_CJK_NAME}?)是(?:我的|我)(?P<q>{_Q})")
    identity_matches = list(intro_pattern.finditer(text))
    identity_matches.extend(reverse_pattern.finditer(text))
    for identity in identity_matches:
        events.append({"kind": "introduce", "name": identity.group("n"), "qualifier": identity.group("q"),
                       "text": identity.group(0), "start": identity.start(), "end": identity.end()})

    aliases = re.finditer(rf"(?P<a>{_CJK_NAME}?)就是(?:(?:我的|我|这位|那位))?(?:(?P<q>{_Q}))?(?P<n>{_CJK_NAME}?)(?![\u4e00-\u9fff])", text)
    for alias in aliases:
        if alias.group("a") != alias.group("n"):
            events.append({"kind": "alias", "alias": alias.group("a"),
                           "name": alias.group("n"), "qualifier": alias.group("q") or "",
                           "text": alias.group(0), "start": alias.start(), "end": alias.end()})

    # Named direct attribute statement. Avoid unknown entities and questions;
    # the index resolver later requires a known, scoped identity.
    attr_pattern = re.compile(rf"(?:我的|我)?(?P<q>{_Q})?(?P<n>{_CJK_NAME}?)(?:(?:现在|其实|确实)|最)?(?P<neg>不)?喜欢(?P<v>[^，。！？?？；;\s]{{1,20}})")
    attr_matches = list(attr_pattern.finditer(text))
    # In a comma-separated user utterance, an omitted subject in the next
    # preference clause inherits only the single explicit person in that utterance.
    people = {(m.group("n"), m.group("q")) for m in identity_matches}
    people.update((m.group("n"), m.group("q") or "") for m in attr_matches)
    person, qualifier = next(iter(people)) if len(people) == 1 else (None, "")
    spans = [(m.start(), m.end()) for m in attr_matches]
    for attr in attr_matches:
        value = attr.group("v").strip("的了")
        if value:
            neg = bool(attr.group("neg"))
            corrected = bool(re.search(r"更正|改成|其实|现在", text))
            fruit = {"苹果", "梨", "桃子", "葡萄", "草莓", "芒果", "香蕉", "橙子", "西瓜", "樱桃", "蓝莓", "猕猴桃"}
            events.append({"kind": "attribute", "name": attr.group("n"),
                           "qualifier": attr.group("q") or "", "topic": "preference",
                           "value": value, "object_value": value, "scope": "preference:" +
                           ("fruit" if "水果" in attr.group(0) or value in fruit else "food" if re.search(r"吃|食物|蔬菜|咖啡|茶|饮料", attr.group(0)) else "general"),
                           "cardinality": "multi", "negated": neg, "correction": corrected,
                           "text": attr.group(0), "start": attr.start(), "end": attr.end()})

    residence_pattern = re.compile(
        rf"(?P<leading>20\d{{2}}年\d{{1,2}}月(?:\d{{1,2}}日)?|去年|上个月|上周)?"
        rf"(?:我的|我)?(?P<q>{_Q})?(?P<n>{_CJK_NAME}?)(?P<cue>现在|去年|上个月|上周|20\d{{2}}年\d{{1,2}}月(?:\d{{1,2}}日)?)?"
        rf"(?P<verb>搬到|搬去了|住在|居住在)(?P<v>[^，。！？?？；;\s]{{2,16}})"
    )
    for loc in residence_pattern.finditer(text):
        value = loc.group("v").strip("的了")
        if value:
            events.append({"kind": "attribute", "name": loc.group("n"), "qualifier": loc.group("q") or "",
                "topic": "residence", "value": value, "object_value": value, "scope": "residence",
                "cardinality": "single", "negated": False, "correction": bool(loc.group("cue") == "现在"),
                "text": loc.group(0), "start": loc.start(), "end": loc.end()})

    # Only explicit completed/past events are indexed. The topic retains the
    # original event wording, so a past visit cannot become a current location.
    experience_pattern = re.compile(
        rf"(?P<time>昨天|前天|上周(?:末)?|去年|上个月|前几天|刚才|刚刚)?\s*"
        rf"(?:(?:我的|我))?(?P<q>{_Q})?(?P<n>{_CJK_NAME}?)"
        rf"(?P<marker>已经|曾经|刚刚)?"
        rf"(?P<verb>参加|去|完成|做完|见|拜访|旅行|组织|举办|获得)"
        rf"(?P<aspect>了|过)?(?P<rest>[^。！？?？；;\n]*)"
    )
    for event in experience_pattern.finditer(text):
        if re.search(r"明天|后天|下周|下个月|未来|计划|打算|准备|将要", text):
            continue
        time_cue = event.group("time")
        marker = event.group("marker")
        aspect = event.group("aspect")
        if not (time_cue or marker or aspect):
            continue
        if not event.group("rest").strip() and not aspect:
            continue
        # Keep the exact source clause, including its explicit past cue.
        start = event.start("time") if time_cue else event.start("n")
        end = event.end()
        while end > start and text[end - 1] in " ，,。；;":
            end -= 1
        events.append({"kind": "experience", "name": event.group("n"),
                       "qualifier": event.group("q") or "", "topic": "experience",
                       "value": text[start:end], "negated": False, "correction": False,
                       "text": text[start:end], "start": start, "end": end})
    if person:
        bare_patterns = ((re.compile(r"(?P<neg>不)?喜欢(?P<v>[^，。！？?？；;\s]{1,20})"), False),
                         (re.compile(r"不吃(?P<v>[^，。！？?？；;\s]{1,20})"), True))
        for pattern, force_negative in bare_patterns:
            for bare in pattern.finditer(text):
                if any(a <= bare.start() < b for a, b in spans):
                    continue
                value = bare.group("v").strip("的了")
                if value:
                    literal = bare.group(0)
                    fruit = {"苹果", "梨", "桃子", "葡萄", "草莓", "芒果", "香蕉", "橙子", "西瓜", "樱桃", "蓝莓", "猕猴桃"}
                    events.append({"kind": "attribute", "name": person, "qualifier": qualifier,
                                   "topic": "preference", "value": value, "object_value": value,
                                   "scope": "preference:fruit" if value in fruit else "preference:general", "cardinality": "multi",
                                   "negated": force_negative or bool(bare.groupdict().get("neg")),
                                   "correction": bool(re.search(r"更正|改成|其实|现在", text)),
                                   "text": literal, "start": bare.start(), "end": bare.end()})

    # Exact object replacement form: "把陈禾喜欢苹果更正为喜欢橙子".
    replacement = re.compile(rf"把(?P<n>{_CJK_NAME})喜欢(?P<old>[^，。！？?？；;\s]+?)更正为(?:喜欢)?(?P<new>[^，。！？?？；;\s]+)")
    for match in replacement.finditer(text):
        events = [event for event in events if not (event.get("kind") == "attribute" and
                  match.start() <= event["start"] < match.end())]
        common = {"kind": "attribute", "name": match.group("n"), "qualifier": "", "topic": "preference",
                  "scope": "preference:fruit" if match.group("old") in {"苹果", "梨", "桃子", "葡萄", "草莓", "芒果", "香蕉", "橙子", "西瓜", "樱桃", "蓝莓", "猕猴桃"} else "preference:general",
                  "cardinality": "multi", "correction": True, "text": match.group(0),
                  "start": match.start(), "end": match.end()}
        events.append({**common, "value": match.group("old"), "object_value": match.group("old"), "negated": True})
        events.append({**common, "value": match.group("new"), "object_value": match.group("new"), "negated": False,
                       "replaces_value": match.group("old")})

    # Natural omitted-subject form: "陈禾不再喜欢苹果，改喜欢橙子".
    omitted_subject_replacement = re.compile(
        rf"(?P<n>{_CJK_NAME})(?:不再喜欢|不喜欢)(?P<old>[^，。！？?？；;\s]+)[，,；]\s*改(?:成|为)?(?:喜欢)?(?P<new>[^，。！？?？；;\s]+)"
    )
    for match in omitted_subject_replacement.finditer(text):
        events = [event for event in events if not (event.get("kind") == "attribute" and
                  match.start() <= event["start"] < match.end())]
        fruit = {"苹果", "梨", "桃子", "葡萄", "草莓", "芒果", "香蕉", "橙子", "西瓜", "樱桃", "蓝莓", "猕猴桃"}
        old_scope = "preference:fruit" if match.group("old") in fruit else "preference:general"
        new_scope = "preference:fruit" if match.group("new") in fruit else "preference:general"
        common = {"kind": "attribute", "name": match.group("n"), "qualifier": "", "topic": "preference",
                  "cardinality": "multi", "correction": True, "text": match.group(0),
                  "start": match.start(), "end": match.end()}
        events.append({**common, "value": match.group("old"), "object_value": match.group("old"),
                       "scope": old_scope, "negated": True})
        events.append({**common, "value": match.group("new"), "object_value": match.group("new"),
                       "scope": new_scope, "negated": False, "replaces_value": match.group("old")})

    retracts = re.finditer(rf"(?:忘记|撤回|删除)(?:一下)?(?:(?P<q>{_Q}))?(?P<n>{_CJK_NAME}?)(?:的)?(?P<t>饮食偏好|食物偏好|水果偏好|喜好|偏好)", text)
    for retract in retracts:
        target = retract.group("t")
        exact_scope = "preference:fruit" if "水果" in target else None
        events.append({"kind": "retract", "name": retract.group("n"),
                       "qualifier": retract.group("q") or "", "topic": "preference",
                       "scope": exact_scope, "ambiguous": exact_scope is None,
                       "text": retract.group(0), "start": retract.start(), "end": retract.end()})
    return events


def mentions(text: str, terms: list[str]) -> list[str]:
    """Find whole Chinese names/aliases; longer names block prefix matches."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    ordered = sorted({str(x) for x in terms if x}, key=lambda term: (-len(term), term))
    result: list[str] = []
    for term in ordered:
        start = 0
        while True:
            pos = text.find(term, start)
            if pos < 0:
                break
            end = pos + len(term)
            if term[-1:].isascii() and term[-1:].isalnum():
                valid = (pos == 0 or not text[pos - 1].isalnum()) and (end == len(text) or not text[end].isalnum())
            else:
                tail = text[end:]
                valid = (not tail or not ("\u4e00" <= tail[0] <= "\u9fff") or
                         tail.startswith(("喜欢", "不喜欢", "确实", "现在", "现在还", "最近还", "还", "仍然", "仍", "一直", "已经", "依旧", "仍旧", "至今", "对", "和", "各自", "分别", "都", "分别喜欢", "各自喜欢", "是谁", "是什么", "有什么", "有哪些", "有何", "参加", "经历", "上周", "昨天", "前天", "去年", "的", "怎么", "最近", "以前", "曾经", "呢", "想", "说", "吃", "来", "去", "跟", "一起", "关于", "住哪", "住在", "居住", "同事", "朋友")))
                # Chinese names are commonly followed directly by predicates
                # without a particle: "林珊不吃什么" / "陈禾见面".
                if not valid and tail.startswith(("不吃", "不喝", "见面", "见")):
                    valid = True
            if valid:
                result.append(term)
                break
            start = pos + 1
    positions = {term: text.find(term) for term in result}
    return sorted(result, key=lambda term: (positions[term], -len(term), term))


def parse_relation_text(text: str) -> list[dict[str, Any]]:
    """Extract only explicit named binary relationship statements."""
    text = str(text or "")
    if _SKIP.search(text) or re.search(r"计划|打算|准备|可能|也许", text):
        return []
    social = "同事|朋友|同学|邻居|室友"
    negative_patterns = (
        (rf"(?P<a>{_CJK_NAME})(?:和|与)(?P<b>{_CJK_NAME})(?:不再是|不再为)(?P<r>{social})", "ceased"),
        (rf"(?P<a>{_CJK_NAME})(?:和|与)(?P<b>{_CJK_NAME})(?:从来)?不是(?P<r>{social})", "denied"),
        (rf"(?P<a>{_CJK_NAME})的(?P<r>{social})(?:从来)?不是(?P<b>{_CJK_NAME})", "denied"),
    )
    negative_events = []
    for pattern, action in negative_patterns:
        for match in re.finditer(pattern, text):
            negative_events.append({"kind": "relation", "left_name": match.group("a"),
                "right_name": match.group("b"), "relation_type": match.group("r"),
                "text": match.group(0), "start": match.start(), "end": match.end(),
                "negated": True, "relationship_action": action})
    patterns = (
        (rf"(?P<a>{_CJK_NAME})和(?P<b>{_CJK_NAME})(?:是|都是)(?P<r>同事|朋友|同学|邻居|室友)", "social"),
        (rf"(?P<a>{_CJK_NAME})与(?P<b>{_CJK_NAME})(?:是|都是)(?P<r>同事|朋友|同学|邻居|室友)", "social"),
        (rf"(?P<a>{_CJK_NAME})的(?P<r>同事|朋友|同学|邻居|室友)是(?P<b>{_CJK_NAME})", "social_reverse"),
        (rf"(?P<time>昨天|前天|上周(?:末)?|去年|上个月)?(?P<a>{_CJK_NAME})和(?P<b>{_CJK_NAME})(?P<phrase>上周|昨天|前天)?一起参加(?:了|过)?(?P<r>[^，。！？?？；;]{{1,16}})", "共同参与活动"),
        (rf"(?P<time>昨天|前天|上周(?:末)?|去年|上个月)?(?P<a>{_CJK_NAME})与(?P<b>{_CJK_NAME})(?P<phrase>上周|昨天|前天)?一起参加(?:了|过)?(?P<r>[^，。！？?？；;]{{1,16}})", "共同参与活动"),
    )
    events = []
    for pattern, rel in patterns:
        for m in re.finditer(pattern, text):
            relation = m.group("r")
            left, right = m.group("a"), m.group("b")
            if rel == "social_reverse":
                left, right, relation = m.group("a"), m.group("b"), relation
            elif rel == "共同参与活动":
                relation = "共同参与活动:" + relation.strip()
            events.append({"kind": "relation", "left_name": left, "right_name": right,
                "relation_type": relation, "text": m.group(0), "start": m.start(), "end": m.end()})
    return negative_events + events
