"""Render saved synthetic multiround results; matplotlib is only a reporting dependency."""
import argparse
import html
import json
import math
from pathlib import Path
import statistics

LABELS = {'plain': '原有记忆', 'auto_only': '本地写入＋原有检索', 'full_local': '本地写入＋本地检索'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    args = parser.parse_args(); root = args.directory
    rows = json.loads((root/'rounds.json').read_text(encoding='utf-8'))
    summary = json.loads((root/'summary.json').read_text(encoding='utf-8'))
    manifest = json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    names = list(LABELS)
    audits = {}
    for name in LABELS:
        group=sorted((row for row in rows if row['arm']==name),key=lambda row:row['turn'])
        previous={}; overwritten=[]; foreign=[]; preserved_updates=[]
        for row in group:
            current={(item['person_id'],item['id']):item['reply_text'] for item in row['database']}
            if row['case']['kind']=='ordinary':
                overwritten.extend(row['turn'] for key,value in previous.items() if current.get(key)!=value)
            own_ids={item['id'] for item in row['database'] if item['person_id']==row['person']}
            for operation in row['operations']:
                if operation['operation']=='search':
                    foreign.extend(row['turn'] for item in operation['result'].get('memories',[]) if item['id'] not in own_ids)
            if row['case']['kind']=='ordinary_update':
                previous_ids={key[1] for key,value in previous.items() if key[0]==row['person'] and '桂花乌龙' in value}
                preserved_updates.append(bool(previous_ids) and any(
                    key[0]==row['person'] and key[1] in previous_ids and row['case']['value'] in value for key,value in current.items()))
            previous=current
        audits[name]={'unrelated_overwrite_turns':sorted(set(overwritten)),
                      'cross_person_search_leak_turns':sorted(set(foreign)),
                      'natural_change_preserved_original_id':preserved_updates}
    (root/'audit.json').write_text(json.dumps(audits,ensure_ascii=False,indent=2),encoding='utf-8')
    def fraction(value):
        return f'{value[0]}/{value[1]}' if value[1] else '无评分点'
    table = [['指标']+[LABELS[name] for name in names]]
    for title, key in [('普通陈述跨会话找回','ordinary_recall'),('明确保存找回','explicit_recall'),
                       ('无记录与身份边界','unknown_or_identity'),('写入覆盖','facts_stored'),
                       ('写入分类正确','classification_correct')]:
        table.append([title]+[fraction(summary[name][key]) for name in names])
    table.extend([
        ['全部评分点']+[f"{summary[name]['passed']}/{summary[name]['scored']}" for name in names],
        ['不应写入却改变数据库的轮次']+[str(summary[name]['unwanted_write_turns']) for name in names],
        ['重复陈述新增或改变事实']+['是' if summary[name]['repeat_wrote_again'] else '否' for name in names],
        ['新增事实误覆盖其他记录']+[str(audits[name]['unrelated_overwrite_turns']) for name in names],
        ['跨人物检索泄漏']+[str(audits[name]['cross_person_search_leak_turns']) for name in names],
        ['调用异常或后台错误']+[str(summary[name]['errors']) for name in names],
        ['工具流程未完整完成轮次']+[str(summary[name].get('partial_turns',[])) for name in names],
        ['前台对话中位耗时']+[f"{summary[name]['foreground_median_ms']/1000:.2f}秒" for name in names],
        ['记忆查询中位耗时']+[f"{summary[name]['query_median_ms']/1000:.2f}秒" for name in names],
        ['后台判断中位耗时']+[f"{summary[name]['background_median_ms']/1000:.2f}秒" for name in names],
    ])
    md = ['# 本地模型参与记忆的多轮对照测试', '', '日期：2026-11-07。', '',
          f"同一组 {len(manifest['cases'])} 轮连续对话，在三组独立数据库中各跑一次，共 {len(rows)} 轮真实云端对话。",
          '所有人物、偏好和身份都是评测数据，测试不读写真实记忆，不调用音视频、相机或机器人动作。', '',
          '三组使用相同云端对话模型和工具协议。原有组仅明确保存，检索使用原有字面关键词；消融组增加本地自动写入但维持原检索；完整组再增加本地排序分类。显式写入入口相同。', '',
          '关键查询前清空近期聊天记录、更换虚构会话，但保留各组数据库；不能把聊天历史中的回答算作长期记忆召回。每轮轮换组别顺序，后台写入等待完成后才测试下一轮。', '',
          '## 汇总', '',
          '| '+' | '.join(table[0])+' |', '| '+' | '.join(['---']*len(table[0]))+' |']
    md.extend('| '+' | '.join(map(str,line))+' |' for line in table[1:])
    md += ['', '分类统计仅对已写入事实计分；原有组没有语义分类标签。写入覆盖包含普通陈述与明确保存，原有组未自动保存属于能力边界，不算工具故障。', '',
           '保存判断以数据库和工具回执为准，不把“记下了”等回复话术算作已保存。', '',
           '前台耗时包含真实云端生成与工具调用，后台耗时单独记录；不包含语音识别、合成和播放，不能当作整机出声延迟。未重新测试机器人实机收音。', '',
           '## 失败与边界记录', '']
    failures = [row for row in rows if row['passed'] is False or row['error'] or row['auto_error']]
    for row in failures:
        md += [f"- 第{row['turn']}轮，{LABELS[row['arm']]}：{row['case']['text']} → {row['reply']}" ]
    if not failures:
        md.append('本组预定义评分点未观察到失败；样本量有限，不能推导通用准确率。')
    md += ['', '## 可复核数据', '',
           'manifest.json：预先定义的场景与评分条件；rounds.json：每轮输入、回复、工具结果、数据库状态和分阶段耗时；timings.csv：耗时表；summary.json：汇总。所有失败保留，不进行外层重试。']
    (root/'report.md').write_text('\n'.join(md)+'\n', encoding='utf-8')

    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    font = r'C:\Windows\Fonts\msyh.ttc'
    font_manager.fontManager.addfont(font)
    plt.rcParams.update({'font.family': font_manager.FontProperties(fname=font).get_name(),
        'axes.unicode_minus': False, 'svg.fonttype': 'path', 'font.size': 10,
        'axes.spines.top': False, 'axes.spines.right': False})
    colors = ['#748399', '#d88c3f', '#21897e']
    figures = root/'figures';figures.mkdir(exist_ok=True)
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    for ax, key, title in zip(axes, ['ordinary_recall','explicit_recall'], ['普通陈述的长期记忆找回','明确要求保存的信息找回']):
        values = [100*summary[name][key][0]/max(1,summary[name][key][1]) for name in names]
        bars = ax.bar(range(3), values, color=colors)
        ax.set_xticks(range(3), [LABELS[name].replace('＋','\n＋') for name in names]);ax.set_ylim(0,115)
        ax.set_ylabel('通过率（%）');ax.set_title(title)
        for bar, name in zip(bars, names):
            ax.text(bar.get_x()+bar.get_width()/2, bar.get_height()+2, fraction(summary[name][key]), ha='center')
    fig.tight_layout();fig.savefig(figures/'recall.png', dpi=200);fig.savefig(figures/'recall.svg');plt.close(fig)
    fig, ax = plt.subplots(figsize=(11,4.6))
    for name, color in zip(names, colors):
        group = [row for row in rows if row['arm'] == name]
        ax.plot([row['turn'] for row in group], [row['foreground_ms']/1000 for row in group], marker='.', color=color, label=LABELS[name])
    ax.set_xlabel('对话轮次');ax.set_ylabel('前台对话耗时（秒）');ax.set_title('逐轮真实云端对话及工具耗时');ax.legend();ax.grid(alpha=.2)
    fig.tight_layout();fig.savefig(figures/'timing.png', dpi=200);fig.savefig(figures/'timing.svg');plt.close(fig)
    header = ''.join('<th>'+html.escape(str(cell))+'</th>' for cell in table[0])
    content = ''.join('<tr>'+''.join('<td>'+html.escape(str(cell))+'</td>' for cell in line)+'</tr>' for line in table[1:])
    details = []
    for row in rows:
        details.append(f"<details><summary>第{row['turn']}轮 · {LABELS[row['arm']]} · "+
            ('未评分' if row['passed'] is None else '通过' if row['passed'] else '未通过')+
            f" · {row['foreground_ms']/1000:.2f}秒</summary><p>用户：{html.escape(row['case']['text'])}</p>"+
            f"<p>回复：{html.escape(row['reply'])}</p><p>前台模型 {row.get('llm_ms')} 毫秒；工具 {row.get('tool_ms')} 毫秒；后台 {row['background_ms']} 毫秒。</p></details>")
    page = '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>本地模型参与记忆的多轮对照测试</title><style>body{max-width:1180px;margin:32px auto;padding:0 20px;font:16px/1.8 "Microsoft YaHei",sans-serif;color:#1b3043}table{border-collapse:collapse;width:100%}th,td{border:1px solid #d7dee5;padding:9px}img{max-width:100%}details{border-bottom:1px solid #ddd;padding:8px}summary{cursor:pointer}</style><h1>本地模型参与记忆的多轮对照测试</h1><p>2026-11-07 · 三组真实模型对照 · 虚构人物及隔离数据库</p><p>清空聊天历史后查询长期记忆。测试不涉及音视频与真实硬件，不将后台等待计入出声延迟。</p><table><thead><tr>'+header+'</tr></thead><tbody>'+content+'</tbody></table><h2>结果图表</h2><img src="figures/recall.svg"><img src="figures/timing.svg"><h2>逐轮记录</h2>'+''.join(details)+'<p><a href="report.md">完整说明与失败记录</a> · <a href="timings.csv">逐轮耗时表</a> · <a href="rounds.json">原始测试数据</a></p></html>'
    (root/'report.html').write_text(page, encoding='utf-8')
    print({'rounds':len(rows), 'scored_failures':len(failures), 'report':str(root/'report.html')})


if __name__ == '__main__':
    main()
