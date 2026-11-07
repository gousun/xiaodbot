"""Export R89 evidence as CSV, Markdown, offline HTML and publication plots.
Run with a Python environment containing matplotlib; no application imports.
"""
from pathlib import Path
import csv,json,math,statistics,html,collections,hashlib
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib import font_manager

ROOT=Path(r'E:\PROJECTS\spheribot\reports\r89_long_benchmark')
def jsonl(path):return [json.loads(s) for s in path.read_text(encoding='utf8').splitlines() if s.strip()]
base=jsonl(ROOT/'model/rounds.jsonl');after=jsonl(ROOT/'tools_after/rounds.jsonl')
hardware=json.loads((ROOT/'hardware_final/hardware-rounds.json').read_text(encoding='utf8'))
assert len(base)==240 and len(after)==36 and len(hardware)==10
assert (ROOT/'hardware_final/hardware-complete.json').exists()
manifest=json.loads((ROOT/'model/manifest.json').read_text(encoding='utf8'))
health=jsonl(ROOT/'health.jsonl')

def latency(values):
    values=sorted(v for v in values if isinstance(v,(int,float)))
    if not values:return {}
    return {'n':len(values),'mean_ms':round(statistics.mean(values),3),'median_ms':round(statistics.median(values),3),'p95_ms':round(values[math.ceil(.95*len(values))-1],3),'min_ms':values[0],'max_ms':values[-1]}

groups=[]
for dataset,rows in [('baseline',base),('after_cancel_fix',after)]:
    bins=collections.defaultdict(list)
    for r in rows:bins[(r['group'],r['arm'])].append(r)
    for (group,arm),rs in bins.items():
        scored=[r for r in rs if r['score'] is not None]
        groups.append({'dataset':dataset,'group':group,'arm':arm,'rounds':len(rs),'scored_n':len(scored),'passed':sum(r['score'] is True for r in scored),'errors':sum(bool(r['error_type']) for r in rs),'partial':sum(r.get('partial',False) for r in rs),'timing':latency([r['elapsed_ms'] for r in rs]),'llm_timing':latency([r['timing'].get('llm_ms') for r in rs]),'tool_timing':latency([r['timing'].get('tool_ms') for r in rs]),'known_total_tokens':sum(r['usage'].get('total_tokens',0) for r in rs),'usage_coverage':sum(bool(r['usage'].get('provider_usage_known')) for r in rs)})

hwsummary={arm:{'n':len(rs:=[r for r in hardware if r['arm']==arm]),'passed':sum(r['pass'] for r in rs),'total':latency([r['total_ms'] for r in rs]),'first_pcm':latency([r['first_pcm_observed_ms'] for r in rs]),'reply_chars':[r['reply_chars'] for r in rs],'underruns':sum(r['playback'].get('device_underrun_count') or 0 for r in rs)} for arm in ('speech_only','ble_cloud')}
counters=[r['ws_disconnects'] for r in health if isinstance(r.get('ws_disconnects'),int)]
free=[r['internal_free'] for r in health if isinstance(r.get('internal_free'),int)]
healthsummary={'sample_count':len(health),'interval_target_sec':2,'duration_sec':health[-1]['elapsed_s']-health[0]['elapsed_s'],'disconnected_samples':sum(r.get('connected') is False for r in health),'unavailable_samples':sum('error_type' in r for r in health),'distinct_boot_ids':len({r['boot_id'] for r in health if r.get('boot_id')}),'ws_disconnect_counter_delta':counters[-1]-counters[0] if counters else None,'internal_free_min':min(free) if free else None,'internal_free_max':max(free) if free else None,'limitation':'2-second sampling can miss brief disconnections; disconnect counter growth is retained separately.'}
summary={'requested_model':manifest['model'],'temperature':manifest['temperature'],'thinking':manifest['thinking'],'model_rounds':276,'baseline_rounds':240,'post_fix_rounds':36,'pilot_excluded':1,'formal_hardware_rounds':10,'preliminary_hardware_playbacks':8,'groups':groups,'hardware':hwsummary,'health':healthsummary,'no_pooled_accuracy':'Ablations deliberately remove information; do not pool their failures into product accuracy.'}
(ROOT/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf8')

fields=['dataset','index','group','arm','repeat','case','category','input','reply','score','error_type','partial','elapsed_ms','llm_ms','tool_ms','other_ms','llm_steps','tool_calls','history_messages','prompt_tokens','completion_tokens','total_tokens']
with (ROOT/'rounds.csv').open('w',newline='',encoding='utf-8-sig') as f:
    writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader()
    for dataset,rs in [('baseline',base),('after_cancel_fix',after)]:
        for r in rs:
            row={k:r.get(k) for k in fields};row.update(dataset=dataset,llm_ms=r['timing'].get('llm_ms'),tool_ms=r['timing'].get('tool_ms'),other_ms=r['timing'].get('other_ms'),llm_steps=r['tools'].get('steps'),tool_calls=r['tools'].get('calls'),history_messages=r['context'].get('history_messages'))
            row.update({k:r['usage'].get(k) for k in ('prompt_tokens','completion_tokens','total_tokens')});writer.writerow(row)
with (ROOT/'hardware.csv').open('w',newline='',encoding='utf-8-sig') as f:
    fields=['pair','arm','value','pass','terminal','total_ms','first_pcm_observed_ms','ble_ack_ms','reply_chars','reply','sent_audio_bytes','played_audio_bytes','device_underrun_count','llm_ms','tool_ms']
    writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader()
    for r in hardware:
        row={k:r.get(k) for k in fields};row.update(r['playback']);row['llm_ms']=r.get('cloud_timing',{}).get('llm_ms');row['tool_ms']=r.get('cloud_timing',{}).get('tool_ms');writer.writerow({k:row.get(k) for k in fields})
failures=[dict(dataset=dataset,**r) for dataset,rs in [('baseline',base),('after_cancel_fix',after)] for r in rs if r['score'] is False or r['error_type'] or r.get('partial')]
(ROOT/'failures.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in failures),encoding='utf8')
selected=[r for r in base if (r['group']=='long60' and r['case'] in ('L01','L55','L56','L57','L60')) or r['group']=='restart' or (r['group']=='tools' and r['case'] in ('reminder_cancel','volume_offline'))]
(ROOT/'review-samples.json').write_text(json.dumps(selected,ensure_ascii=False,indent=2),encoding='utf8')

figdir=ROOT/'figures';figdir.mkdir(exist_ok=True)
font_manager.fontManager.addfont(r'C:\Windows\Fonts\msyh.ttc')
plt.rcParams.update({'font.family':font_manager.FontProperties(fname=r'C:\Windows\Fonts\msyh.ttc').get_name(),'font.size':10,'axes.unicode_minus':False,'axes.spines.top':False,'axes.spines.right':False,'figure.dpi':140,'savefig.bbox':'tight','svg.fonttype':'path'})
def save(fig,name):
    fig.savefig(figdir/(name+'.svg'));fig.savefig(figdir/(name+'.png'),dpi=300);plt.close(fig)
colors=['#666b79','#df9e2f','#258c87']
fig,ax=plt.subplots(figsize=(7.2,3.8))
for i,arm in enumerate(('none','recent4','full50')):
    rs=[r for r in base if r['group']=='history_ablation' and r['arm']==arm];passed=sum(r['score'] is True for r in rs);pct=100*passed/len(rs)
    ax.bar(i,pct,color=colors[i],width=.6);ax.text(i,pct+3,f'{passed}/{len(rs)}',ha='center')
ax.set(xticks=range(3),xticklabels=['不提供历史','最近4轮','完整给定历史\n（7～8轮）'],ylabel='事实探测答对率（%）',ylim=(0,115),title='历史窗口对比：12道题，每题重复2次')
save(fig,'01_history_ablation')
fig,ax=plt.subplots(figsize=(8,3.8))
for arm,color in [('memory_off','#8a82b9'),('memory_on','#258c87')]:
    rs=[r for r in base if r['group']=='long60' and r['arm']==arm];ax.plot(range(1,61),[r['elapsed_ms']/1000 for r in rs],label='关闭长期记忆' if arm=='memory_off' else '启用长期记忆',color=color,marker='.',linewidth=1.1)
ax.set(xlabel='60轮长对话中的轮次',ylabel='对话智能体耗时（秒）',title='长对话耗时（不含 ASR、TTS 和电机执行）');ax.legend(frameon=False)
save(fig,'02_long_latency')
fig,ax=plt.subplots(figsize=(7.2,3.8))
labels=['长对话评分点','清空上下文后的偏好检索'];x=[0,1]
for shift,arm,color in [(-.18,'memory_off','#8a82b9'),(.18,'memory_on','#258c87')]:
    vals=[];counts=[]
    for group in ('long60','restart'):
        rs=[r for r in base if r['group']==group and r['arm']==arm and r['score'] is not None and (group!='restart' or r['category']=='persistence_recall')]
        passed=sum(r['score'] is True for r in rs);vals.append(100*passed/len(rs));counts.append(f'{passed}/{len(rs)}')
    ax.bar([i+shift for i in x],vals,width=.34,label='关闭长期记忆' if arm=='memory_off' else '启用长期记忆',color=color)
    for i,v,n in zip(x,vals,counts):ax.text(i+shift,v+3,n,ha='center',fontsize=9)
ax.set(xticks=x,xticklabels=labels,ylabel='评分点通过率（%）',ylim=(0,115),title='长期记忆对比（描述性结果，跨会话样本较少）');ax.legend(frameon=False)
save(fig,'03_memory_ablation')
fig,axes=plt.subplots(1,2,figsize=(10,3.6))
for ax,key,title in [(axes[0],'first_pcm_observed_ms','首段 PCM 发送观测时间'),(axes[1],'total_ms','完整播放完成时间')]:
    for offset,arm,color in [(-.18,'speech_only','#8a82b9'),(.18,'ble_cloud','#258c87')]:
        rs=sorted((r for r in hardware if r['arm']==arm),key=lambda r:r['pair']);ax.bar([r['pair']+offset for r in rs],[r[key]/1000 if r[key] is not None else float('nan') for r in rs],width=.34,color=color,label=arm)
    ax.set(xlabel='配对测试组',ylabel='耗时（秒）',title=title,xticks=range(1,6))
handles,_=axes[0].get_legend_handles_labels()
fig.legend(handles,['HTTP 固定文本播报','BLE 接入＋云端对话'],loc='upper center',bbox_to_anchor=(.5,.83),ncol=2,frameon=False)
fig.suptitle('实机对比：HTTP 固定文本播报与 BLE 接入后的云端对话\n接入路径与回复长度不同，差值不代表纯 LLM 开销',fontsize=11)
fig.tight_layout(rect=(0,0,1,.76));save(fig,'04_hardware_latency')

def table(headers,rows):return '| '+' | '.join(headers)+' |\n|'+'|'.join('---' for _ in headers)+'|\n'+''.join('| '+' | '.join(str(v).replace('|','/') for v in row)+' |\n' for row in rows)
def s(ms):return f'{ms/1000:.2f}'
display_names={'baseline':'修复前','after_cancel_fix':'取消目标修复后','long60':'60轮长对话','restart':'重建会话','history_ablation':'历史窗口对比','tools':'工具调用','memory_on':'启用长期记忆','memory_off':'关闭长期记忆','recent4':'最近4轮历史','full50':'完整给定历史（7～8轮）','none':'无历史','stateful_adapters':'状态适配器模拟','speech_only':'HTTP 固定文本播报','ble_cloud':'BLE 接入＋云端对话'}
group_rows=[[display_names[g['dataset']],display_names[g['group']],display_names[g['arm']],g['rounds'],f"{g['passed']}/{g['scored_n']}",s(g['timing']['median_ms']),s(g['timing']['p95_ms'])] for g in groups]
hwrows=[[display_names[arm],h['n'],h['passed'],s(h['first_pcm']['median_ms']),s(h['total']['median_ms']),h['underruns']] for arm,h in hwsummary.items()]
method='''1. 测试模型为配置中请求的 `deepseek-flash`，temperature=0.7、thinking=disabled，单次输出上限1000 tokens。服务端底层模型版本未独立验证。
2. 核心评测调用真实 ConversationAgent 和真实云端 API，不注入预设模型答案。说话者身份使用明确标注的虚构夹具；记忆、提醒采用独立真实SQLite库，未读取或修改主人记忆。音量、音乐、连续行动是状态适配器模拟，不是电机/播放器实测。
3. 两组各60轮，用户题目一致，交替执行 memory_on/off；46轮为不计事实分的干扰/设定轮，14个预先定义的评分点。历史上限50轮。会话重建对比重新创建Pipeline并重新打开记忆数据库，没有重启生产服务；记忆隔离/临时信息未保存另行评分。
4. 历史对比为12道自编题，每题重复2次，三条件随机顺序（固定种子20261105），仅改变提供的历史。完整条件每题实际7–8轮历史，不是50轮；最近条件保留4轮；无历史条件刻意撤走所需信息。
5. 基线240轮包含120长对话、12会话重建探测、72历史消融、36工具轮。修复后重跑相同36工具轮。另有1轮pilot，不计正式模型样本。
6. 工具判断核对真实末态或适配器末态，错误、未收敛与失败样本全部保留。没有采用LLM自评；未计分干扰轮不能当作答对。provider异常单列；token量以服务端实际回传为准。
7. 实机正式5组配对、共10次播放，奇偶组反转顺序，保留音量配置。speech_only重放当前语音API，ble_cloud经过COM11、BLE、PC事件上下文和云端再播放。数据是串口注入的演示数值，不是传感器精度实验。两者入口、生成文字长度不同，所以总时长差不能全部归因于云端模型。
8. 用perf_counter/monotonic计时，P95采用nearest-rank。首PCM是PC每约250ms轮询观测到本任务已发出PCM，不是声学首声/首token。核心模型层不含ASR、TTS、本地动作规划耗时，不填假0；逐轮CSV给出模型、工具和其余开销。
9. 首轮实机尝试保留8次完整播放，但发现旧任务指标污染首PCM，且一次停止确认HTTP409中断。首轮该字段无效，不用于正式延迟统计；改用任务ID/阶段校验和有记录的停止重试后完整重测10次。所有原始尝试均保留。
10. 这是单台设备、单一模型配置、自编数据的小样本描述性实验，不代表泛化准确率或24小时稳定性。两次同题重复相关，不作显著性结论。未进行人工盲评或真实录音ASR/相机并发验收。'''
report=f'''# R89 多轮长对话与对比测试

## 可引用的结论

本次完成276轮真实云端Agent测试（基线240轮、修复后同题36轮）及10次正式实机播放，另保留1轮pilot和8次首轮实机调试播放。完整给定历史的事实探测为24/24，最近4轮为12/24，无历史为0/24。长期记忆在清空对话后正确回答了3道偏好检索中的2道，对照组为0/3；不能写成“记忆准确率100%”。混合取消/保留提醒由0/2改善为2/2。

## 测试方法与口径

{method}

## 分组结果

{table(['数据版本','分组','条件','总轮数','通过/评分点','中位耗时（秒）','P95耗时（秒）'],group_rows)}

不能将故意撤去信息的消融组和正常配置混算成产品总体正确率。

## 实机对比

{table(['路径','次数','通过','首段 PCM 中位耗时（秒）','播放完成中位耗时（秒）','欠载合计'],hwrows)}

逐轮表包含回复字数、播放字节、BLE确认、云端步骤耗时。相同数值对齐，不要求模型逐字复述固定文案。首PCM字段只用于量化传输阶段观测，不替代用户听感。

## 发现、修复及未完成项

- **已修复：取消A、保留B被判歧义。** 原筛选将整段话提及的两个任务都算作取消目标。现按肯定取消子句选目标，保留及否定取消子句不参与；保留先列出任务、身份与范围校验。基线36题33/36，修复后36/36；其中取消题0/2→2/2直接对应代码修复。离线回复题原1/2、后2/2，未修改相关逻辑，这一差异按模型随机波动记录，不归因于修复。
- **仍有记忆检索漏命中。** 同一个已更新的偏好在重建会话后2/3查询答对，一次回答没有记录。独立数据库仍保存同一memory_id的更正事实。`memory-query-probes.json`显示不同字面查询词会产生不同命中数。下一步应改进检索召回与空结果处理；本轮未为提高分数修改该后端。
- **历史窗口边界。** 第60轮临时暗号在两组都未取回，符合已配置50轮窗口且未写长期记忆的条件；这是能力边界，不代表永久记忆丢失。禁存临时信息和跨人物隔离样本未发现泄漏，但样本量小。
- **对照组上下文误判。** memory_off在刚更正偏好后的下一轮回答不知道；这是另一个需改进的“历史信息与持久记忆可用性混淆”样本，已保留原回复。
- **传输稳定性仍需定位。** 监控{healthsummary['duration_sec']/60:.1f}分钟、{healthsummary['sample_count']}次采样，发现WebSocket断开计数增加{healthsummary['ws_disconnect_counter_delta']}次，采到离线状态{healthsummary['disconnected_samples']}次、设备启动标识{healthsummary['distinct_boot_ids']}种。即使播放完成且欠载0，也不能写成全程没有断连；采样可能漏掉短断连，原因尚未做因果定位。
- **长回复音频欠载。** 正式10次都完成了全部播放字节，但最后一条云端回复出现1次缓冲欠载，严格“完整播放且零欠载”为9/10，不能描述成音频问题已完全消除。该条回复74字、TTS约23.7秒；短时通过不等于长时始终顺畅。
- **测量脚本修正。** 早期首PCM指标可能误取旧任务；无效字段与409清理失败已保留，并另存正式重测结果。没有用重测覆盖原始失败记录。

## 图表

![历史对比](figures/01_history_ablation.png)

![长对话耗时](figures/02_long_latency.png)

![记忆对比](figures/03_memory_ablation.png)

![实机耗时](figures/04_hardware_latency.png)

每图同时提供SVG矢量版和300dpi PNG。原始数据：`model/rounds.jsonl`、`tools_after/rounds.jsonl`、`hardware_final/hardware-rounds.json`；合并数据：`rounds.csv`、`hardware.csv`；失败及人工复核材料：`failures.jsonl`、`review-samples.json`。

## 复现

先保留现有报告，使用新的输出和私有数据库目录执行：

```powershell
.\\.venv-win\\Scripts\\python.exe -X utf8 tools/long_benchmark.py --output E:/PROJECTS/spheribot/reports/R89_next/model --private C:/Users/gousun/.codex/artifacts/r89-next
```

修复前后代码差异见`reminder-cancel-fix.patch`，版本散列见`environment.json`与`fix-version.json`。硬件脚本为`software/pc/tools/hardware_latency_benchmark.py`，重跑前为OUT选择新目录；不要覆盖历史记录。测试用私有SQLite文件未放入报告，已有虚构事实快照足以核对写入与更正结果。
'''
(ROOT/'REPORT.md').write_text(report,encoding='utf8')
def htmltable(headers,rows):return '<table><thead><tr>'+''.join('<th>'+html.escape(str(x))+'</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+html.escape(str(x))+'</td>' for x in row)+'</tr>' for row in rows)+'</tbody></table>'
notes=report.split('## 发现、修复及未完成项\n\n',1)[1].split('\n## 图表',1)[0]
page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>R89 长对话与对比测试</title><style>body{max-width:1180px;margin:32px auto;padding:0 22px;background:#f4f6fa;color:#15243b;font:16px/1.65 system-ui}section{background:white;border-radius:12px;margin:18px 0;padding:22px}table{border-collapse:collapse;width:100%;font-size:14px}td,th{border:1px solid #dce2eb;padding:8px;text-align:left}th{background:#edf3fa}img{max-width:100%;display:block;margin:22px auto}a{color:#145ca4}pre{white-space:pre-wrap}.cards{display:flex;gap:20px;flex-wrap:wrap}.card{background:#e9f5f2;padding:14px;border-radius:8px;min-width:180px}.warn{background:#fff4df}code{background:#eef1f5;padding:2px 4px}</style><h1>R89 长对话与对比测试</h1>'''
page+='<section class="cards"><div class="card"><b>276</b><br>真实云端模型轮次</div><div class="card"><b>24 / 24</b><br>完整历史事实探测</div><div class="card"><b>2 / 3</b><br>跨会话偏好取回</div><div class="card"><b>0 / 2 → 2 / 2</b><br>取消/保留混合指令</div></section>'
page+='<section><h2>方法与统计口径</h2><pre>'+html.escape(method)+'</pre><p>请求模型：'+html.escape(str(manifest['model']))+'；temperature='+str(manifest['temperature'])+'。不将消融对照失败混成产品总体准确率。</p></section>'
page+='<section><h2>分组结果</h2>'+htmltable(['版本','分组','条件','轮次','通过/评分点','中位耗时（秒）','P95耗时（秒）'],group_rows)+'</section>'
page+='<section><h2>实机对比</h2>'+htmltable(['路径','次数','通过','首段 PCM 中位耗时（秒）','完成中位耗时（秒）','欠载'],hwrows)+'<p>不同入口与自然回复长度带来混杂；不能将总时长差解释为纯LLM开销。</p></section>'
page+='<section class="warn"><h2>问题与限制（保留失败）</h2><pre>'+html.escape(notes)+'</pre></section>'
page+='<section><h2>可直接用于文档的图表</h2>'+''.join('<a href="figures/'+name+'.svg"><img src="figures/'+name+'.svg" alt="'+name+'"></a>' for name in ('01_history_ablation','02_long_latency','03_memory_ablation','04_hardware_latency'))+'</section>'
page+='<section><h2>下载与复核</h2><p>'+ ' · '.join('<a href="'+path+'">'+label+'</a>' for path,label in [('REPORT.md','完整方法与结论'),('rounds.csv','276轮逐轮CSV'),('hardware.csv','实机逐轮CSV'),('summary.json','汇总JSON'),('failures.jsonl','全部未通过样本'),('review-samples.json','人工复核样本'),('model/manifest.json','预定题目/评分'),('health.jsonl','运行状态采样'),('reminder-cancel-fix.patch','修复补丁')])+'</p></section></html>'
(ROOT/'report.html').write_text(page,encoding='utf8')
print(json.dumps({'model_rounds':276,'formal_hardware':10,'hardware':hwsummary,'health':healthsummary},ensure_ascii=False))
