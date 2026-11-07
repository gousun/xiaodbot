"""Topic aliases for deterministic, read-only user-fact recall.

Aliases classify the kind of fact being asked about; they contain no user
values (names, dates, locations, or preferences).
"""
from __future__ import annotations

import re
from typing import Any


FACT_TOPICS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("vehicle_plate", "车牌信息", ("车牌号码", "车牌号", "车牌", "牌照", "车号")),
    ("phone_tail", "手机尾号", ("手机尾号", "电话尾号", "手机号后四位", "手机后四位", "电话号码尾号")),
    ("phone", "联系电话", ("手机号码", "电话号码", "手机号", "联系电话", "电话", "手机")),
    ("birthday", "生日", ("出生日期", "出生年月日", "生日", "哪天出生", "我生日")),
    ("birth_year", "出生年份", ("出生年份", "出生年", "哪年出生")),
    ("community", "居住小区", ("小区", "社区", "楼栋", "门牌")),
    ("city", "居住城市", ("居住城市", "所在城市", "哪个城市", "哪个市", "城市")),
    ("residence_floor", "居住楼层", ("住几楼", "住在几楼", "住几层", "住在几层", "楼层")),
    ("cat_breed", "猫的品种", ("猫是什么品种", "猫咪是什么品种", "猫的品种", "猫咪品种", "猫品种")),
    ("dog_breed", "狗的品种", ("狗是什么品种", "狗狗是什么品种", "狗的品种", "狗狗品种", "狗品种")),
    ("cat_name", "猫的名字", ("猫咪叫什么", "猫咪名字", "猫的名字", "猫叫什么", "猫叫", "我家猫")),
    ("dog_name", "狗的名字", ("狗狗叫什么", "狗狗名字", "狗的名字", "狗叫什么", "狗叫", "我家狗")),
    ("pet_name", "宠物名字", ("宠物名字", "宠物叫什么", "宠物的名字", "宠物叫")),
    ("english_name", "英文名", ("英文名字", "英文名", "英语名字", "english name")),
    ("chinese_name", "中文名", ("中文名字", "中文名")),
    ("nickname", "昵称", ("昵称", "绰号", "怎么称呼")),
    ("user_name", "姓名", ("我的名字", "我叫什么", "姓名", "名字")),
    ("age", "年龄", ("年龄", "几岁", "多大", "今年几岁", "现在几岁", "多少岁", "今年多大", "我今年")),
    ("hometown", "家乡", ("老家", "家乡", "故乡", "老家在哪")),
    ("address", "住址", ("住址", "家庭地址", "地址", "住哪", "住在哪里", "家在哪")),
    ("country", "国家", ("国家", "哪个国家")),
    ("province", "省份", ("省份", "哪个省")),
    ("district", "区县", ("区县", "哪个区", "哪个县")),
    ("gender", "性别", ("性别", "男生还是女生")),
    ("pronouns", "人称代词", ("代词", "人称代词")),
    ("favorite_color", "喜欢的颜色", ("最喜欢的颜色", "喜欢什么颜色", "偏爱的颜色", "喜欢的颜色", "颜色偏好")),
    ("lucky_number", "幸运数字", ("幸运数字", "我的幸运数", "幸运数是多少")),
    ("favorite_number", "喜欢的数字", ("最喜欢的数字", "最喜欢数字", "喜欢的数字", "喜欢数字", "偏爱的数字", "最喜欢什么数字")),
    ("favorite_food", "喜欢的食物", ("最喜欢的食物", "喜欢吃什么", "喜欢吃哪些食物", "喜欢哪些食物", "喜欢的食物", "偏爱的食物", "喜欢的菜", "最喜欢的菜", "最爱吃什么菜", "最爱吃的菜", "爱吃什么菜")),
    ("favorite_drink", "喜欢的饮料", ("最喜欢的饮料", "最爱喝", "爱喝什么", "爱喝", "最爱喝什么", "喜欢喝什么", "喜欢的饮料")),
    ("favorite_fruit", "喜欢的水果", ("最喜欢的水果", "喜欢的水果", "喜欢吃什么水果", "喜欢什么水果", "喜欢哪种水果", "喜欢吃哪种水果", "爱吃什么水果", "爱吃哪种水果", "偏爱什么水果", "偏爱哪种水果")),
    ("favorite_snack", "喜欢的零食", ("最喜欢的零食", "喜欢的零食", "爱吃的零食")),
    ("favorite_animal", "喜欢的动物", ("最喜欢的动物", "喜欢的动物")),
    ("favorite_movie", "喜欢的电影", ("最喜欢的电影", "喜欢的电影", "电影偏好")),
    ("favorite_tv", "喜欢的电视剧", ("最喜欢的电视剧", "喜欢的电视剧", "喜欢看什么电视剧", "喜欢哪个电视剧", "喜欢的节目", "追剧", "看剧", "喜欢看剧")),
    ("favorite_music", "喜欢的音乐", ("最喜欢的音乐", "喜欢的音乐", "音乐偏好")),
    ("favorite_singer", "喜欢的歌手", ("最喜欢的歌手", "喜欢的歌手", "喜欢哪个歌手", "喜欢什么歌手", "最爱哪个歌手", "喜欢歌手")),
    ("favorite_book", "喜欢的书", ("最喜欢的书", "喜欢的书", "喜欢读什么")),
    ("favorite_game", "喜欢的游戏", ("最喜欢的游戏", "喜欢的游戏", "游戏偏好")),
    ("favorite_sport", "喜欢的运动", ("最喜欢的运动", "喜欢的运动", "运动偏好")),
    ("hobby", "兴趣爱好", ("兴趣爱好", "爱好", "平时喜欢做什么")),
    ("occupation", "职业", ("职业", "工作是什么", "做什么工作", "从事什么工作", "做哪行", "什么工作")),
    ("company", "公司", ("公司", "单位")),
    ("school", "学校", ("学校", "毕业院校")),
    ("major", "专业", ("专业", "所学专业")),
    ("allergy", "过敏信息", ("过敏", "过敏原")),
    ("dietary_restriction", "饮食禁忌", ("饮食禁忌", "忌口", "不能吃什么")),
    ("fear", "害怕的事物", ("害怕什么", "恐惧", "怕什么", "最怕什么", "最害怕什么")),
    ("aversion", "讨厌的事物", ("最讨厌什么", "讨厌什么", "最讨厌的事物", "讨厌的事物")),
    ("goal", "目标计划", ("目标", "计划", "打算", "长期打算", "明年打算", "明年计划", "明年有什么打算")),
    ("timezone", "时区", ("时区", "所在时区")),
    ("wake_time", "起床时间", ("起床时间", "几点起床", "每天几点起床", "几点起", "起床")),
    ("sleep_time", "睡觉时间", ("睡觉时间", "几点睡觉", "每天几点睡觉", "几点睡", "睡觉")),
    ("language", "常用语言", ("常用语言", "语言偏好", "说什么语言")),
    ("reply_style", "回复风格", ("回复风格", "说话风格", "表达偏好")),
    ("instrument_learning", "近期学习的乐器", ("最近学什么乐器", "最近学的乐器", "最近学乐器", "最近在学什么乐器", "正在学什么乐器", "学乐器", "乐器学习")),
    ("family_member_name", "亲属姓名", ("亲属姓名", "家人名字", "爸爸", "妈妈", "哥哥", "姐姐", "弟弟", "妹妹", "伴侣", "孩子")),
    ("computer_brand", "电脑品牌", ("电脑品牌", "笔记本品牌", "电脑是什么牌子", "电脑牌子", "电脑是")),
    ("workstation", "工位信息", ("工位", "办公座位", "座位号")),
    ("glasses_prescription", "眼镜度数", ("眼镜度数", "近视多少度", "左右眼度数", "镜片度数", "眼镜多少度")),
    ("delivery_storage", "快递存放位置", ("快递存放", "快递放哪", "快递放在哪里", "快递放", "包裹放哪", "快递柜")),
    ("business_travel", "出差安排", ("出差安排", "最近出差", "出差去哪", "出差去哪里", "出差")),
)

_BY_SLOT = {slot: (title, aliases) for slot, title, aliases in FACT_TOPICS}


def normalize_topic_text(value: Any) -> str:
    return re.sub(r"[\s\W_]+", "", str(value or "").lower(), flags=re.UNICODE)


def topic_for_text(value: Any) -> str | None:
    """Return the most specific matching topic slot, if known."""
    text = normalize_topic_text(value)
    if not text:
        return None
    # Alias order encodes specificity: phone-tail before phone, child-name
    # before generic name, and community before generic address.
    for slot, _title, aliases in FACT_TOPICS:
        if any(normalize_topic_text(alias) in text for alias in aliases):
            return slot
    return None


def topics_in_text(value: Any) -> list[str]:
    """Return all matching slots in the module's specificity order."""
    text = normalize_topic_text(value)
    if not text:
        return []
    return [slot for slot, _title, aliases in FACT_TOPICS
            if any(normalize_topic_text(alias) in text for alias in aliases)]


def statement_topics(value: Any) -> list[str]:
    """Return explicit topic aliases plus narrow, value-agnostic structures."""
    raw = str(value or "")
    text = normalize_topic_text(raw)
    topics = topics_in_text(raw)
    # Deliberately narrow self-name form. Free-form "我叫你去做" commands and
    # other pronoun objects are not personal-name evidence.
    explicit_name = re.fullmatch(
        r"\s*我叫\s*([A-Za-z][A-Za-z'-]{1,29}|[\u4e00-\u9fff]{2,4})\s*[。.!！?？]?\s*",
        raw,
    )
    if explicit_name:
        candidate = explicit_name.group(1)
        if not candidate.startswith(
            ("大家", "他们", "她们", "你们", "自己", "你", "他", "她", "它",
             "去", "做", "作", "帮", "拿", "说", "别", "不要")
        ):
            topics.append("user_name")
    if re.search(r"(?:今年|现在|已经)?[0-9一二三四五六七八九十百零两]+岁", text):
        topics.append("age")
    # Self-reported residence without an explicit district/unit may describe a
    # city. Floors, office stations, and named dwellings are kept in their own
    # scopes and never silently mapped to city.
    residence = re.search(r"(?:我|本人)(?:现在|目前)?(?:住在|住于)([^，,。；;！？!?]+)", raw)
    if residence:
        tail = residence.group(1)
        specific_place = re.search(r"(?:\d+|[一二三四五六七八九十百]+)?(?:楼|层|室|小区|社区|单元|栋|幢|工位|办公室|公司|宿舍|房间|街|路|门牌)", tail)
        if specific_place:
            if re.search(r"(?:\d+|[一二三四五六七八九十百]+)?(?:楼|层)", tail):
                topics.append("residence_floor")
        elif not any(topic in topics for topic in ("community", "address", "workstation")):
            topics.append("city")
    # Role suffixes identify a job declaration without listing job values.
    if re.search(r"我(?:是|目前是|现在是)(?:一名|一个)?[\w\u4e00-\u9fff·]{1,20}(?:工程师|教师|老师|医生|律师|设计师|研究员|经理|程序员|学生|护士)", raw):
        topics.append("occupation")
    if re.search(r"(?:我|本人).{0,5}(?:喜欢喝|最爱喝|最喜欢喝|爱喝|更爱喝)[^？?，,。；;]+", raw):
        topics.append("favorite_drink")
    # Value-agnostic self preference structure; a family member may be the
    # source of the dish (e.g. cooking), not the subject of the fact.
    if re.search(r"(?:我|本人).{0,5}(?:最爱吃|最喜欢吃|偏爱吃)[^？?，,。；;]+", raw):
        topics.append("favorite_food")
    if re.search(
        r"(?:^|[，,、；;：:])\s*(?:我|本人)(?:现在|最)?(?:喜欢|偏爱|爱吃|最爱吃|最喜欢吃)"
        r"[^？?，,。；;]*(?:蓝莓|草莓|树莓|覆盆子|黑莓|桑葚|蔓越莓|葡萄|苹果|香蕉|橙子|橘子|柑橘|西瓜|桃子?|梨子?|芒果|菠萝|凤梨|猕猴桃|奇异果|樱桃|车厘子|荔枝|龙眼|榴莲|火龙果|柚子|柠檬|哈密瓜)",
        raw,
    ):
        topics.append("favorite_fruit")
    if re.search(r"(?:我|本人)(?:最)?(?:害怕|怕)[^？?，,。；;]+", raw):
        topics.append("fear")
    if re.search(r"(?:我|本人).{0,3}(?<!不)(?:最讨厌|讨厌)[^？?，,。；;]+", raw):
        topics.append("aversion")
    if re.search(r"(?:我|本人)(?:最近|这阵子)?(?:开始|正在|在)?学[^？?，,。；;]*(?:乐器|琴)", raw):
        topics.append("instrument_learning")
    if re.search(r"(?:我的)?(?:电脑|笔记本)(?:品牌)?是", raw):
        topics.append("computer_brand")
    if re.search(r"(?:我|本人).{0,5}(?:眼镜|镜片).{0,4}(?:度数|近视)", raw):
        topics.append("glasses_prescription")
    if re.search(r"(?:我|本人).{0,8}(?:快递|包裹).{0,8}(?:放|存)", raw):
        topics.append("delivery_storage")
    if re.search(r"(?:我|本人).{0,8}(?:出差|差旅)", raw):
        topics.append("business_travel")
    if re.search(r"(?:我|本人).{0,5}(?:爸爸|妈妈|哥哥|姐姐|弟弟|妹妹|伴侣|孩子).{0,4}(?:叫|名字)", raw):
        topics.append("family_member_name")
    if re.search(r"(?:我家|我的)[^，,。；;！？!?（）()]{1,12}(?:的)?(?:品种|品类)", raw):
        topics.append("dog_breed")
    if re.search(r"(?:猫|猫咪).{0,6}(?:品种|品类)", raw):
        topics = [topic for topic in topics if topic != "cat_name"]
    if re.search(r"(?:狗|狗狗).{0,6}(?:品种|品类)", raw):
        topics = [topic for topic in topics if topic != "dog_name"]
    return list(dict.fromkeys(topics))


def topic_title(slot: str) -> str | None:
    value = _BY_SLOT.get(slot)
    return value[0] if value else None
