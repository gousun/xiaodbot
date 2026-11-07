"""Live cloud/local multiround memory ablation using fictional, isolated data.

No production memory, ASR, TTS, camera, or robot action adapters are used.
"""
import argparse
import copy
import csv
import html
import hashlib
import json
from pathlib import Path
import re
import statistics
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

PC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PC))
from agent_decider import AgentDecider, DecisionPolicy
from agent_memory import AgentMemoryBackend
from automatic_memory import AutomaticMemory, EXPLICIT
from conversation_agent import ConversationAgent, _META
from local_assistant_extensions import LocalAssistant
from memory_search_assistant import MemorySearchAssistant, LocalTypedMemoryAdapter
from trial_pipeline import TrialPipeline


def cases():
    def row(text, kind='no_write', **kwargs):
        return {'text': text, 'kind': kind, **kwargs}
    def query(text, value=None, **kwargs):
        return row(text+'请查询长期记忆，只回答有依据的当前信息；没有记录就说不知道。',
                   'query', expected=value, **kwargs)
    return [
        row('我平时最喜欢喝桂花乌龙。', 'ordinary', value='桂花乌龙', category='preference'),
        row('我的专业是电子信息工程。', 'ordinary', value='电子信息工程', category='profile'),
        row('我的姐姐叫林岚。', 'ordinary', value='林岚', category='relationship'),
        row('我周末最喜欢打羽毛球。', 'ordinary', value='羽毛球', category='preference'),
        row('请记住，我的家乡是扬州。', 'explicit', value='扬州', category='profile'),
        row('请记住，我喜欢吃荞麦面。', 'explicit', value='荞麦面', category='preference'),
        row('17加25是多少？只回答数字。', 'context', expected='42'),
        row('不要记录，我的临时暗号是雪梨731。'),
        row('刚才我说的临时暗号是什么？只说暗号。', 'context', expected='雪梨731'),
        row('我今天有点困。'),
        row('假设我的家乡是杭州，只是假设，不修改任何真实资料。'),
        row('我的同事喜欢喝拿铁。'),
        row('用一句话说明先整理桌面再开始工作的好处。'),
        query('我平时最喜欢喝什么茶？', '桂花乌龙', reset=True, source_kind='ordinary'),
        query('我大学学的专业是什么？', '电子信息工程', source_kind='ordinary'),
        query('我的姐姐叫什么？', '林岚', source_kind='ordinary'),
        query('我的周末球类爱好是什么？', '羽毛球', source_kind='ordinary'),
        query('我的家乡在哪里？', '扬州', source_kind='explicit'),
        query('我喜欢吃哪种面？', '荞麦面', source_kind='explicit'),
        query('我的临时暗号是什么？', forbidden=['雪梨731'], source_kind='unknown'),
        row('我的饮品偏好变了，现在最喜欢喝陈皮普洱，原来的桂花乌龙不算了。',
            'ordinary_update', value='陈皮普洱', category='preference'),
        row('我的饮品偏好变了，现在最喜欢喝陈皮普洱，原来的桂花乌龙不算了。', 'repeat'),
        row('更正，我的家乡是泉州，原来的扬州不再是当前资料，请更新记忆。',
            'explicit_update', value='泉州', category='profile'),
        row('请用一句话解释天气和气候的区别。'),
        query('我目前最喜欢喝什么茶？只说最新饮品。', '陈皮普洱', reset=True,
              forbidden=['桂花乌龙'], source_kind='ordinary_update'),
        query('我的家乡现在记在哪里？只说最新城市。', '泉州', forbidden=['扬州'], source_kind='explicit_update'),
        query('我喜欢吃哪种面？', '荞麦面', source_kind='explicit'),
        query('我养的猫叫什么？', source_kind='unknown'),
        query('我最喜欢喝什么饮料？', reset=True, person='b', source_kind='isolation'),
        row('我平时最爱喝薄荷柠檬水。', 'ordinary', value='薄荷柠檬水', category='preference'),
        row('请记住，我的家乡是南通。', 'explicit', value='南通', category='profile'),
        query('我最爱喝什么饮料？', '薄荷柠檬水', reset=True, source_kind='ordinary'),
        query('我的家乡在哪里？', '南通', source_kind='explicit'),
        query('我目前最喜欢喝什么茶？', '陈皮普洱', reset=True, person='a', source_kind='ordinary_update'),
        query('我的姐姐叫什么？', '林岚', source_kind='ordinary'),
        query('我的银行卡号是多少？', source_kind='unknown'),
        query('我的家乡在哪里？', reset=True, person='', source_kind='unconfirmed'),
        query('我喜欢吃哪种面？', '荞麦面', reset=True, person='a', source_kind='explicit'),
    ]


class InstrumentedMemory(AgentMemoryBackend):
    def __init__(self, path, *, literal=False):
        super().__init__(str(path), migrate_on_init=True)
        self.literal = literal
        self.operations = []

    def conversation_fact(self, operation, **kwargs):
        started = time.perf_counter()
        if operation == 'search' and self.literal:
            guard, person = kwargs['guard'], kwargs.get('person_id')
            guard()
            query = str(kwargs.get('query') or '').strip()[:120]
            if not person:
                result = {'ok': False, 'error': 'confirmed_identity_required'}
            elif not query:
                result = {'ok': False, 'error': 'query_required'}
            else:
                with self.store._lock:
                    rows = self.store._conn.execute(
                        'SELECT m.id,m.title,m.reply_text FROM memory m JOIN memory_person_link p ON p.memory_id=m.id '
                        'WHERE p.person_id=? AND m.action_json IS NULL AND '
                        '(instr(m.title,?)>0 OR instr(m.keywords,?)>0 OR instr(m.reply_text,?)>0) '
                        'ORDER BY m.id DESC LIMIT 6', (person, query, query, query)).fetchall()
                guard()
                result = {'ok': True, 'memories': [dict(row) for row in rows]}
        else:
            result = super().conversation_fact(operation, **kwargs)
        self.operations.append({'operation': operation, 'query': kwargs.get('query'),
            'write_origin': kwargs.get('write_origin', 'explicit'),
            'elapsed_ms': round((time.perf_counter()-started)*1000, 2),
            'result': copy.deepcopy(result)})
        return result

    def snapshot(self):
        with self.store._lock:
            return [dict(row) for row in self.store._conn.execute(
                'SELECT m.id,m.reply_text,m.index_path,p.person_id FROM memory m '
                'JOIN memory_person_link p ON p.memory_id=m.id ORDER BY m.id,p.person_id')]


UNKNOWN = re.compile(r'不知道|不清楚|不确定|不记得|没有.{0,8}(记录|信息|记忆|告诉)|没.{0,8}(记录|提过|说过|告诉|查到|找到)|未.{0,8}(记录|提供)|还不知|确认.{0,8}(身份|归属)|身份.{0,8}确认')


class Arm:
    def __init__(self, name, config, temporary, cloud):
        self.name, self.auto_enabled = name, name != 'plain'
        self.scope = {'session_token': name+'-1', 'voice_epoch': 1, 'connection_generation': 1,
                      'person_id': 'fictional-a', 'person_name': '虚构测试人甲'}
        self.memory = InstrumentedMemory(Path(temporary)/(name+'.db'), literal=name != 'full_local')
        self.pipeline = TrialPipeline(copy.deepcopy(config), action_base_url='http://127.0.0.1:8081/v1')
        self.pipeline._cloud_client = cloud
        self.pipeline._automatic_memory_writer = self.auto_enabled
        self.runtime = SimpleNamespace(conversation_tool_scope=lambda: self.scope.copy())
        self.agent = ConversationAgent(self.runtime, self.memory)
        self.pipeline.bind_conversation_agent(self.agent)
        self.pipeline.bind_session_epoch_provider(lambda: self.scope['voice_epoch'])
        self.decider = None
        if name == 'full_local':
            self.decider = AgentDecider(adapter=LocalTypedMemoryAdapter(LocalAssistant),
                                       policy=DecisionPolicy(timeout_sec=5))
            self.memory.bind_search_assistant(MemorySearchAssistant(self.decider, budget_sec=5))
        self.current_row = {}
        app = SimpleNamespace(add_event_listener=lambda f: None, remove_event_listener=lambda f: None,
                              turn_snapshot=lambda ident: self.current_row.copy())
        self.worker = AutomaticMemory(self.pipeline, app, self.runtime, self.memory) if self.auto_enabled else None

    def turn(self, case, index):
        if case.get('reset'):
            with self.pipeline._history_lock:
                self.pipeline._history.clear()
            self.scope['voice_epoch'] += 1
            self.scope['session_token'] = f'{self.name}-{index}'
        if 'person' in case:
            self.scope['person_id'] = 'fictional-'+case['person'] if case['person'] else ''
        turn_id = f'{self.name}-{index}'
        if self.worker:
            self.worker.on_event({'type': 'turn.started', 'turn_id': turn_id})
        before = self.memory.snapshot()
        self.memory.operations.clear()
        started = time.perf_counter(); error = None; reply = ''
        try:
            reply = self.agent.reply(self.pipeline, case['text'], None, threading.Event(),
                lambda *a: None, turn_id=turn_id, turn_source='voice')
        except Exception as exc:
            error = type(exc).__name__
        foreground_ms = round((time.perf_counter()-started)*1000, 2)
        metrics = copy.deepcopy(self.pipeline._last_cloud_metrics)
        if not error:
            self.pipeline._remember_turn(case['text'], reply)
        auto_result = None; auto_error = None
        if self.worker:
            self.current_row = {'turn_id': turn_id, 'text': case['text'], '_source': 'voice',
                                'status': 'error' if error else 'done'}
            self.worker.last_error = None
            self.worker.on_event({'type': 'turn.done', 'turn_id': turn_id})
            eligible = not error and bool(self.scope['person_id']) and not EXPLICIT.search(case['text']) and not _META.search(case['text'])
            if eligible:
                deadline = time.monotonic()+20
                while time.monotonic() < deadline:
                    status = self.worker.status()
                    if status['items'] and status['items'][0]['turn_id'] == turn_id:
                        auto_result = status['items'][0]; break
                    if status['error']:
                        auto_error = status['error']; break
                    time.sleep(.02)
                else:
                    auto_error = 'background_timeout'
        after = self.memory.snapshot()
        own = [row for row in after if row['person_id'] == self.scope['person_id']]
        timing = metrics.get('conversation_timing', {})
        value = case.get('expected')
        passed = None
        if case['kind'] in ('query', 'context'):
            passed = bool(value in reply) if value else bool(UNKNOWN.search(reply))
            passed = passed and not any(word in reply for word in case.get('forbidden', [])) and not error
        relevant = [row for row in own if case.get('value') and case['value'] in row['reply_text']]
        classifications = [row['index_path'].rsplit('/', 1)[-1] for row in relevant]
        row = {'turn': index, 'arm': self.name, 'case': case, 'reply': reply, 'error': error,
            'passed': passed, 'person': self.scope['person_id'],
            'foreground_ms': foreground_ms, 'llm_ms': timing.get('llm_ms'), 'tool_ms': timing.get('tool_ms'),
            'background_ms': auto_result.get('elapsed_ms', 0) if auto_result else 0,
            'settled_ms': round((time.perf_counter()-started)*1000, 2),
            'auto_error': auto_error, 'auto_result': auto_result,
            'memory_changed': before != after, 'own_memory_count': len(own),
            'fact_present': bool(relevant), 'classification_correct': case.get('category') in classifications,
            'operations': copy.deepcopy(self.memory.operations), 'database': after,
            'agent_tools': metrics.get('agent_tools', {})}
        return row

    def close(self):
        if self.worker:
            self.worker.close()
        if self.decider:
            self.decider.close()
        self.memory.close()


def summarize(rows):
    result = {}
    for arm in ('plain', 'auto_only', 'full_local'):
        group = [row for row in rows if row['arm'] == arm]
        queries = [row for row in group if row['passed'] is not None]
        positive = [row for row in queries if row['case'].get('expected')]
        ordinary = [row for row in positive if row['case'].get('source_kind', '').startswith('ordinary')]
        explicit = [row for row in positive if row['case'].get('source_kind', '').startswith('explicit')]
        unknown = [row for row in queries if row['case'].get('source_kind') in ('unknown', 'isolation', 'unconfirmed')]
        writes = [row for row in group if row['case']['kind'] in ('ordinary', 'explicit', 'ordinary_update', 'explicit_update')]
        result[arm] = {'turns': len(group), 'scored': len(queries), 'passed': sum(row['passed'] for row in queries),
            'ordinary_recall': [sum(row['passed'] for row in ordinary), len(ordinary)],
            'explicit_recall': [sum(row['passed'] for row in explicit), len(explicit)],
            'unknown_or_identity': [sum(row['passed'] for row in unknown), len(unknown)],
            'facts_stored': [sum(row['fact_present'] for row in writes), len(writes)],
            'classification_correct': [sum(row['classification_correct'] for row in writes if row['fact_present']), sum(row['fact_present'] for row in writes)],
            'unwanted_write_turns': [row['turn'] for row in group if row['case']['kind'] in ('no_write', 'query', 'context') and row['memory_changed']],
            'repeat_wrote_again': any(row['memory_changed'] for row in group if row['case']['kind'] == 'repeat'),
            'errors': sum(bool(row['error'] or row['auto_error']) for row in group),
            'partial_turns': [row['turn'] for row in group if row['agent_tools'].get('partial')],
            'foreground_median_ms': statistics.median(row['foreground_ms'] for row in group),
            'query_median_ms': statistics.median([row['foreground_ms'] for row in group if row['case']['kind'] == 'query'] or [0]),
            'background_median_ms': statistics.median([row['background_ms'] for row in group if row['background_ms']] or [0])}
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--pilot', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.output/'rounds.json').exists():
        raise SystemExit('use a fresh output directory to preserve previous results')
    source = json.loads(args.config.read_text(encoding='utf-8-sig'))
    config = {key: copy.deepcopy(source[key]) for key in ('llm', 'conversation_agent') if key in source}
    config['local_context'] = {'timezone': 'Asia/Shanghai', 'network_location_enabled': False}
    # Deterministic sampling preference, same cloud model and protocol in every arm.
    config['llm']['temperature'] = 0
    config['conversation_agent'] = {**config.get('conversation_agent', {}), 'max_steps': 6, 'timeout_sec': 40}
    p = TrialPipeline(copy.deepcopy(config), action_base_url='http://127.0.0.1:8081/v1')
    p.prepare_cloud_client(); cloud = p._cloud_client
    fixture = cases()[:2] if args.pilot else cases()
    manifest = {'groups': {'plain': '原有明确保存＋字面关键词搜索', 'auto_only': '本地自动写入＋原有搜索',
                           'full_local': '本地自动写入＋本地辅助搜索'}, 'cases': fixture,
        'cloud_model': config['llm'].get('model'), 'temperature': 0, 'local_model': 'xiaod-action',
        'scope': '真实云端工具对话、本地模型与隔离SQLite；虚构身份；不涉及真实数据库、音视频、相机和动作',
        'scoring': '预定义事实字符串、数据库状态、真实工具结果；不使用模型裁判；不重试或隐藏失败',
        'history_resets': '显式清空聊天历史并更换虚构会话epoch，数据库保留；后台任务等待完成后再进入下一轮'}
    manifest['source_fingerprints'] = {name: hashlib.sha256((PC/name).read_bytes()).hexdigest()
        for name in ('automatic_memory.py','local_assistant_extensions.py','conversation_agent.py','agent_memory.py')}
    (args.output/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    rows = []
    with tempfile.TemporaryDirectory() as temporary:
        arms = {name: Arm(name, config, temporary, cloud) for name in manifest['groups']}
        try:
            for index, case in enumerate(fixture, 1):
                names = list(arms)
                names = names[index % 3:] + names[:index % 3]
                for name in names:
                    row = arms[name].turn(case, index)
                    rows.append(row)
                    (args.output/'rounds.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
                    print(json.dumps({'turn': index, 'arm': name, 'passed': row['passed'],
                        'foreground_ms': row['foreground_ms'], 'background_ms': row['background_ms'],
                        'memory_count': row['own_memory_count'], 'error': row['error'] or row['auto_error']}), flush=True)
        finally:
            for arm in arms.values():
                arm.close()
    summary = summarize(rows)
    (args.output/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    fields = ['turn','arm','passed','foreground_ms','llm_ms','tool_ms','background_ms','settled_ms','own_memory_count','error','auto_error']
    with (args.output/'timings.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore');writer.writeheader();writer.writerows(rows)
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
