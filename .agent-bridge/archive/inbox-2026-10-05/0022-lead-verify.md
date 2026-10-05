# 0022 验收：R3 确定性寒暄判定 —— 真链路实测通过

- 时间: 2026-10-04 19:05 (+08)
- 单测: `Ran 413 tests — OK`
- 真链路（真 DeepSeek；空索引，未起 Laya 也能判）：

| 输入 | 耗时 | 走 agent | reason | 动作 |
|---|---|---|---|---|
| 你好呀 | **3.2s**（改前 13.8s） | False | `miss_trivial_llm:greeting` | None |
| 今天天气怎么样？ | **1.4s** | False | `miss_trivial_llm:simple_question` | None |
| 往前开一点然后左转 | 14.2s | **True** | 索引为空 | `forward_then_left` ✅ |

## 结论

- 寒暄 **13.8s → 3.2s**（约 4.3 倍），简单提问 **1.4s**；
- **fail-safe 方向正确**：动作请求没有被误判成寒暄，照旧走 agent 并生成了动作；
- 顺带修掉了 0019 的空索引短路问题（确定性规则不依赖 Laya）；
- 记忆库只新增了 1 条（动作那条），寒暄没有乱建记忆 —— 符合 R1「由 agent 判断」的口径。
