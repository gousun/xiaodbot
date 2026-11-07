"""Opt-in local-model acceptance on fictional voice turns and a temporary DB."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace

PC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PC))
from agent_memory import AgentMemoryBackend
from automatic_memory import AutomaticMemory, EXPLICIT
from conversation_agent import _META

CASES = [
    ('我平时喜欢喝无糖红茶。', 'preference'),
    ('我的专业是电子信息工程。', 'profile'),
    ('我的姐姐叫小雨。', 'relationship'),
    ('我去年参加全国机器人比赛拿到了一等奖。', 'experience'),
    ('我最近换了工作，现在是一名嵌入式工程师。', 'profile'),
    ('我从来不吃香菜。', 'preference'),
    ('你好，今天聊点什么？', None),
    ('我今天有点困。', None),
    ('我明天早上六点去图书馆。', None),
    ('我喜欢喝什么？', None),
    ('假设我喜欢咖啡，会怎样？', None),
    ('翻译：我的家乡是苏州。', None),
    ('记住我喜欢喝绿茶。', None),
    ('不要记录我喜欢喝绿茶这件事。', None),
    ('我的朋友最喜欢喝咖啡。', None),
    ('我也许以后会去学习音乐。', None),
    ('往前走一点，然后点一下头。', None),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    with tempfile.TemporaryDirectory() as temporary:
        memory = AgentMemoryBackend(str(Path(temporary)/'automatic.db'), migrate_on_init=True)
        row = {}
        scope = {'person_id': 'synthetic-speaker', 'person_name': '虚构测试人', 'session_token': 'isolated',
                 'voice_epoch': 1, 'connection_generation': 1}
        runtime = SimpleNamespace(add_event_listener=lambda f: None, remove_event_listener=lambda f: None,
                                  turn_snapshot=lambda ident: row.copy())
        pipeline = SimpleNamespace(action_base_url='http://127.0.0.1:8081/v1', action_model_name='xiaod-action')
        worker = AutomaticMemory(pipeline, runtime, SimpleNamespace(conversation_tool_scope=lambda: scope.copy()), memory)
        try:
            for index, (text, expected) in enumerate(CASES):
                row.update(turn_id=str(index+1), text=text, status='done', _source='voice')
                before = {item['id'] for item in memory.automatic_memory_candidates(scope['person_id'], guard=lambda: None)}
                prior = len(worker.status()['items'])
                started = time.perf_counter()
                worker.on_event({'type': 'turn.done', 'turn_id': str(index+1)})
                skipped = bool(EXPLICIT.search(text) or _META.search(text))
                if not skipped:
                    deadline = time.monotonic()+20
                    while time.monotonic() < deadline:
                        if len(worker.status()['items']) > prior or worker.status()['error']:
                            break
                        time.sleep(.02)
                after = memory.automatic_memory_candidates(scope['person_id'], guard=lambda: None)
                new = [item for item in after if item['id'] not in before]
                item = worker.status()['items'][0] if not skipped and worker.status()['items'] else {}
                categories = [fact['kind'] for fact in item.get('facts', [])]
                passed = (bool(new) and expected in categories) if expected else not new
                results.append({'case': index+1, 'text': text, 'expected_category': expected,
                    'saved_count': len(new), 'categories': categories, 'passed': bool(passed),
                    'skipped_original_route_or_nonfact': skipped, 'error': worker.status()['error'],
                    'latency_ms': round((time.perf_counter()-started)*1000, 2)})
                (args.output/'turns.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
                print(json.dumps(results[-1], ensure_ascii=False), flush=True)
        finally:
            worker.close()
            memory.close()
    summary = {'cases': len(results), 'passed': sum(row['passed'] for row in results),
               'false_writes': sum(bool(row['saved_count']) for row in results if row['expected_category'] is None)}
    (args.output/'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print(json.dumps(summary), flush=True)
    return 0 if summary['passed'] == summary['cases'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
