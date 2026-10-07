# 交接文档 — spheribot 上位机（语音对话 + 动作决策）

> 面向接手的 AI/开发者。写于 2026-10-07 13:20 (+08)。
> **请先读第 1、2、8 节**（项目是什么、现在的状态、必须知道的坑），再动手。

---

## 1. 项目是什么

**spheribot**：瓦力式履带桌面机器人的**上位机（PC 端）**。ESP32 通过 WiFi WebSocket 把音频/指令发到 PC，
PC 做「ASR → 决策/生成 → TTS + 动作指令」，再把结果回给机器人。

**用户的核心诉求（按重要性）**

1. **语音回复尽量 3 秒内**（长回复如讲笑话可放宽）；
2. 机器人能**记住事情**，下次问要能回忆起来；
3. 动作要合理——**只有 5 个关节 + 2 条履带**（见 §8 硬约束）；
4. 讲笑话/闲聊**不要把文字写进记忆**，只留动作记忆；
5. 机器人名字：**小a**。

**代码根目录**：```robot/pc/```（下文所有相对路径都相对它）

---

## 2. 当前状态（接手时的事实）

| 项 | 值 |
|---|---|
| 单测 | **720 tests — OK**（命令见 §7） |
| 最新提交 | ```7034c4c```（人格进化改 200 轮触发） |
| LLM/Agent 模型 | **Ark + ```glm-5.3-flash```**（用户要求临时用 GLM 跑测试，**不要擅自换回 DeepSeek**） |
| DeepSeek 备份 | ```robot/pc/config.deepseek-backup.json```（用户同意前不要还原） |
| 记忆库 | ```robot/pc/memory.db```（真实库，16 个索引节点 / 11 条记忆；改代码时**别弄坏它**） |
| Laya 服务 | ⚠️ **刚被 kill（job pwsh-662），需要重启**（见 §6） |
| UI 服务 | 默认端口 8099，关网页后自动关闭 |

### ⚠️ 已知未决
- **延迟**：GLM 下同步回复平均 **~5.6s**，**不满足 3s 目标**（DeepSeek 下实测 2.05s）。GLM 默认会推理（reasoning_tokens>0）且 API **明确拒绝** ```thinking.type=disabled```。
- **agent 慢**：单轮 30~50s、消耗 13~25k tokens（多步 + 工具 schema）。
- **完整 300 轮压测未跑完**（曾因僵死任务拖慢而中止）。
- 用户的真实 UI 长时间运行**未验证**过（只在脚本环境验证）。

---

## 3. 决策/路由架构（最关键的部分）

用户输入进来后，按**四层**依次尝试，都不中才走 agent：

| 层 | 机制 | 耗时 | 说明 |
|---|---|---|---|
| **L1 确定性匹配** | ```match_memory_exact```：输入包含 keyword / title 相等 / 共享 2 字组（排除停用词） | **0ms** | 主力，命中率最高 |
| **L2 Laya embedding 初筛** | 取 top-k 候选 | ~30ms | 只做粗筛 |
| **L3 LLM 精排** | 在同义**宽松**提示词下选一条或 none | 1~2s | |
| **L4 Laya 逐层粗路由** | 每层在「子节点 description + 逃生项 ```__none__```」里选 | 26ms/层 | 选项=子节点描述 |
| **都不中** | → 后台 agent（造动作/写记忆） | 9~50s | **reply-first**：先秒回文本，动作后台补 |

### ⚠️ 已被实验证伪的方向（**不要重做**）
- **Laya 不能做中文细粒度意图判别**（noul / 4 选 1 / ```kind``` 预路由**全部失败**，且对顺序敏感）；
- **Laya 的 encoder 余弦被压缩在 0.80~0.93，无区分度**（不相关句 0.901 > 正确句 0.886）
  → 所以 ```semantic_hit_score``` 默认 **1.01**（不可达）**强制走 LLM 精排**；```use_preroute``` 默认 **false**；
- 「全 LLM、不要 agent」会导致**没有动作、没有记忆**；
- 六轮调 Laya 阈值是**错误方向**，别再调。

### reply-first 两段式（用户要求"未命中也要先回话"）
- 未命中时**先**用 LLM 秒回文本给用户，**再**后台跑 agent 补动作/记忆（```_pending_actions``` 队列，UI 轮询 ```/api/pending_actions```）；
- ⚠️ **待处理动作必须按 ```text``` 字段关联到对应气泡**（记录里有 ```text``` 字段），否则动作标签会显示错位。

---

## 4. 记忆机制

**两级结构**
- ```index_node```：树（```path``` / ```parent_path``` / ```label``` / ```description```），路径形如 ```greeting/hello```，**无 root 节点、不能为空**；
- ```memory```：挂在某个 ```index_path``` 下，含 ```title/keywords/reply_text/action_json/expression/need_agent/notes/hit_count```。

**⚠️ 节点 ```description``` 是路由选项本身**——必须写清「什么时候该选我、不是什么时候」。
实测：**空 description 会让该节点在路由中必败**（这是"向前走写了记忆还是 MISS"的根因，现已加兜底合成，绝不给 Laya 传空串）。

**keywords 是命中的命门**：要覆盖多种说法 + **2~4 字短核心词** + **提问式变体**
（如「记一下，我家住在幸福小区5栋」→ ```原话,住哪,住在哪,住哪儿,家在哪,住址```）。

**维护（全在 idle 做，互不阻塞）**
| 任务 | 说明 |
|---|---|
| organize | 补空描述、合并同义条目 |
| **隐式事实扫描**（新） | 读「上次扫描至今」的全部对话，找**没说要记但值得记**的信息（水位线表 ```fact_scan```，不足 6 条不调模型，失败不推进水位线） |
| 上下文压缩 | 旧对话压成 ≤300 字摘要 |
| **人格进化** | **累计满 200 轮**且当日 <20 次 → 改进人格（水位线用**对话 id**，不是时间戳） |

**两条代码级硬规则（不靠提示词）**
- **闲聊/笑话不写文字记忆**（只留动作记忆）：```looks_like_chitchat()``` + 删除纯文字记忆；
- **显式「记住…」走确定性写入**：```looks_like_remember_request()``` + ```_memorize_explicit_fact()```，且这类输入**跳过召回层**（"告诉你新事"≠"查询旧记忆"）。

---

## 5. 关键文件

| 文件 | 作用 |
|---|---|
| ```pipeline.py``` | **编排核心**：路由、reply-first、idle 四件事、记忆兜底、闲聊过滤 |
| ```llm_reply.py``` | LLM 回复、提示词常量、LLM 精排、摘要；```thinking``` 可配 |
| ```memory_store.py``` | SQLite：索引树/记忆/对话/摘要/人格/水位线 |
| ```agent_brain.py``` | 工具调用 agent（14 个工具）+ organize + 隐式事实提取 |
| ```laya_client.py``` | Laya 客户端、守卫逻辑（部位互斥等） |
| ```ui_server.py``` | HTTP/WS 服务 + 看门狗自动关闭 |
| ```run_robot.py``` | 启动入口（```--no-auto-shutdown``` / ```--restart-laya```） |
| ```config.json``` | **gitignored** 运行时配置（密钥在这里） |

**协作通道**：```.agent-bridge/```（```inbox/``` 收报告、```outbox/``` 发简报、```zcode-dispatch.cjs``` 派活给 zcode）
——注意 ```inbox/``` 是 **gitignored**，文档只在磁盘上。

---

## 6. 环境与服务（接手先做这件事）

### ⚠️ Laya 服务刚被 kill，需要重启
`````````powershell
# 启动 Laya（端口 7861）；首次会加载模型，较慢
$env:HF_ENDPOINT='https://hf-mirror.com'; $env:HF_HOME='F:\laya\.hf_cache'; $env:PYTHONUTF8='1'
Set-Location 'E:\PROJECTS\spheribot\robot\pc'
& 'F:\laya\.venv\Scripts\python.exe' laya_service.py --warmup
`````````
- **必须确认 ```http://127.0.0.1:7861/health``` 返回正常**，光看端口在监听不够
  （曾出现"端口在听但 health 挂"+ 4 个重复实例，导致 ```run_robot``` 等超时）；
- 排障用 ```run_robot.py --restart-laya```（会检测僵死实例并清理）。

**其它端点**：UI ```http://127.0.0.1:8099```；Laya ```:7861```；Laya 自带 UI ```:8099```（另一处）。

---

## 7. 开发约定（**踩过的坑，务必遵守**）

### 测试命令必须是这样
`````````bash
cd robot/pc && python -m unittest discover -s tests
`````````
- ⚠️ **不要**用 ```python -m unittest tests.xxx```——会被 site-packages 里的同名 ```tests``` 包遮蔽；
- 当前 **720 tests 全绿**。**每次交付后必须自己跑一遍**（zcode 交付常带测试侧 bug）。

### ⚠️ GLM/Ark 的坑（都在 ```config.json```）
- **```max_tokens``` 不能太小**：GLM 默认推理，实测 ```max_tokens=200``` 时 193 个 token 被推理吃掉
  → ```finish_reason=length```、**正文为空** → 用户听到"抱歉，这一下我没答上来"（曾占 8~13%）。
  现设 **1000**；重试时会自动放宽到 ×4（≥1500）。
- **```thinking``` 参数**：Ark/GLM **拒绝** ```thinking.type="disabled"```（400 InvalidParameter）。
  配置里写 **空字符串 ```""```** 表示**不带该参数**；写 ```null``` 会被配置加载器跳过而回落到默认值（踩过）。
- **```agent.timeout``` 要给足**：默认 60s 会超时，现设 **120**；```agent.max_tokens``` 设 2000。

### 其它
- **不引 CDN/npm**；只用 stdlib + 现有依赖；
- 改配置注意 ```config.json``` 是 gitignored，改动**只在本地**；
- 老库 ```memory.db``` 的 ```memory``` 表**还留着 ```satisfaction``` 列**（功能已删，代码不读它，无害残留）。

---

## 8. 硬约束（写动作/提示词时绝不能违反）

- **整机只有 5 个关节**：```left_arm_abduct``` / ```left_arm_lift``` / ```right_arm_abduct``` / ```right_arm_lift``` / ```head_lift```，角度 **0-180**（90 中立）；
- **头只能俯仰上抬，不能左右转**（没有 ```head_yaw```）；**没有腰**；
- **2 条履带**：```linear```（前后，-1..1）、```turn```（转向，-1..1）；
- **回复必须每次重新生成**（不能照抄记忆里的"上次回复"）；**动作可以原样复用**；
- 闲聊/笑话**不写文字记忆**；
- 用户在对话中的语气偏好：中文口语、短句、可爱但不过度卖萌。

---

## 9. 本次会话（2026-10-05 ~ 10-07）做了什么

按时间顺序，都已提交且有测试：

1. **reply-first 两段式**（未命中先秒回，动作后台补）；
2. 去掉满意度功能；
3. 上下文摘要 + idle 压缩；
4. **人格 + idle 自进化**；
5. 关网页自动关服务（看门狗）；
6. 闲聊不写记忆；显式"记住"能写入并能回忆；
7. **记忆是提示不是模板**（回复重新生成、动作复用）；
8. 名称改为**小a**；```thinking``` 可配；
9. **修「空回复」根因**：```max_tokens``` 被 GLM 推理吃光 → 截断（见 §7）；
10. **后台 agent 失败重试** + **僵死任务回收**（实测 5.6% 静默失败、有任务永久卡 running）；
11. **显式「记住…」确定性兜底**（原成功率仅 ~80%，且会"跑完不建记忆"）；
12. **"记住…"跳过召回层**（语义精排会把不同的"记住X"判成同一意图 → 事实丢失）；
13. **去重只认完全相同的说法**（模糊匹配会因巧合 bigram「住我」吞掉新事实）；
14. **隐式事实提取**（idle 读上次至今全部对话，找值得记的信息）——实测 5/5 提取，闲聊未误记；
15. **闲聊/笑话确定性过滤**（prompt 规则模型不稳定遵守）；
16. **派生提问式关键词**（修「我住哪」检索不到）；
17. **人格进化改 200 轮触发**（原 30 分钟）——期间修了自己引入的**时间戳秒级精度漏计** bug，改用对话 id 水位线。

**一次重要更正**：曾把「我的狗狗叫什么答成大黄」判为"记忆串线"，**受控复现证明匹配器是对的**——
真因是那条事实**没写进记忆**（已由第 11 项修复）。

---

## 10. 建议的下一步（按优先级）

1. **重启 Laya 并验证 ```/health```**，跑一次端到端冒烟（见 §11）；
2. **真实 UI 长时间运行验证**（目前只在脚本里验证过）；
3. **重跑完整 300 轮压测**（用 ```.agent-bridge-corpus300v2.jsonl```，独立库，别污染 ```memory.db```），
   看命中率/兜底/延迟/token 的全量数据；
4. **延迟优化**（3s 目标在 GLM 下达不到）——考虑换模型或缩短 agent 路径；
5. 用户的决定：**允许一定重复记忆**（不做激进去重）——已记录，别再提合并。

---

## 11. 冒烟验证（接手后建议先跑）

`````````python
import json, os, sys, tempfile
sys.path.insert(0, r"E:\PROJECTS\spheribot\robot\pc")
os.chdir(r"E:\PROJECTS\spheribot\robot\pc")
cfg = json.load(open("config.json", encoding="utf-8"))
cfg.setdefault("memory", {})["db_path"] = os.path.join(tempfile.mkdtemp(), "m.db")   # 用临时库
from memory_store import MemoryStore
from laya_client import LayaClient
from llm_reply import ReplyGenerator
from agent_brain import AgentBrain
from pipeline import ProcessingPipeline
store = MemoryStore(cfg["memory"]["db_path"])
pipe = ProcessingPipeline(store, laya=LayaClient(base_url="http://127.0.0.1:7861", timeout=25),
                          reply=ReplyGenerator(config=cfg), agent=AgentBrain(store, config=cfg), config=cfg)
for t in ["你好", "往前走一点", "记住我的生日是3月5日", "我生日是哪天"]:
    r = pipe.process(t)
    print(t, "->", r.hit, str(r.reply_text)[:40])
`````````
预期：4 条都有回复；第 3 条写入记忆；第 4 条能答出「3月5日」；**不应**出现「抱歉，这一下我没答上来」。

---

## 12. 与 zcode（另一个 AI）协作

用户原本安排：**DSH agent 主导规划/派活/验证，zcode 执行实现**。

`````````bash
node .agent-bridge/zcode-dispatch.cjs <brief.md> --write [--fresh] [--timeout-min=N]
`````````
- 需要环境变量 ```ZCODE_BUILTIN_PROVIDER_CONFIG_FILE``` / ```..._BUNDLED_CONFIG_FILE``` / ```ZCODE_PERSONAL_PROVIDER_CONFIG_FILE```；
- **权限矩阵**：```build```=只读；```edit```=可写但**不能执行命令**；只有 ```yolo``` 两者都能
  → **所以 worker 不能跑测试，测试必须由主导方代跑**；
- worker 上下文会满，用 ```--fresh```；它会周期性耗尽额度，失败时仓库可能留红测试，**交付后必跑测试**；
- 交付常带**测试侧 bug**（键名写错、顺序假设、fixture 造错）——**先读断言再改实现，不要为了过测试而弱化测试**。

---

## 13. 文档位置

- 设计结论：```.agent-bridge/design/MEMORY-ROUTING-DESIGN.md```
- 未决问题：```.agent-bridge/OPEN-QUESTIONS.md```
- 本次各任务验收报告：```.agent-bridge/inbox/0052-verify.md```、```0053-verify.md```、```0054-verify.md```、```0055-verify.md```、
  ```C-not-a-bug.md```、```decision-allow-duplicates.md```、```nightly-report.md```、```nightly-report-2.md```、```stress300-report.md```
  ⚠️ ```inbox/``` 是 gitignored，**只在磁盘上**（重要内容建议抄一份进仓库）
