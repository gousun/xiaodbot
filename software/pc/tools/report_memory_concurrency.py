"""Render the retained live concurrency evidence, including failed cases."""
import argparse
import csv
import html
import json
from pathlib import Path
import statistics


def main():
    parser=argparse.ArgumentParser(__doc__)
    parser.add_argument('directory',type=Path)
    args=parser.parse_args()
    root=args.directory
    final_name='final_verified' if (root/'final_verified/rounds.json').exists() else 'final'
    varied_name='varied_final' if (root/'varied_final/rounds.json').exists() else 'varied'
    integration_name='integration_verified' if (root/'integration_verified/integration.json').exists() else 'integration_final'
    pipeline_name='pipeline_final' if (root/'pipeline_final/pipeline.json').exists() else 'pipeline'
    datasets={name:json.loads((root/({'final':final_name,'varied':varied_name}.get(name,name))/'rounds.json').read_text('utf-8'))
              for name in ('baseline','scheduled_one_slot','two_slots','final','varied')}
    # Correct a scorer error only, keeping the original raw verdict unchanged:
    # zero-valued track curves are stationary, not wheel movement.
    corrections=[]
    old_varied=json.loads((root/'varied/rounds.json').read_text('utf-8'))
    scored = [('varied', old_varied)]
    if varied_name!='varied':scored.append((varied_name,datasets['varied']))
    for directory,row in [(directory,row) for directory,rows in scored for row in rows]:
        if row['task']!='action' or 'result' not in row:continue
        action=row['result']['action']
        joint=next((name for text,name in [('点头','head_lift'),('摇头','head_yaw'),('右手','right_arm_lift'),('左手','left_arm_lift')]
                    if text in row.get('command','')),None)
        channels={key for key,curve in (action or {}).get('joints',{}).items() if curve}
        stationary=not any(point[1]!=0 for curve in (action or {}).get('tracks',{}).values() for point in curve)
        corrected=(action is None if joint is None else channels=={joint} and stationary)
        row['success_raw']=row['success']
        row['success']=corrected
        if corrected!=row['success_raw']:corrections.append({'directory':directory,'repeat':row['repeat'],'scenario':row['scenario'],
            'reason':'零速度履带曲线不产生移动；原始判分将非空零曲线误判为移动','corrected_success':corrected})
    for directory,rows in scored:
        (root/directory/'scored_rounds.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    (root/'scoring_corrections.json').write_text(json.dumps(corrections,ensure_ascii=False,indent=2),encoding='utf-8')
    def median(name,scenario,task):
        return statistics.median(row['elapsed_ms'] for row in datasets[name] if row['scenario']==scenario and row['task']==task)/1000
    def success(name,scenario,task):
        rows=[row for row in datasets[name] if row['scenario']==scenario and row['task']==task]
        return f"{sum(row['success'] for row in rows)}/{len(rows)}"
    comparisons=[]
    for scenario,label,task in [('action','单独动作','action'),('search','单独检索','search'),
          ('action+search','动作与检索并发：动作','action'),('action+search','动作与检索并发：检索','search'),
          ('write+action','写入与动作并发：动作','action'),('write+search','写入与检索并发：检索','search'),
          ('write+action+search','三类并发：动作','action'),('write+action+search','三类并发：检索','search'),
          ('write+action+search','三类并发：后台整理','write')]:
        comparisons.append([label,f'{median("baseline",scenario,task):.2f}',f'{median("scheduled_one_slot",scenario,task):.2f}',
            f'{median("final",scenario,task):.2f}',success('baseline',scenario,task),success('final',scenario,task)])
    integration=json.loads((root/integration_name/'integration.json').read_text('utf-8'))
    normal=[row for row in integration if row['scenario']!='deadline']
    timed=[row for row in integration if row['scenario']=='deadline']
    pipeline=json.loads((root/pipeline_name/'pipeline.json').read_text('utf-8'))
    varied=datasets['varied']
    search=[row for row in varied if row['task']=='search']
    actions=[row for row in varied if row['task']=='action']
    summary=dict(main_task_requests=len(datasets['baseline'])+len(datasets['final']),
        final_directory=final_name,varied_directory=varied_name,integration_directory=integration_name,pipeline_directory=pipeline_name,
        varied_requests=len(varied),integration_cases=len(integration),pipeline_turns=len(pipeline),
        integration_search_correct=sum(row['search_success'] for row in normal),integration_search_total=len(normal),
        integration_write_correct=sum(row['saved']==row['expected_saved'] for row in normal),
        deadline_released=sum(row['worker_released'] for row in timed),
        varied_search_correct=sum(row['success'] for row in search),varied_search_total=len(search),
        varied_search_available=sum(row.get('meta',{}).get('available',False) for row in search),
        varied_action_correct=sum(row['success'] for row in actions),varied_action_total=len(actions),
        pipeline_serial_seconds=statistics.median(row['total_ms'] for row in pipeline if row['mode']=='serial')/1000,
        pipeline_parallel_seconds=statistics.median(row['total_ms'] for row in pipeline if row['mode']=='parallel')/1000,
        comparison= comparisons)
    (root/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    with (root/'timings.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.writer(stream)
        writer.writerow(['阶段','重复序号','并发场景','任务','总耗时毫秒','排队毫秒','后台让路次数','结果正确','模型可用'])
        for name,rows in datasets.items():
            for row in rows:
                writer.writerow([name,row['repeat'],row['scenario'],row['task'],row['elapsed_ms'],
                    row.get('metrics',{}).get('queue_ms'),row.get('metrics',{}).get('preemptions'),row['success'],
                    row.get('meta',{}).get('available',not row.get('error'))])
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib import pyplot as plt
    from matplotlib import font_manager
    font=Path('C:/Windows/Fonts/msyh.ttc')
    if font.exists():font_manager.fontManager.addfont(str(font));plt.rcParams['font.family']=font_manager.FontProperties(fname=str(font)).get_name()
    plt.rcParams['axes.unicode_minus']=False
    figures=root/'figures';figures.mkdir(exist_ok=True)
    fig,ax=plt.subplots(figsize=(10,5))
    groups=[('action','action'),('search','search'),('write+action+search','action'),('write+action+search','search')]
    for offset,name,label,color in [(-.25,'baseline','原单槽','#aaaaaa'),(0,'scheduled_one_slot','单槽＋后台让路','#6889a1'),(.25,'final','双槽＋后台让路','#153c57')]:
        values=[median(name,scenario,task) for scenario,task in groups]
        bars=ax.bar([index+offset for index in range(4)],values,.24,label=label,color=color)
        ax.bar_label(bars,fmt='%.2f',fontsize=9)
    ax.axhline(5,color='#b34136',ls='--',label='检索预算：5秒')
    ax.set_xticks(range(4),['单独动作','单独检索','三类并发：动作','三类并发：检索'])
    ax.set_ylabel('中位耗时（秒）');ax.set_title('本地记忆检索与动作的并发耗时对照')
    ax.set_ylim(0,6.2);ax.legend(frameon=False,ncol=2)
    fig.text(.5,.015,'原单槽三类并发检索有4/5次超时；5.01秒表示超时等待，并非成功完成。',ha='center',fontsize=9,color='#63443e')
    fig.tight_layout(rect=(0,.045,1,1))
    for suffix in ('png','svg'):fig.savefig(figures/('并发耗时对照.'+suffix),dpi=170)
    plt.close(fig)
    headers=['场景','原单槽／秒','单槽让路／秒','双槽让路／秒','原成功数','现成功数']
    table='| '+' | '.join(headers)+' |\n|'+ '|'.join(['---']*len(headers))+'|\n'+'\n'.join('| '+' | '.join(row)+' |' for row in comparisons)
    text=f'''# 记忆检索与动作并发补测

测试使用真实本地模型 Qwen3.5-4B-Q4_K_M、RTX 4060 Laptop 8GB、虚构人物及隔离 SQLite。主对照共110次任务；另保留单槽让路、双槽中间版、扩展语义测试、落库及取消测试。所有原始失败保留，没有对前台失败重试。

## 核心耗时

{table}

表内为中位数；主对照各5次重复，单槽让路各3次重复。超时样本保留在耗时中，不能将5秒超时视为成功完成。最终版同时包含调度、流式取消和相关性提示修正，不是单一参数的因果实验。

## 实际管线与后台落库

同一双槽模型下，普通对话管线先检索再规划的中位耗时为{summary['pipeline_serial_seconds']:.2f}秒，改为规划与检索重叠后为{summary['pipeline_parallel_seconds']:.2f}秒，共6轮。云端回复用断言桩代替，只验证记忆在构建回复前已准备好，不代表整机出声延迟。

当前版本集成测试{len(normal)}次动作规划、{len(normal)}次数据库检索均完成，检索首条正确{summary['integration_search_correct']}/{len(normal)}；{sum(row['expected_saved']==1 for row in normal)}次延期写入均落库，{sum(row['expected_saved']==0 for row in normal)}次人物切换均未误写。{len(timed)}次250毫秒预算检索均按预算降级并释放推理线程，后续动作正常完成。后台暂停后按同一人物、会话与原始证据重试；反复打断不再因固定两次重试上限而漏掉候选，队列仍限制8条。前一版同类集成15次检索、10次延期写入及5次人物切换均通过，证据独立保留。

## 准确率边界与失败记录

扩展组使用5种查询（饮料、职业、朋友职业、旅行经历、日程）及5种动作要求（点头、摇头、左右手、禁止动作）。检索模型可用{summary['varied_search_available']}/{len(search)}，首条正确{summary['varied_search_correct']}/{len(search)}；动作要求正确{summary['varied_action_correct']}/{len(actions)}。未加人物、属性和多重要求区分示例的早期扩展组首条仅10/20正确，单独请求时也有失败。补充语义提示后复测，早期失败仍保留；没有把“按时返回”当作“答对”。样本较小，不代表任意提问准确率。

初次集成发现模型把食物忌口与饮料偏好同判满分，增加属性区分示例后，同一集成用例15/15首条正确。扩展问题又发现把本人专业当职业、把本人资料当朋友资料的误排，继续明确人物、属性和时间条件必须同时匹配，并加入动作与查询混合句的示例。初版动作判分将非空的零速度履带曲线误当成移动，varied/原始判分与其纠正文件保留；没有修改实际模型输出。管线复合查询修复前6轮首条均错误，当前管线正确{sum(row['search_success'] for row in pipeline)}/{len(pipeline)}，因此时序优化与语义改进分别记录。

## 实现与验证边界

本地服务由1槽改为2槽，总上下文8192，每槽仍4096；观测显存从约4386MiB到4560MiB。前台动作与检索共享高优先级，后台记忆只在空闲时推理；前台到来时关闭后台未完成流，稍后重算。检索超时和取消信号传递到模型请求。普通对话的检索推迟到动作工作线程启动后执行，云端回复仍等待检索结果。人物、原话证据、会话、设备和动作授权校验保留。

本次不读取真实人物记忆，不驱动机器人，不测试ASR/TTS、音视频并传或Wi-Fi抖动；动作数据经过真实动作参数校验。双槽仍共享GPU，不保证任意长度输入都无竞争。队列满、模型离线、语义误判仍有明确边界。

## 证据索引

- baseline/：原单槽55次任务；含4次三类并发检索超时。
- scheduled_one_slot/：只增加后台让路后的33次任务。
- two_slots/：双槽中间版55次任务。
- final/：补充人物与复合查询语义前的55次主对照任务。
- varied/：55次扩展任务，保留全部错误及判分纠正。
- final_verified/：最后部署版本的主对照；varied_final/：修正属性与人物区分后的扩展测试。
- integration/、integration_diagnostic/：早期集成失败与诊断。
- integration_final/：第一轮语义修复后的20组集成与截止时间测试。
- pipeline/：实际process管线的串行与并行对照。
- integration_verified/、pipeline_final/：最后部署版本的落库、取消与实际管线复测。
- timings.csv：各轮耗时、排队及后台让路计数；summary.json：汇总。
- deployment-regression.log：最终维护回归结果；较早回归日志同样保留。
- deployed-final-regression.log：包含被动检索取消回归的最后完整结果；deployment-smoke.json：部署身份、双槽、配置保留与无动作冒烟验证。
'''
    (root/'report.md').write_text(text,encoding='utf-8')
    cells=lambda row:''.join('<td>'+html.escape(str(value))+'</td>' for value in row)
    body='<h1>记忆检索与动作并发补测</h1><img src="figures/并发耗时对照.png" alt="并发耗时对照"><table><tr>'+''.join('<th>'+x+'</th>' for x in headers)+'</tr>'+''.join('<tr>'+cells(row)+'</tr>' for row in comparisons)+'</table>'
    body+='<p>实际管线：串行 %.2f 秒 → 并行 %.2f 秒。扩展查询首条正确 %s/%s，按时返回与正确率分别记录。</p>'%(summary['pipeline_serial_seconds'],summary['pipeline_parallel_seconds'],summary['varied_search_correct'],len(search))
    body+='<p><a href="report.md">完整说明与失败边界</a> · <a href="timings.csv">逐轮耗时</a> · <a href="summary.json">汇总数据</a></p><pre>'+html.escape(text)+'</pre>'
    (root/'report.html').write_text('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>小D记忆并发测试</title><style>body{max-width:1100px;margin:36px auto;font:16px/1.8 "Microsoft YaHei",sans-serif;padding:20px;color:#183245}img{max-width:100%}table{border-collapse:collapse;width:100%}td,th{padding:9px;border:1px solid #ccd5dc}pre{white-space:pre-wrap;font:inherit}</style>'+body+'</html>',encoding='utf-8')
    print(json.dumps(summary,ensure_ascii=False))


if __name__=='__main__':main()
