# 0035 回执 — 收回 0034 副作用 + 兜底描述拼 keywords（根因修复）

状态: READY
（edit 档不能执行命令，测试由 Lead 代跑；robot/pc 下 `python -m unittest discover -s tests -v`）

## A. 收回 0034 副作用（robot/pc/laya_client.py + config.example.json）
- 新配置 `none_fallback_min_prob`（默认 **0.25**，进 `DEFAULT_CONFIG[laya]` 与 example；config.json 未动）。
- 逃生项低于 `none_override_min_prob` 时：`_pick_real_override` 选出的最佳真实节点还要 **p1 ≥ 地板** 才落地；否则 **MISS**，reason=`"第 N 层逃生项概率不足且无高置信节点（保守 MISS，none_p1=0.xx）"`。override 为 None / 概率缺失 / 低于地板三种情况都走保守分支。

## B. 根因修复：兜底描述含真实说法（laya_client.py）
- `_fallback_node_description` 重排为：`label（用户说法：kw1, kw2, …）`＋可选段 `涉及：…`／`相关记忆：…`；全部为空才回退「与 label 相关的内容」。
- keywords 来源：该节点**含子孙**的全部记忆的 keywords，逗号拆分、**去重、保持首见顺序、最多 12 条、每条截断 12 字**；只读不写库（沿用 include_descendants 通道）。

## agent 侧（robot/pc/agent_brain.py，只动文本）
- `create_index_node` 与 `remember` 工具描述、miss prompt 均追加：description 必须包含 **2~4 个用户可能说的例子**（如：用户说 往前走 / 前进 / 再走一次 时选这个）。

## 测试（新增 11 例 ≥9）
- **A**（`TestNoneFloor` 2 例）：__none__ 0.81 + 最佳真实 0.18 → MISS（reason 含「保守 MISS」「无高置信节点」）；地板调成 0.15 → 0.18 落地 HIT。
- **0034 既有用例按新语义调整**（__none__ 相关，简报允许）：三个用例的真实节点概率 0.15/0.18 → 0.30（≥ 新地板），断言不变；`test_none_only_option_still_miss` 的 reason 断言从旧文案改为「保守 MISS/无高置信节点」。
- **B**（`TestFallbackKeywords` 5 例）：子孙记忆的 keywords 拼进「用户说法：向前走, 往前走, 前进」；去重（向前走只出现一次）+ 保序 + 12 条截断（词12 有、词13 无）；单条超 12 字截断（前 12 字在、尾部不在）；空 keywords 不报错不出该段；读时兜底不写库（movement description 仍为空）。
- **关键回归**（1 例）：root=motion 空描述 + forward 子节点 + 记忆 keywords 含 向前走；输入「再往前走一次」，fake 给 motion 0.6 / __none__ 0.3 → 最终 **HIT**，且传给 Laya 的 criteria 里 motion 描述含「向前走」。
- **agent 侧**（2 例）：create_index_node 与 remember 工具描述含「例子」；miss prompt 含「用户可能说的例子」。

## 证据
无（edit 档禁止执行命令）。静态自查：`_merge_config` 白名单含新键；地板比较对 None 全防护（override 为 None / 概率缺失 / 低于地板三路同归保守 MISS）；0028 既有兜底用例（含「涉及：forward」「相关记忆：向前走」断言）在新格式下仍通过（单条子串与分隔符无关）；pipeline/memory_store/web 零改动；config.json 未动。

阻塞: 无
疑问: 无
建议下一步: Lead 代跑全量 unittest；重放 route-diagnosis 里的两条例证（再往前走一次 / 转个圈给我看）——预期 criteria 里出现「用户说法」段、不再落到保守 MISS。
