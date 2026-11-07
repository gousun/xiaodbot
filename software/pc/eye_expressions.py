"""Original fixed eye groups; cloud judgments select names, never render code."""
import math
from collections.abc import Mapping

EYE_GROUPS = {
    'neutral': '平静、普通闲聊；自然睁眼和眨眼。',
    'happy': '好消息、感谢或积极愉快；弯弯的笑眼。',
    'amused': '笑话、幽默或轻松逗趣；轻弹的笑眼。',
    'curious': '好奇、探索或想了解更多；大小眼和轻微侧看。',
    'surprised': '意外、惊喜或震惊；睁大双眼。',
    'comfort': '用户难过、疲惫或需要安慰；温和关切，不幸灾乐祸。',
    'sad': '明确的遗憾或悲伤场景；低垂的眼睛。',
    'sleepy': '困倦、晚安、准备休息；半闭的眼睛。',
    'thinking': '认真解释、分析或思考问题；专注侧看的眼睛。',
    'attentive': '认真倾听、关注用户；专注睁眼。',
}

def select_eye_group(entry):
    if not isinstance(entry, Mapping) or entry.get('type') != 'choice':
        return 'neutral', 0.0, 'missing_or_invalid'
    name, confidence = entry.get('choice'), entry.get('confidence')
    if (not isinstance(name, str) or name not in EYE_GROUPS or isinstance(confidence, bool) or
            not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or
            not 0 <= confidence <= 1):
        return 'neutral', 0.0, 'missing_or_invalid'
    if confidence < .35:
        return 'neutral', float(confidence), 'low_confidence'
    return name, float(confidence), 'cloud_selected'
