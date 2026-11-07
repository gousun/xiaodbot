"""Bounded numeric action diagnostics; never retain prompts or raw model bodies."""
import math
import re

JOINTS = frozenset(('left_arm_lift', 'left_arm_abduct', 'right_arm_lift',
                    'right_arm_abduct', 'head_yaw', 'head_lift'))
TRACKS = frozenset(('linear', 'turn'))
DETAIL_EVENTS = frozenset(('action.candidate', 'action.validation', 'action.dispatch', 'action.device'))

def number(value, low, high):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and low <= value <= high

def numeric_action(value):
    if not isinstance(value, dict) or not number(value.get('duration_ms'), 1, 10000):
        return None
    frames = value.get('keyframes')
    if not isinstance(frames, list) or not 1 <= len(frames) <= 32:
        return None
    clean = []
    previous = -1
    for frame in frames:
        if not isinstance(frame, dict) or not isinstance(frame.get('t'), int) or isinstance(frame['t'], bool):
            return None
        if not previous < frame['t'] <= value['duration_ms']:
            return None
        previous = frame['t']
        joints, tracks = frame.get('joints', {}), frame.get('tracks', {})
        if not isinstance(joints, dict) or set(joints) - JOINTS or not isinstance(tracks, dict) or set(tracks) - TRACKS:
            return None
        if not all(number(v, 0, 180) for v in joints.values()) or not all(number(v, -1, 1) for v in tracks.values()):
            return None
        clean.append({'t': frame['t'], 'joints': dict(joints), 'tracks': dict(tracks)})
    return {'duration_ms': value['duration_ms'], 'keyframes': clean}

def numeric_compact(value):
    if not isinstance(value, dict) or set(value) not in ({'duration_ms', 'joints', 'tracks'},{'duration_ms', 'joints', 'tracks','posture'}) or not number(value['duration_ms'], 1, 10000):
        return None
    clean = {'duration_ms': value['duration_ms']}
    if 'posture' in value:
        if value['posture'] not in ('auto','hold'):return None
        clean['posture']=value['posture']
    for key, allowed, low, high in (('joints', JOINTS, 0, 180), ('tracks', TRACKS, -1, 1)):
        curves = value[key]
        if not isinstance(curves, dict) or set(curves) - allowed:
            return None
        clean[key] = {}
        for name, points in curves.items():
            if not isinstance(points, list) or len(points) > 16:
                return None
            previous = -1
            normalized = []
            for point in points:
                if (not isinstance(point, (list, tuple)) or len(point) != 2 or
                        not isinstance(point[0], int) or isinstance(point[0], bool) or
                        not previous < point[0] <= value['duration_ms'] or not number(point[1], low, high)):
                    return None
                previous = point[0]
                normalized.append(list(point))
            clean[key][name] = normalized
    return clean

def sanitize_detail(kind, data):
    data = data if isinstance(data, dict) else {}
    clean = {}
    for key in ('seq', 'epoch', 'connection_generation', 'elapsed_ms', 'send_ms'):
        if number(data.get(key), 0, 0xffffffff):
            clean[key] = data[key]
    for key in ('model', 'status', 'stage', 'reason', 'error'):
        value = data.get(key)
        if key == 'error' and isinstance(value, str) and value not in ('none', 'queue_full', 'send_failed'):
            value = value if re.fullmatch(r'ESP_ERR_[A-Z0-9_]{1,48}', value) else 'other'
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_./:-]{1,96}', value):
            clean[key] = value
    if 'action' in data:
        clean['action'] = numeric_action(data['action'])
    if 'compact' in data:
        clean['compact'] = numeric_compact(data['compact'])
    return clean

def record_detail(row, kind, data, event_time, event_id=None):
    # Copy-on-write keeps already-returned turn snapshots stable across ACKs.
    details = dict(row.get('action_details') or {})
    slot = {'action.candidate': 'candidate', 'action.validation': 'validation',
            'action.dispatch': 'dispatch', 'action.device': 'device'}[kind]
    prior = dict(details.get(slot) or {})
    stage_rank = {'queued': 0, 'sent': 1, 'send_error': 2}
    old_seq, new_seq = prior.get('seq', -1), data.get('seq', -1)
    delayed_queue_notice = (slot == 'dispatch' and new_seq == old_seq and
        stage_rank.get(data.get('stage'), -1) < stage_rank.get(prior.get('stage'), -1))
    if not delayed_queue_notice:
        prior.update(data)
    details[slot] = prior
    timeline = list(details.get('timeline') or [])
    timeline.append({'time': event_time, 'kind': kind,
                     **{k: v for k, v in data.items() if k not in ('action', 'compact')}})
    details['timeline'] = timeline[-24:]
    if event_id is not None:
        details['last_event_id'] = event_id
    row['action_details'] = details
