"""Live, synthetic concurrency benchmark. No robot dispatch or production memory."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from local_assistant_extensions import LocalAssistant
from agent_decider import AgentDecider, DecisionPolicy
from memory_search_assistant import MemorySearchAssistant, LocalTypedMemoryAdapter
from benchmark_memory_search import FACTS


def pipeline_comparison(output, repeats):
    from trial_pipeline import TrialPipeline
    from agent_memory import AgentMemoryBackend
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        memory = AgentMemoryBackend(str(Path(tmp)/'pipeline.db'), migrate_on_init=True)
        decider = AgentDecider(adapter=LocalTypedMemoryAdapter(LocalAssistant), policy=DecisionPolicy(timeout_sec=5))
        try:
            ids = [memory.conversation_fact('remember', person_id='synthetic-a', text=text,
                guard=lambda: None, classification_hint=kind)['memory_id'] for text,kind in FACTS]
            memory.bind_search_assistant(MemorySearchAssistant(decider, budget_sec=5))
            for repeat in range(repeats):
                for mode in ('serial','parallel'):
                    p = TrialPipeline({'pipeline':{'local_coordinated_emotion':True}}, action_base_url='http://127.0.0.1:8081/v1')
                    retrieval = {}
                    def perform(text):
                        begin = time.perf_counter()
                        retrieval['result'] = memory.conversation_fact('search',person_id='synthetic-a',query=text,guard=lambda:None)
                        retrieval['ms'] = (time.perf_counter()-begin)*1000
                    def serial(text, intent=False): perform(text)
                    def parallel(text, intent=False, *, defer=False):
                        return (lambda: perform(text)) if defer else perform(text)
                    p.bind_turn_query_hook(serial if mode=='serial' else parallel)
                    def cloud(*args, **kwargs):
                        if 'result' not in retrieval: raise AssertionError('cloud_before_memory')
                        return '测试已完成。'
                    p._cloud_reply = cloud
                    begin = time.perf_counter()
                    events = []
                    result = p.process('请点头一次，并告诉我喜欢什么饮料。',
                        emit=lambda kind,data: events.append((kind,round((time.perf_counter()-begin)*1000,2))))
                    row = dict(repeat=repeat+1,mode=mode,total_ms=round((time.perf_counter()-begin)*1000,2),
                        retrieval_ms=round(retrieval['ms'],2),action_model_ms=result.metrics.get('local_action_ms'),
                        action_ready_ms=next((ms for kind,ms in events if kind=='action.ready'),None),
                        search_success=retrieval['result']['search_assistance'].get('available') and retrieval['result']['memories'][0]['id']==ids[0],
                        action_success=result.metrics['action_status']=='ready')
                    rows.append(row)
                    (output/'pipeline.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
                    print(json.dumps(row,ensure_ascii=False),flush=True)
        finally:
            decider.close()
            memory.close()


def integration(output, repeats):
    """Actual action worker, memory backend and background writer; fake identity only."""
    from agent_memory import AgentMemoryBackend
    from automatic_memory import AutomaticMemory
    from trial_pipeline import TrialPipeline
    from model_action_control import prepare
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        memory = AgentMemoryBackend(str(Path(tmp)/'synthetic.db'), migrate_on_init=True)
        ids = [memory.conversation_fact('remember', person_id='synthetic-a', text=text,
            guard=lambda: None, classification_hint=kind)['memory_id'] for text, kind in FACTS]
        memory.conversation_fact('remember', person_id='synthetic-b', text='我喜欢拿铁咖啡',
            guard=lambda: None, classification_hint='preference')
        decider = AgentDecider(adapter=LocalTypedMemoryAdapter(LocalAssistant), policy=DecisionPolicy(timeout_sec=5))
        memory.bind_search_assistant(MemorySearchAssistant(decider, budget_sec=5))
        pipeline = TrialPipeline({'pipeline': {'local_coordinated_emotion': True}},
                                 action_base_url='http://127.0.0.1:8081/v1')
        scope = dict(person_id='synthetic-a', session_token='synthetic', voice_epoch=1, connection_generation=1)
        current = {}
        runtime = SimpleNamespace(add_event_listener=lambda fn: None, remove_event_listener=lambda fn: None,
                                  turn_snapshot=lambda ident: dict(current))
        worker = AutomaticMemory(pipeline, runtime, SimpleNamespace(conversation_tool_scope=lambda: dict(scope)), memory)
        original_infer = worker.local.infer
        inference_started = threading.Event()
        def infer(*args, **kwargs):
            inference_started.set()
            return original_infer(*args, **kwargs)
        worker.local.infer = infer
        try:
            with ThreadPoolExecutor(2) as pool:
                for repeat in range(repeats):
                    for kind_index, kind in enumerate(('tool_overlap', 'new_turn', 'scope_change')):
                        scope['person_id'] = 'synthetic-a'
                        turn_id = f'{repeat}-{kind}'
                        text = f'我的长期爱好是拼装星河{repeat*3+kind_index+1}号机器人模型。'
                        current.update(turn_id=turn_id, text=text, status='done', _source='voice')
                        inference_started.clear()
                        worker.on_event({'type':'turn.done', 'turn_id':turn_id})
                        if not inference_started.wait(5): raise TimeoutError('background_not_started')
                        time.sleep(.15)
                        if kind != 'tool_overlap':
                            worker.on_event({'type':'turn.started', 'turn_id':'foreground'})
                        if kind == 'scope_change': scope['person_id'] = 'synthetic-b'
                        started = time.perf_counter()
                        def search():
                            begin = time.perf_counter()
                            result = memory.conversation_fact('search', person_id='synthetic-a', query='我喜欢什么饮料？', guard=lambda: None)
                            return result, round((time.perf_counter()-begin)*1000, 2)
                        query_job = pool.submit(search)
                        cancel = threading.Event()
                        action_job = pipeline._start_action_job('请点头一次，其他部位不要动。', cancel)
                        action, status, action_ms = pipeline._wait_action_job(action_job, cancel)
                        if action is not None: prepare(action)
                        result, search_ms = query_job.result()
                        current['_source'] = 'event'
                        worker.on_event({'type':'turn.done', 'turn_id':'foreground'})
                        until = time.monotonic()+15
                        while time.monotonic() < until:
                            with memory.store._lock:
                                saved = memory.store._conn.execute('SELECT count(*) FROM memory WHERE reply_text IN (?,?)',(text,text.rstrip('。'))).fetchone()[0]
                            if saved or kind == 'scope_change': break
                            if worker.status()['error']: break
                            time.sleep(.05)
                        if kind == 'scope_change':
                            time.sleep(.3)
                            with memory.store._lock:
                                saved = memory.store._conn.execute('SELECT count(*) FROM memory WHERE reply_text IN (?,?)',(text,text.rstrip('。'))).fetchone()[0]
                        row = dict(repeat=repeat+1, scenario=kind, action_ms=action_ms, search_ms=search_ms,
                            action_success=status=='complete' and action is not None,
                            search_success=result['search_assistance'].get('available') and result['memories'][0]['id']==ids[0],
                            saved=int(saved), expected_saved=0 if kind=='scope_change' else 1,
                            background_error=worker.status()['error'], settled_ms=round((time.perf_counter()-started)*1000,2))
                        row.update(search_result=result, background_items=worker.status()['items'])
                        rows.append(row)
                        (output/'integration.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
                        print(json.dumps({key:val for key,val in row.items() if key not in ('search_result','background_items')}, ensure_ascii=False), flush=True)
                # A real short-budget search must release the model, not only its caller.
                for repeat in range(repeats):
                    start = time.perf_counter()
                    result = memory.conversation_fact('search', person_id='synthetic-a', query='我喜欢什么饮料？',
                        guard=lambda: None, deadline=time.monotonic()+.25)
                    timeout_ms = (time.perf_counter()-start)*1000
                    until = time.monotonic()+1
                    while decider.status()['worker_busy'] and time.monotonic()<until: time.sleep(.01)
                    released = not decider.status()['worker_busy']
                    cancel = threading.Event()
                    action = pipeline._start_action_job('请摇头一次，其他部位不要动。', cancel)
                    _, status, action_ms = pipeline._wait_action_job(action, cancel)
                    rows.append(dict(repeat=repeat+1, scenario='deadline', timeout_ms=round(timeout_ms,2),
                        degraded=not result['search_assistance'].get('available'), worker_released=released,
                        action_success=status=='complete', action_ms=action_ms))
                (output/'integration.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
        finally:
            worker.close()
            decider.close()
            memory.close()


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--integration', action='store_true')
    parser.add_argument('--varied', action='store_true')
    parser.add_argument('--pipeline', action='store_true')
    args = parser.parse_args()
    if any((args.output/name).exists() for name in ('rounds.json','integration.json','pipeline.json')):
        raise FileExistsError('Use a new output directory to preserve earlier evidence')
    args.output.mkdir(parents=True, exist_ok=True)
    from urllib.request import build_opener, ProxyHandler
    props = json.load(build_opener(ProxyHandler({})).open('http://127.0.0.1:8081/props', timeout=3))
    pc = Path(__file__).resolve().parents[1]
    manifest = dict(model='xiaod-action', total_slots=props.get('total_slots'),
        context_per_slot=(props.get('default_generation_settings') or {}).get('n_ctx'),
        repeats=args.repeats, integration=args.integration, varied=args.varied,
        source_hashes={name:hashlib.sha256((pc/name).read_bytes()).hexdigest() for name in
            ('local_assistant_extensions.py','assistant_inference.py','memory_search_assistant.py',
             'automatic_memory.py','trial_pipeline.py','agent_decider.py')})
    (args.output/'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    if args.integration:
        return integration(args.output, args.repeats)
    if args.pipeline:
        return pipeline_comparison(args.output, args.repeats)
    rows = []
    scenarios = [('action',), ('search',), ('action', 'search'),
                 ('write', 'action'), ('write', 'search'), ('write', 'action', 'search')]

    def call(task, repeat, scenario, origin):
        if task != 'write' and 'write' in scenario:
            time.sleep(.15)
        client = LocalAssistant()
        start = time.perf_counter()
        row = dict(repeat=repeat, scenario='+'.join(scenario), task=task,
                   start_ms=round((start-origin)*1000, 2), success=False)
        queries = [('我喜欢什么饮料？',0),('我从事什么工作？',6),('小林的工作是什么？',3),
                   ('去年暑假我去哪里旅游了？',4),('周六有什么安排？',7)]
        actions = [('请点头一次，其他部位不要动。','head_lift'),('请摇头一次，其他部位不要动。','head_yaw'),
                   ('请把右手抬到150度并放在那里，其他部位不要动。','right_arm_lift'),
                   ('请把左手抬到150度并放在那里，其他部位不要动。','left_arm_lift'),('这次不要做动作。',None)]
        query, expected = queries[(repeat-1)%len(queries)] if args.varied else queries[0]
        command, joint = actions[(repeat-1)%len(actions)] if args.varied else actions[0]
        try:
            if task == 'search':
                decider = AgentDecider(adapter=LocalTypedMemoryAdapter(LocalAssistant),
                    policy=DecisionPolicy(timeout_sec=5))
                assistant = MemorySearchAssistant(decider, budget_sec=5)
                candidates = [{'id': i, 'text': text} for i, (text, _) in enumerate(FACTS)]
                result, meta = assistant.rank(query, candidates)
                row.update(meta=meta, top_id=result[0]['id'],
                           query=query, expected_id=expected,
                           success=meta['available'] and result[0]['id'] == expected)
                # Wait outside measured latency before next scenario; retain timeout.
                elapsed = time.perf_counter()-start
                decider.close(timeout=20)
            else:
                payload = ({'current_user': command, 'history': [], 'robot': {}}
                           if task == 'action' else
                           {'current_user': '我的专业是电子信息工程，我长期喜欢无糖乌龙茶。', 'known_facts': []})
                result = client.infer('emotion' if task == 'action' else 'auto_memory', payload)
                elapsed = time.perf_counter()-start
                if task == 'action':
                    from trial_pipeline import TrialPipeline
                    plan = TrialPipeline._expand_compact_action(result['action'])
                    from model_action_control import prepare
                    prepare(plan)
                    compact = result['action']
                    channels = {key for key, val in (compact or {}).get('joints',{}).items() if val}
                    stationary = not any(point[1] != 0 for curve in (compact or {}).get('tracks',{}).values() for point in curve)
                    row['success'] = compact is None if joint is None else channels=={joint} and stationary
                    row['command'] = command
                else:
                    row['success'] = bool(result.get('facts'))
                row.update(result=result, metrics=client.last_metrics)
            row['elapsed_ms'] = round(elapsed*1000, 2)
        except Exception as exc:
            row.update(elapsed_ms=round((time.perf_counter()-start)*1000, 2), error=type(exc).__name__+':'+str(exc)[:120])
        return row

    with ThreadPoolExecutor(max_workers=3) as pool:
        for repeat in range(1, args.repeats+1):
            for scenario in scenarios:
                origin = time.perf_counter()
                futures = [pool.submit(call, task, repeat, scenario, origin) for task in scenario]
                for future in futures:
                    row = future.result()
                    rows.append(row)
                    print(json.dumps({key: row[key] for key in ('repeat','scenario','task','elapsed_ms','success')}, ensure_ascii=False), flush=True)
                (args.output/'rounds.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    summary = []
    for scenario in scenarios:
        for task in scenario:
            subset = [r for r in rows if r['scenario']=='+'.join(scenario) and r['task']==task]
            times = sorted(r['elapsed_ms'] for r in subset)
            summary.append(dict(scenario='+'.join(scenario), task=task, count=len(times),
                success=sum(r['success'] for r in subset), median_ms=statistics.median(times), max_ms=max(times)))
    (args.output/'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
