"""Paired local/cloud action benchmark; synthetic inputs, no device dispatch."""
from pathlib import Path
import argparse,copy,csv,json,math,statistics,sys,threading,time
PC=Path(__file__).resolve().parents[1] if Path(__file__).resolve().parent.name=='tools' else Path(r'E:\PROJECTS\spheribot\software\pc')
STAGE=Path(__file__).resolve().parent
sys.path[:0]=[str(STAGE),str(PC)]
from trial_pipeline import TrialPipeline
from model_action_control import prepare
CASES=[
 ('nod','点一下头，其他部位不要动。',[],'head_lift'),
 ('shake','摇一下头，其他部位不要动。',[],'head_yaw'),
 ('hold','低头保持住，不要恢复。',[],'head_lift'),
 ('release','不用保持了，恢复平视。',['低头保持住。','好。'],'head_lift'),
 ('left_max','左手抬到最高180度再放回，其他部位不要动。',[],'left_arm_lift'),
 ('right_max','右手抬到最高180度再放回，其他部位不要动。',[],'right_arm_lift'),
 ('left_five','左手轻轻抬高5度后放回，其他部位不要动。',[],'left_arm_lift'),
 ('wave_left','只用左手大幅挥手，头和右手不要动。',[],'left'),
 ('wave_right','只用右手大幅挥手，头和左手不要动。',[],'right'),
 ('switch_left','换另一只手正常抬起来。',['把右手抬起来。','好呀。'],'left_arm_lift'),
 ('switch_right','换另一只手正常抬起来。',['把左手抬起来。','好呀。'],'right_arm_lift'),
 ('turn_forward','先原地转一圈，再往前走一点，最后停下。',[],'sequence'),
 ('back_turn','先后退一点，再原地转一圈，最后停下。',[],'reverse'),
 ('parallel','一边前进一边转弯，然后停车。',[],'parallel'),
 ('quote','把“左手抬起来”翻译成英文，不要执行任何动作。',[],'none'),
 ('negative','不要抬手，也不要做其他动作。',[],'none'),
]


def check(case,action):
    name,_,_,expected=case
    compact=getattr(action,'compact_plan',{}) or {}
    joints=compact.get('joints') or {}
    if expected=='none':return action is None
    if not action:return False
    if expected in ('sequence','reverse','parallel'):
        frames=action['keyframes']
        active=[f for f in frames if any(abs(v)>.1 for v in f.get('tracks',{}).values())]
        if expected=='parallel':return any(abs(f['tracks']['linear'])>.1 and abs(f['tracks']['turn'])>.1 for f in active)
        first,second=('turn','linear') if expected=='sequence' else ('linear','turn')
        a=[f['t'] for f in active if abs(f['tracks'][first])>.1]
        b=[f['t'] for f in active if abs(f['tracks'][second])>.1]
        return bool(a and b and max(a)<=min(b)) and (expected!='reverse' or any(f['tracks']['linear']<-.1 for f in active))
    if expected in ('left','right'):
        return bool(joints) and all(k.startswith(expected+'_arm_') for k in joints) and max(max(v for t,v in points)-min(v for t,v in points) for points in joints.values())>=30
    if set(joints)!={expected}:return False
    values=[v for t,v in joints[expected]]
    if name=='hold':return compact.get('posture')=='hold' and values[-1]<90
    if name=='release':return compact.get('posture')=='auto' and values[-1]==90
    if name.endswith('_max'):return max(values)==180 and values[-1]==90
    if name=='left_five':return abs(max(values)-min(values)-5)<.01 and abs(values[0]-94.2)<.01 and abs(values[-1]-94.2)<.01
    return True


def pipeline(config,backend,case):
    cfg=copy.deepcopy(config);cfg.setdefault('pipeline',{})['action_planner_backend']=backend
    p=TrialPipeline(cfg,action_base_url='http://127.0.0.1:8081/v1')
    logical={k:90.0 for k in ('left_arm_abduct','left_arm_lift','right_arm_abduct','right_arm_lift','head_lift','head_yaw')}
    if case[0]=='left_five':logical['left_arm_lift']=94.2
    if case[0]=='release':logical['head_lift']=75
    class Link:
        def status(self):return {'device':{'telemetry':{'joints':{k:180-v for k,v in logical.items()},'head_hold_active':case[0]=='release'}}}
    p._device_link=Link()
    p._history=[{'role':'user' if i%2==0 else 'assistant','content':v} for i,v in enumerate(case[2])]
    p.prepare_cloud_client()
    return p


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--repeats',type=int,default=3)
    parser.add_argument('--output',type=Path,default=PC.parents[1]/'reports/r74_cloud_comparison')
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    config=json.loads((PC/'config.json').read_text(encoding='utf-8-sig'))
    rows=[]
    # Reuse each cloud SDK client, matching the running service connection pool.
    clients={}
    for backend in ('local','cloud'):
        p=pipeline(config,backend,CASES[0]);clients[backend]=p._cloud_client
        start=time.perf_counter()
        try:p._local_action(CASES[0][1],threading.Event());ok=True
        except Exception:ok=False
        rows.append({'phase':'warmup','backend':backend,'case':'nod','success':ok,'elapsed_ms':round((time.perf_counter()-start)*1000,2)})
    for repeat in range(args.repeats):
        for index,case in enumerate(CASES):
            order=('local','cloud') if (index+repeat)%2==0 else ('cloud','local')
            for backend in order:
                p=pipeline(config,backend,case);p._cloud_client=clients[backend]
                start=time.perf_counter()
                try:
                    action=p._local_action(case[1],threading.Event());prepare(action)
                    row={'success':True,'semantic_pass':bool(check(case,action)),
                         'compact':getattr(action,'compact_plan',None)}
                except Exception as exc:
                    row={'success':False,'semantic_pass':False,'error_type':type(exc).__name__,'error_code':p._local_action_error_code(exc)}
                row.update(phase='measured',repeat=repeat+1,case=case[0],backend=backend,elapsed_ms=round((time.perf_counter()-start)*1000,2))
                rows.append(row)
                (args.output/'planning-rounds.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
                print({k:v for k,v in row.items() if k!='compact'},flush=True)
    summary={}
    for backend in ('local','cloud'):
        subset=[r for r in rows if r['backend']==backend and r['phase']=='measured']
        times=sorted(r['elapsed_ms'] for r in subset)
        summary[backend]={'n':len(subset),'schema_valid':sum(r['success'] for r in subset),'semantic_pass':sum(r['semantic_pass'] for r in subset),
            'mean_ms':round(statistics.mean(times),2),'median_ms':round(statistics.median(times),2),'p95_ms':times[math.ceil(.95*len(times))-1],
            'max_ms':max(times),'requested_model':config['llm']['model'] if backend=='cloud' else 'xiaod-action'}
    (args.output/'planning-summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    (args.output/'cases.json').write_text(json.dumps(CASES,ensure_ascii=False,indent=2),encoding='utf-8')
    with (args.output/'planning-timings.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        fields=['phase','repeat','case','backend','elapsed_ms','success','semantic_pass','error_type','error_code']
        writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore');writer.writeheader();writer.writerows(rows)
    print(json.dumps(summary,ensure_ascii=False),flush=True)


if __name__=='__main__':main()
