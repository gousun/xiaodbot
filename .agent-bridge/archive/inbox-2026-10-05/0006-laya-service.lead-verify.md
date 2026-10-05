# 0006 — Lead 验收记录（含真实端到端）

- 时间: 2026-10-04 01:55 (+08)
- 背景: 0006 那一轮**被桥的 20 分钟上限 taskkill**（写了 laya_service.py / laya_client.py，未写测试与回执）；Lead 反查 rollout 找到会话 id 后补发 0006b 收尾。

## 1. 静态

```text
$ python -m py_compile laya_service.py laya_client.py   → OK
顶层 import laya/torch：无（全部函数内延迟 import）✅
```

## 2. 单元测试（Lead 代跑）

```text
$ python -m unittest discover -s tests
Ran 143 tests in 6.486s
OK
```
143 = 111 + 0006 新增 32。

## 3. 端到端（Lead 亲测，真起服务、真调 Laya）

```text
$ F:\laya\.venv\Scripts\python.exe xiaozhitemp\pc\laya_service.py --warmup
health_ok=True after 46s
HEALTH: {"ok":true,"loaded":["english","multilingual"],"device":"cuda","pid":41216}

POST /decide {"state":"你好呀，今天心情不太好", ...mood choice...}
→ DECIDE(31ms) {"ok":true,
   "answers":{"mood":{"choice":"sad","probabilities":{"happy":0.0735,"neutral":0.0617,"sad":0.8648},
                      "confidence":0.5546}},
   "routing":{"model":"multilingual", ...}, "latency_ms":25}
```
**结论：服务可用、决策正确（sad 0.86）、延迟 25–31ms、进程可正常 taskkill 清理。**

## 4. ⚠️ 重要发现：confidence 在多选项时不可信

服务 stderr 出现 Laya 自己的告警：
```text
RuntimeWarning: laya: this checkpoint ships temperatures outside [0.5, 5] which would distort
confidence; clamping choice:11+=0.1006. Treat confidence from the affected buckets as uncalibrated.
```
- 即：**选项数 ≥ 11 的 choice，Laya 的 `confidence` 未经校准，被强行 clamp**。
- 本例只有 3 个选项，sad 概率 0.8648，但 `confidence` 只有 0.5546 —— 说明 `confidence` **不等于** top 概率（它是熵派生的分数），直接拿 0.45 当阈值语义含糊。
- **风险**：记忆索引树某层子节点一旦超过 10 个，`confidence` 会系统性偏低 → 误判 MISS → 动不动就叫 agent 造新记忆。这正好打击我们最核心的路由。
- **Lead 定的规则**（已写进设计 §4.6）：判定一律用 **top 原始概率** `probabilities[choice]`，不用 `confidence`；阈值随选项数缩放；并要求与次高项拉开差距。
- 已开 0006c 小任务让 Worker 按此规则修正 `laya_client.py` 的判定语义并补测试。

## 判定

`0006 = DONE（服务与客户端可用，Lead 端到端实测通过）`，但路由判定语义需按 §4.6 修正（0006c）。
