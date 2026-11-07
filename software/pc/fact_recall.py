"""Read-only retrieval of personal facts from prior user conversation turns."""
from __future__ import annotations

import re
import heapq
import time
from typing import Any, Mapping

import fact_topics

_QUESTION = re.compile(
    r"[?？]|(?:什么|哪|多少|几点|几楼|几公里|几岁|几号|叫什么|是什么|怎么|告诉我|还记得|记得我|知道我|之前说)|"
    r"(?:是|为)(?:几|多少)(?:呢|呀|啊|吗|吧)?[。.!！]*$"
)
_REPORT_OR_QUOTE = re.compile(r"[“\"「『].*[”\"」』]|(?:他说|她说|有人说|听说|提到|转述|引用)")
_ASSERTION = re.compile(r"(?:是|叫|住在|住着|生日|出生|喜欢|偏爱|爱吃|常吃|喝|过敏|忌口|害怕|怕|讨厌|来自|工作|就职|就读|毕业|姓|名为|习惯|计划|打算|目标|几点|起床|睡觉|时区|常用|更喜欢|不喜欢|不吃|不能吃|追剧|乐器|品种|工位|度数|出差|快递|在)")
_NEGATED_RECALL = re.compile(r"(?:不要|别|不想|不需要|不用).{0,8}(?:记住|记|保存|回忆|告诉我)")
_NON_USER_SUBJECT = re.compile(r"(?:他|她|他们|她们|别人|朋友|同事|家人).{0,6}(?:的|生日|名字|住址|手机号)")
_ASSISTANT_SUBJECT = re.compile(r"(?:你叫什么|你的(?:生日|名字|姓名|住址|手机号)|你住哪|你几岁)")
_HYPOTHETICAL = re.compile(r"(?:如果|假如|假设|要是|万一|比如|例如|比方说)")
_UNCERTAIN_ASSERTION = re.compile(
    r"(?:可能|大概|也许|不确定|记不清|记不得|想不起来|好像|似乎|估计|猜测|应该是|不太记得)"
)
_FICTIONAL_SUBJECT = re.compile(r"(?:电影|影片|小说|故事|剧中|作品).{0,8}(?:主角|主人公|角色|人物)|(?:主角|主人公|角色|人物).{0,6}(?:生日|名字|姓名)")
_FAMILY_SUBJECT = re.compile(r"(?:我|本人)(?:的)?(?:爸爸|妈妈|父亲|母亲|哥哥|姐姐|弟弟|妹妹|兄弟|姐妹|丈夫|妻子|伴侣|儿子|女儿|孩子)(?:的)?")
_PET_SUBJECT = re.compile(r"(?:我家|我的|我养的)?(?:猫咪|猫|狗狗|狗|宠物)(?:的)?")
_FAMILY_ROLES = {
    "father": ("爸爸", "父亲", "老爸"),
    "mother": ("妈妈", "母亲", "老妈"),
    "older_brother": ("哥哥", "兄长"),
    "older_sister": ("姐姐", "姐"),
    "younger_brother": ("弟弟", "弟"),
    "younger_sister": ("妹妹", "妹"),
    "spouse": ("丈夫", "妻子", "老公", "老婆", "伴侣"),
    "child": ("儿子", "女儿", "孩子"),
}


def _family_role(text: str) -> str | None:
    found = [role for role, aliases in _FAMILY_ROLES.items()
             if any(alias in text for alias in aliases)]
    return found[0] if len(found) == 1 else None


def _family_role_constraint(query: str, statement: str) -> bool:
    if "family_member_name" not in fact_topics.topics_in_text(query):
        return True
    wanted = _family_role(query)
    return bool(wanted and _family_role(statement) == wanted)


def _breed_subject_constraint(query: str, statement: str) -> bool:
    # A named pet (e.g. "我家金毛") is a different entity from a generic dog.
    # Require that same entity in the saved evidence instead of borrowing any
    # other pet's breed.
    match = re.search(r"(?:我家|我的)([^，,。；;！？!?（）()]{1,12})(?:是什么品种|的品种是什么)", query)
    if not match:
        return True
    entity = match.group(1).strip()
    if entity in {"狗", "狗狗", "猫", "猫咪", "宠物"}:
        return True
    return fact_topics.normalize_topic_text(entity) in fact_topics.normalize_topic_text(statement)

def _subject_signature(text: str) -> tuple[str, ...]:
    """Conservative subject key used only to apply later revocation evidence."""
    role = _family_role(text)
    if role:
        return ("family", role)
    if _PET_SUBJECT.search(text):
        kind = "cat" if re.search(r"猫", text) else "dog" if re.search(r"狗", text) else "pet"
        return ("pet", kind)
    if (_NON_USER_SUBJECT.search(text)
            or re.search(r"(?:朋友|同事|家人|别人|他|她)(?:的|生日|名字|姓名)", text)):
        return ("other",)
    if _ASSISTANT_SUBJECT.search(text):
        return ("assistant",)
    return ("user",)


def _is_retraction(text: str) -> bool:
    if (not text or _REPORT_OR_QUOTE.search(text) or _HYPOTHETICAL.search(text)
            or "?" in text or "？" in text
            or re.search(r"(?:吗|么|呢)[。.!！?？]*$", text.strip())):
        return False
    # Keep question-shaped turns from revoking established evidence. A plain
    # uncertainty declaration may contain an interrogative slot ("不确定生日哪天"),
    # so permit that only when it has no question punctuation/modal ending.
    if _QUESTION.search(text) and not _UNCERTAIN_ASSERTION.search(text):
        return False
    if re.search(r"(?:不是|并非).{0,24}(?:而是|改为|更正为)", text):
        return False
    return bool(_UNCERTAIN_ASSERTION.search(text) or _UNSUPPORTED_NEGATION.search(text)
                or _NEGATIVE_PREFERENCE.search(text))


def _retraction_value(text: str) -> str | None:
    match = _NEGATIVE_PREFERENCE_VALUE.search(text)
    if not match:
        return None
    value = re.sub(r"^(?:我|自己|我自己|最|比较|太|喝|吃|的)+", "", match.group(1)).strip()
    return value or None


# A correction may establish a new positive preference and retract the old
# one in the same turn. Limit normalization to known fruit names.
_FRUIT_VALUE = r"(?:蓝莓|草莓|树莓|覆盆子|黑莓|桑葚|蔓越莓|葡萄|苹果|香蕉|橙子|橘子|柑橘|西瓜|桃子?|梨子?|芒果|菠萝|凤梨|猕猴桃|奇异果|樱桃|车厘子|荔枝|龙眼|榴莲|火龙果|柚子|柠檬|哈密瓜)"
_FRUIT_CORRECTION = re.compile(
    rf"(?:改为|改成|更正为)\s*(?:喜欢(?:的水果是)?|爱吃)?\s*({_FRUIT_VALUE})"
)


def _corrected_fruit_statement(text: str) -> str | None:
    if (not re.search(r"(?:改为|改成|更正为)", text)
            or "?" in text or "？" in text
            or _REPORT_OR_QUOTE.search(text) or _HYPOTHETICAL.search(text)
            or re.search(r"(?:不要|别|不想|不需要|朋友|同事|家人|别人|他|她).{0,12}(?:改为|改成|更正为)", text)
            or not re.search(r"(?:我|本人)", text)):
        return None
    match = _FRUIT_CORRECTION.search(text)
    return match.group(1) if match else None


_NEGATIVE_VALUE_PATTERNS = {
    "favorite_drink": re.compile(r"(?:茶|咖啡|饮料|饮品|牛奶|奶茶|果汁|汽水|可乐|啤酒|红酒|白酒|酒|水)$"),
    "favorite_movie": re.compile(r"(?:电影|影片)$"),
    "favorite_tv": re.compile(r"(?:电视剧|综艺|节目|剧)$"),
    "favorite_music": re.compile(r"(?:歌曲|音乐|乐曲)$"),
    "favorite_singer": re.compile(r"(?:歌手|乐队)$"),
    "favorite_book": re.compile(r"(?:书|小说|漫画)$"),
    "favorite_game": re.compile(r"(?:游戏)$"),
    "favorite_sport": re.compile(r"(?:运动|球)$"),
    "favorite_color": re.compile(r"(?:颜色|色)$"),
    "favorite_number": re.compile(r"(?:[0-9一二三四五六七八九十百零两]+)$"),
    "favorite_animal": re.compile(r"(?:猫|狗|动物|兔|鸟|鱼|熊猫)$"),
    "favorite_fruit": re.compile(rf"(?:水果|{_FRUIT_VALUE}|果)$"),
    "favorite_snack": re.compile(r"(?:零食|薯片|饼干|糖果|巧克力)$"),
    "favorite_food": re.compile(r"(?:食物|菜|肉|面|饭|蛋|糕|包子|饺子|火锅)$"),
}


def _negative_value_matches_topic(topic: str, statement: str, target: str | None,
                                  state: Mapping[str, Any]) -> bool:
    if topic in fact_topics.statement_topics(statement):
        return True
    if target:
        normalized = fact_topics.normalize_topic_text(target)
        if any(normalized in fact_topics.normalize_topic_text(item.get("text"))
               for item in state.get("distinct", [])):
            return True
        pattern = _NEGATIVE_VALUE_PATTERNS.get(topic)
        if pattern and pattern.search(target):
            return True
    return False


_UNSUPPORTED_NEGATION = re.compile(r"(?:不是|并非|没有|不再|从来不).{0,24}$")
_NEGATIVE_PREFERENCE = re.compile(r"(?:不喜欢|不太喜欢|不爱|不偏爱)(?!.*(?:而是|而喜欢|更喜欢))")
_MULTI_PREFERENCE = frozenset({
    "favorite_food", "favorite_drink", "favorite_number", "favorite_fruit", "favorite_snack",
    "favorite_animal", "favorite_movie", "favorite_tv", "favorite_music",
    "favorite_singer", "favorite_book", "favorite_game", "favorite_sport",
    "hobby", "fear", "aversion", "allergy", "dietary_restriction",
})
_SUPERLATIVE = re.compile(r"最(?:喜欢|爱|偏爱|害怕|怕|讨厌)")
_NEGATIVE_PREFERENCE_VALUE = re.compile(
    r"(?:不太喜欢|不喜欢|不爱|不偏爱|讨厌)(?:的)?([^，,。；;！？!?]{1,24})"
)


_SPECIFIC_TO_GENERAL = {
    "phone_tail": {"phone"},
    "english_name": {"user_name"},
    "chinese_name": {"user_name"},
    "nickname": {"user_name"},
    "cat_name": {"user_name"},
    "dog_name": {"user_name"},
    "pet_name": {"user_name"},
        "community": {"address", "city"},
    "family_member_name": {"user_name"},
}


def _prune_topics(topics: list[str]) -> list[str]:
    excluded = {general for specific in topics for general in _SPECIFIC_TO_GENERAL.get(specific, ())}
    return [topic for topic in topics if topic not in excluded]


def _query_topics(text: str) -> list[str]:
    if not text or _NEGATED_RECALL.search(text):
        return []
    topics = _prune_topics(fact_topics.topics_in_text(text))
    if not topics and re.search(r"(?:我家|我的).{1,12}(?:是什么品种|的品种是什么)", text):
        topics = ["dog_breed"]
    if not topics:
        return []
    if "family_member_name" in topics and not re.search(r"(?:叫|名字|姓名|称呼|是谁)", text):
        topics.remove("family_member_name")
    # Common conversational elliptical questions ("我生日", "我的工位")
    # carry an explicit self subject and fact slot but omit question words.
    ellipsis = bool(
        re.search(r"(?:我|我的|我家|本人)", text)
        and len(fact_topics.normalize_topic_text(text)) <= 14
        and not re.search(r"(?:是|叫|有|住在|住于|喜欢|爱喝|爱吃|出生|毕业|工作|打算|计划|起床|睡觉|学|怕|出差)", text)
    )
    if not _QUESTION.search(text) and not ellipsis:
        return []
    # Questions about another person are outside this user-fact source.
    if _NON_USER_SUBJECT.search(text):
        return []
    if _ASSISTANT_SUBJECT.search(text) and not re.search(r"(?:我|我的|我之前|我刚才)", text):
        return []
    return topics


def can_recall_user_facts(text: str) -> bool:
    """Whether the existing conservative query grammar accepts this input."""
    return bool(_query_topics(str(text or "").strip()))


def indexable_fact_topics(statement: str) -> list[str]:
    """Topics a statement can affect, including scoped multi-preference retractions."""
    text = str(statement or "")
    topics = _prune_topics(fact_topics.statement_topics(text))
    if _is_user_assertion(text) and _corrected_fruit_statement(text):
        topics.append("favorite_fruit")
    if "family_member_name" in topics and not re.search(r"(?:叫|名字|姓名|称呼|是谁)", text):
        topics.remove("family_member_name")
    if _is_retraction(text) and _NEGATIVE_PREFERENCE.search(text):
        # The value in "我不喜欢绿茶" can retract a previously classified drink
        # preference even though statement_topics deliberately ignores negations.
        topics.extend(_MULTI_PREFERENCE)
    return list(dict.fromkeys(topics))


def _is_user_assertion(text: str) -> bool:
    if (not text or "?" in text or "？" in text or _HYPOTHETICAL.search(text)
            or _UNCERTAIN_ASSERTION.search(text)
            or re.search(r"(?:吗|么|呢)[。.!！?？]*$", text.strip())):
        return False
    if (_REPORT_OR_QUOTE.search(text) or _NEGATED_RECALL.search(text)
            or _NON_USER_SUBJECT.search(text) or _FICTIONAL_SUBJECT.search(text)):
        return False
    # Conditionals can mention a first-person birthday/name without asserting it.
    if _HYPOTHETICAL.search(text):
        return False
    # Mirror the no-punctuation interrogatives recognized by _QUESTION so
    # conversational questions are never promoted into user fact evidence.
    if re.search(r"(?:什么|哪(?:天|年|里|个|种|些)?|多少|几点|几楼|几公里|几岁|几号|叫什么|是什么|怎么|(?:是|为)(?:几|多少)(?:呢|呀|啊|吗|吧)?[。.!！]*$)", text):
        return False
    corrected_fruit = _corrected_fruit_statement(text)
    if _NEGATIVE_PREFERENCE.search(text) and not corrected_fruit:
        return False
    if "aversion" in fact_topics.statement_topics(text) and re.search(r"不(?:太)?讨厌", text):
        return False
    # A bare negative fact must not replace a positive stored value. Explicit
    # corrections with a positive contrast remain available as verbatim evidence.
    if _UNSUPPORTED_NEGATION.search(text) and not re.search(r"(?:而是|改为|更正为)", text):
        return False
    topics = fact_topics.statement_topics(text)
    if "family_member_name" in topics and not re.search(r"(?:叫|名字|姓名|称呼|是谁)", text):
        topics.remove("family_member_name")
    age_form = "age" in topics and bool(re.search(r"(?:今年|现在)?[0-9一二三四五六七八九十百零两]+岁", text))
    occupational_form = "occupation" in topics and bool(re.search(
        r"我(?:是|目前是|现在是)(?:一名|一个)?[\w\u4e00-\u9fff·]{1,20}(?:工程师|教师|老师|医生|律师|设计师|研究员|经理|程序员|学生|护士)", text
    ))
    return bool(_ASSERTION.search(text) or occupational_form or age_form)


def _conversation_rows(store: Any, exclude_turn_id: int | None) -> list[dict[str, Any]]:
    reader = getattr(store, "recent_user_turns", None)
    if callable(reader):
        try:
            return list(reader(limit=600, exclude_turn_id=exclude_turn_id) or [])
        except TypeError:
            pass
    # Compatibility path for simple read-only store fakes / older MemoryStore.
    reader = getattr(store, "recent_turns", None)
    if not callable(reader):
        return []
    try:
        rows = list(reader(limit=1200) or [])
    except Exception:
        return []
    excluded = None
    try:
        excluded = int(exclude_turn_id) if exclude_turn_id is not None else None
    except (TypeError, ValueError):
        pass
    return [row for row in rows if isinstance(row, Mapping)
            and row.get("role") == "user" and row.get("id") != excluded][-600:]


def _indexed_conversation_rows(store: Any, exclude_turn_id: int | None,
                               topics: list[str], evidence_index: Any,
                               cancel_event=None, deadline=None,
                               include_recent: bool = True):
    """Merge indexed history with the optional recent fallback window."""
    try:
        indexed = evidence_index.iter_topic_rows(store, topics, exclude_turn_id=exclude_turn_id,
                                                 cancel_event=cancel_event, deadline=deadline)
    except TypeError:
        indexed = evidence_index.iter_topic_rows(store, topics, exclude_turn_id=exclude_turn_id)
    recent = _conversation_rows(store, exclude_turn_id) if include_recent else []

    def keyed(rows):
        for row in rows:
            if not isinstance(row, Mapping) or row.get("role") != "user":
                continue
            try:
                turn_id = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            yield (turn_id, dict(row))

    previous_id = None
    for turn_id, row in heapq.merge(keyed(indexed), keyed(recent), key=lambda item: item[0]):
        if turn_id != previous_id:
            yield row
            previous_id = turn_id


def recall_user_facts(text: str, store: Any,
                      exclude_turn_id: int | None = None,
                      evidence_index: Any = None, *, cancel_event=None,
                      deadline: float | None = None,
                      include_recent: bool = True,
                      diagnostics: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Return persisted user evidence relevant to a clear personal-fact query.

    Without an evidence index, the function reads at most 600 prior user turns.
    An explicitly supplied shadow index adds validated, topic-matched history
    while retaining the same recent fallback. It never writes to the store and
    copies returned values verbatim from user statements.
    """
    try:
        if diagnostics is not None:
            diagnostics.clear()
            diagnostics.update(evidence_state="unknown", retracted_topics=[])
        query = str(text or "").strip()
        if (cancel_event is not None and cancel_event.is_set()) or (deadline is not None and time.monotonic() >= deadline):
            return None
        topics = _query_topics(query)
        if not topics:
            return None
        rows = (_conversation_rows(store, exclude_turn_id) if evidence_index is None
                else _indexed_conversation_rows(store, exclude_turn_id, topics, evidence_index,
                                                cancel_event, deadline, include_recent))
        evidence: dict[str, dict[str, Any]] = {
            topic: {"latest": None, "distinct": [], "superlative": None,
                    "retracted": False}
            for topic in topics
        }
        for row in rows:
            if ((cancel_event is not None and cancel_event.is_set())
                    or (deadline is not None and time.monotonic() >= deadline)):
                return None
            if not isinstance(row, Mapping) or row.get("role") != "user":
                continue
            statement = str(row.get("text") or "").strip()
            is_assertion = _is_user_assertion(statement)
            is_retraction = _is_retraction(statement)
            corrected_fruit = _corrected_fruit_statement(statement) if is_assertion else None
            if corrected_fruit:
                is_retraction = False
            if not is_assertion and not is_retraction:
                continue
            statement_topics = set(_prune_topics(fact_topics.statement_topics(statement)))
            if corrected_fruit:
                statement_topics.add("favorite_fruit")
            # Keep facts attached to their explicit subject. A relative/pet/
            # fictional character statement must never become the user's own fact.
            if _FAMILY_SUBJECT.search(statement):
                if re.search(r"(?:生日|出生|名字|姓名|叫什么|住址|手机号|年龄)", statement):
                    query_role = _family_role(query)
                    if query_role and _family_role(statement) == query_role:
                        pass
                    else:
                        statement_topics.intersection_update(
                            {"family_member_name"} if re.search(r"(?:名字|姓名|叫|称呼)", statement) else set()
                        )
            if _PET_SUBJECT.search(statement):
                statement_topics.intersection_update({"cat_name", "dog_name", "pet_name", "cat_breed", "dog_breed"})
                if re.search(r"猫", statement):
                    statement_topics.intersection_update({"cat_name", "pet_name", "cat_breed"})
                if re.search(r"狗", statement):
                    statement_topics.intersection_update({"dog_name", "pet_name", "dog_breed"})
            if _FICTIONAL_SUBJECT.search(statement) or _HYPOTHETICAL.search(statement):
                statement_topics.clear()
            for topic in topics:
                if is_retraction:
                    state = evidence[topic]
                    target_value = (_retraction_value(statement)
                                    if topic in _MULTI_PREFERENCE and _NEGATIVE_PREFERENCE.search(statement)
                                    else None)
                    if (topic not in statement_topics
                            and not (topic in _MULTI_PREFERENCE
                                     and _NEGATIVE_PREFERENCE.search(statement)
                                     and _negative_value_matches_topic(topic, statement,
                                                                      target_value, state))):
                        continue
                    if _subject_signature(query) != _subject_signature(statement):
                        continue
                    if topic in _MULTI_PREFERENCE and _NEGATIVE_PREFERENCE.search(statement):
                        target = target_value
                        if not target:
                            # Unknown scope: discard prior certainty instead of
                            # guessing which preference the negation referred to.
                            state.update(latest=None, distinct=[], superlative=None)
                            state["retracted"] = True
                            continue
                        target = fact_topics.normalize_topic_text(target)
                        if not any(target in fact_topics.normalize_topic_text(item["text"])
                                   for item in state["distinct"]):
                            # No earlier assertion is required to recognize a
                            # same-slot denial; preserve it for downstream stale
                            # memory guards without exposing its value.
                            state["retracted"] = True
                            continue
                        state["distinct"][:] = [
                            item for item in state["distinct"]
                            if target not in fact_topics.normalize_topic_text(item["text"])
                        ]
                        if state.get("latest") and target in fact_topics.normalize_topic_text(state["latest"]["text"]):
                            state["latest"] = state["distinct"][-1] if state["distinct"] else None
                        if state.get("superlative") and target in fact_topics.normalize_topic_text(state["superlative"]["text"]):
                            state["superlative"] = None
                        state["retracted"] = not bool(state["distinct"])
                    else:
                        state.update(latest=None, distinct=[], superlative=None)
                        state["retracted"] = True
                    continue
                if not is_assertion:
                    continue
                if topic in statement_topics:
                    query_role = _family_role(query)
                    if query_role and topic != "family_member_name":
                        if (not _FAMILY_SUBJECT.search(statement)
                                or _family_role(statement) != query_role):
                            continue
                    # A concrete drink qualifier in the query narrows evidence;
                    # generic drink preferences are not sufficient substitutes.
                    drink_qualifier = None
                    if topic == "favorite_drink":
                        qualifier_match = re.search(r"(?:什么|哪种|哪个)([\u4e00-\u9fffA-Za-z0-9]{1,6})", query)
                        if qualifier_match:
                            candidate_term = qualifier_match.group(1)
                            while True:
                                old_term = candidate_term
                                for particle in ("来着", "可以吗", "好吗", "呀", "呢", "啊", "吗", "吧", "嘛", "呢吗"):
                                    if candidate_term.endswith(particle):
                                        candidate_term = candidate_term[:-len(particle)]
                                        break
                                if old_term == candidate_term:
                                    break
                            if candidate_term not in {"饮料", "饮品", "饮料类", "饮品类", "东西", "什么", "茶", "水", "酒", "果汁", "奶", "咖啡"}:
                                drink_qualifier = candidate_term
                    if drink_qualifier and fact_topics.normalize_topic_text(drink_qualifier) not in fact_topics.normalize_topic_text(statement):
                        continue
                    if topic == "family_member_name" and not _family_role_constraint(query, statement):
                        continue
                    if topic in {"cat_breed", "dog_breed"} and not _breed_subject_constraint(query, statement):
                        continue
                    item = {
                        "turn_id": row.get("id"), "ts": row.get("ts"),
                        "topic": topic, "text": statement,
                    }
                    state = evidence[topic]
                    if corrected_fruit and topic == "favorite_fruit":
                        state.update(latest=None, distinct=[], superlative=None,
                                     retracted=False)
                    state["latest"] = item
                    state["retracted"] = False
                    if _SUPERLATIVE.search(statement):
                        state["superlative"] = item
                    # Retain only the latest three distinct preferences, which
                    # exactly matches the previous reverse-scan selection.
                    distinct = state["distinct"]
                    key = fact_topics.normalize_topic_text(statement)
                    distinct[:] = [old for old in distinct
                                   if fact_topics.normalize_topic_text(old["text"]) != key]
                    distinct.append(item)
                    if len(distinct) > 3:
                        del distinct[0]

        selected: list[dict[str, Any]] = []
        broad = bool(re.search(r"哪些|有什么|都喜欢|分别|全部", query))
        for topic in topics:
            state = evidence.get(topic) or {}
            if not state.get("latest"):
                continue
            superlative_query = bool(_SUPERLATIVE.search(query))
            if superlative_query and state.get("superlative"):
                selected.append(state["superlative"])
            elif topic in _MULTI_PREFERENCE and (broad or not superlative_query
                                                  or not state.get("superlative")):
                selected.extend(state["distinct"])
            else:
                selected.append(state["latest"])
        if not selected:
            if diagnostics is not None:
                retracted = [topic for topic, state in evidence.items() if state["retracted"]]
                diagnostics.update(evidence_state="retracted" if retracted else "unknown",
                                   retracted_topics=retracted)
            return None
        selected.sort(key=lambda row: int(row.get("turn_id") or 0))
        unique: list[dict[str, Any]] = []
        seen_text: set[tuple[Any, str]] = set()
        for item in selected:
            key = (item.get("turn_id"), str(item["text"]))
            if key not in seen_text:
                seen_text.add(key)
                unique.append(item)
        ids = [int(item["turn_id"]) for item in unique if item.get("turn_id") is not None]
        titles = [fact_topics.topic_title(topic) for topic in topics
                  if any(item["topic"] == topic for item in unique)]
        if diagnostics is not None:
            selected_topics = {item["topic"] for item in unique}
            retracted = [topic for topic, state in evidence.items()
                         if state["retracted"] and topic not in selected_topics]
            diagnostics.update(evidence_state="valid", retracted_topics=retracted)
        return {
            "id": None,
            "action": None,
            "expression": None,
            "index_path": "conversation/facts",
            "title": "用户的" + "、".join(title for title in titles if title),
            "reply_text": "\n".join(item["text"] for item in unique),
            "notes": "来源 user turn IDs: " + ", ".join(str(value) for value in ids),
            "source_turn_ids": ids,
            "sources": unique,
        }
    except ValueError:
        # Source mismatch is an API contract violation; do not mask it as a miss.
        if evidence_index is not None:
            raise
        return None
    except Exception:  # noqa: BLE001 - recall is an optional read-only fallback
        return None
