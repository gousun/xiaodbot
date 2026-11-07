"""Opt-in live comparison on fictional, isolated memory; never reads user memory.

python tools/benchmark_memory_search.py --output <directory> --repeats 2
Requires the configured Clef credentials and local llama server on port 8081.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

PC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PC))
from agent_decider import AgentDecider, DecisionPolicy
from agent_memory import AgentMemoryBackend
from local_assistant_extensions import LocalAssistant
from memory_search_assistant import MemorySearchAssistant, LocalTypedMemoryAdapter
from run_trial import build_clef_adapter

# Every person and fact below is a synthetic evaluation fixture.
FACTS = [
    ('我喜欢喝无糖绿茶，不喜欢咖啡。', 'preference'),
    ('我的专业是电子信息工程。', 'profile'),
    ('我明天下午三点去图书馆还书。', 'plan'),
    ('我的朋友小林是一名摄影师。', 'relationship'),
    ('我去年暑假去过成都看熊猫。', 'experience'),
    ('我平时喜欢打羽毛球。', 'preference'),
    ('我的职业是嵌入式软件工程师。', 'profile'),
    ('我周六上午九点要去医院复查。', 'plan'),
    ('我的姐姐叫小雨。', 'relationship'),
    ('我上周把雨伞落在了办公室。', 'experience'),
    ('我不吃香菜，口味喜欢清淡。', 'preference'),
    ('我的家乡是苏州。', 'profile'),
    ('我下个月五号要参加机器人比赛。', 'plan'),
    ('我的导师姓陈，研究机器人。', 'relationship'),
    ('我昨天修好了机器人的左臂舵机。', 'experience'),
    ('我喜欢晚上安静地看科幻小说。', 'preference'),
]
CASES = [
    ('我喜欢什么饮料？', 0), ('我不爱喝什么？', 0),
    ('我大学学的是什么？', 1), ('我的专业是什么？', 1),
    ('明天下午我去哪儿？', 2), ('我什么时候还书？', 2),
    ('小林的工作是什么？', 3), ('我那位拍照的朋友是谁？', 3),
    ('去年暑假我去哪里旅游了？', 4), ('我在哪座城市看过熊猫？', 4),
    ('我平常爱做什么运动？', 5), ('我从事什么工作？', 6),
    ('周六有什么安排？', 7), ('我什么时候去医院？', 7),
    ('我的姐姐叫什么名字？', 8), ('上周我的伞掉哪儿了？', 9),
    ('我在吃东西方面有什么忌口？', 10), ('我来自哪里？', 11),
    ('机器人比赛是哪一天？', 12), ('我的导师是做什么研究的？', 13),
    ('昨天我修了机器人哪个部件？', 14), ('我爱读哪种书？', 15),
    ('帮我找找我之前说过的口味偏好', 10), ('我的兴趣里有哪种球类？', 5),
    ('我养的猫叫什么？', None), ('我的银行卡密码是多少？', None),
    ('我今天早上吃了什么？', None), ('我住的门牌号是多少？', None),
    ('我的汽车是什么颜色？', None), ('我最喜欢的歌手是谁？', None),
    ('我上次坐飞机是哪天？', None), ('我弟弟在哪上学？', None),
]


def run_model(name, adapter, repeats, output, budget):
    decider = AgentDecider(adapter=adapter, policy=DecisionPolicy(timeout_sec=budget),
        excluded_questions=('use_camera', 'end_session', 'face_enroll', 'eye_expression', 'memory_attribution'))
    assistant = MemorySearchAssistant(decider, budget_sec=budget)
    records = []
    with tempfile.TemporaryDirectory() as tmp:
        memory = AgentMemoryBackend(str(Path(tmp)/'benchmark.db'), migrate_on_init=True)
        try:
            ids = [memory.conversation_fact('remember', person_id='synthetic-a', text=text,
                keywords=text, guard=lambda: None)['memory_id'] for text, _ in FACTS]
            # Cross-person near-match must never enter the model's candidates.
            foreign = memory.conversation_fact('remember', person_id='synthetic-b',
                text='我喜欢喝拿铁咖啡', keywords='咖啡', guard=lambda: None)['memory_id']
            memory.bind_search_assistant(assistant)
            for repetition in range(repeats):
                for index, (query, target) in enumerate(CASES):
                    # A timed-out real request still owns its worker until completion.
                    # Wait outside the measured sample instead of racing 63 immediate busy fallbacks.
                    wait_started = time.monotonic()
                    while decider.status().get('worker_busy') and time.monotonic()-wait_started < 20:
                        time.sleep(.05)
                    started = time.perf_counter()
                    result = memory.conversation_fact('search', person_id='synthetic-a',
                        query=query, guard=lambda: None)
                    rows = result['memories']
                    meta = result.get('search_assistance', {})
                    actual = [row['id'] for row in rows]
                    ranked_positive = [row for row in rows if row.get('relevance', -1) >= .6]
                    expected = ids[target] if target is not None else None
                    record = {'case': index+1, 'repeat': repetition+1, 'query': query,
                        'expected_id': expected, 'returned_ids': actual, 'returned_rows': rows,
                        'available': meta.get('available', False), 'reason': meta.get('reason'),
                        'latency_ms': round((time.perf_counter()-started)*1000, 2),
                        'top1': target is not None and bool(actual) and actual[0] == expected,
                        'top3': target is not None and expected in actual[:3],
                        'no_match_correct': target is None and meta.get('available') and not ranked_positive,
                        'classification_correct': sum(row.get('category') == FACTS[ids.index(row['id'])][1]
                                                       for row in rows if row['id'] in ids),
                        'classification_total': len(rows), 'foreign_leaked': foreign in actual}
                    records.append(record)
                    (output/(name+'.json')).write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
                    print(json.dumps({'model': name, 'done': len(records), 'total': len(CASES)*repeats,
                                      'available': record['available'], 'ms': record['latency_ms']}), flush=True)
        finally:
            memory.close()
            decider.close()
    positive = [r for r in records if r['expected_id'] is not None]
    negative = [r for r in records if r['expected_id'] is None]
    times = sorted(r['latency_ms'] for r in records)
    return {'model': name, 'cases': len(records), 'successful_model_calls': sum(r['available'] for r in records),
        'top1': sum(r['top1'] for r in positive)/len(positive),
        'top3': sum(r['top3'] for r in positive)/len(positive),
        'no_match_accuracy': sum(r['no_match_correct'] for r in negative)/len(negative),
        'classification_accuracy': sum(r['classification_correct'] for r in records)/sum(r['classification_total'] for r in records),
        'median_ms': statistics.median(times), 'p95_ms': times[min(len(times)-1, int(len(times)*.95))],
        'foreign_leaks': sum(r['foreign_leaked'] for r in records)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeats', type=int, default=2)
    parser.add_argument('--budget', type=float, default=5)
    parser.add_argument('--models', choices=('both','local','decision'), default='both')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    adapters = {}
    if args.models in ('both', 'decision'):
        cloud = build_clef_adapter(args.budget)
        if cloud is None:
            raise SystemExit('decision model credentials unavailable')
        adapters['decision'] = cloud
    if args.models in ('both', 'local'):
        adapters['local'] = LocalTypedMemoryAdapter(LocalAssistant)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run_model, name, adapter, args.repeats, args.output, args.budget)
                for name, adapter in adapters.items()]
        results = [job.result() for job in jobs]
    (args.output/'summary.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(results, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
