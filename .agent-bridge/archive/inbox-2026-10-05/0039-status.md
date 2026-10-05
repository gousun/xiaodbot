# 0039 交付状态：三层召回已上线，但 Laya embed 层不工作（Lead 接手修复中）

- 时间: 2026-10-05 01:35 (+08)
- 单测: `565 tests — OK`（Lead 修完 3 个红后全绿，提交 `8574852`）

## 一、过程：zcode 额度用尽，Lead 接手

- 中断原因: `You have exceeded the 5-hour usage quota. It will reset at 2026-10-05 04:05:38`；
- Lead 接手修掉 3 个红：
  1. pipeline 测试用了假 id 42（库里没这条记忆）→ 改为建真实记忆并引用其 id；
  2. `shortlist_memories` 把 keywords+title+reply **拼成一整段**算相似度，被长文本稀释 → 改为**逐字段算、取最大值**（这是实现缺陷，不是测试问题）；
  3. embed 测试假设候选顺序 = 创建顺序，实际按 index_path 排序（greeting 在 motion 前）→ 测试改为**按文本内容给向量**，与顺序无关。

## 二、实测：三层里有两层真正生效

库中预置一条「向前走」记忆（keywords=向前走,往前走,前进），再发相似指令：

| 输入 | 结果 | 靠哪一层 |
|---|---|---|
| 往前走两步 | ✅ 命中 | 确定性匹配（keyword=往前走） |
| 向前移动一下 | ✅ 命中 | 确定性匹配（keyword=向前） |
| 往前开 | ✅ 命中 | 确定性匹配（keyword=往前） |
| **往前挪一点** | ❌ **MISS** | 应为语义召回层，**未生效** |
| 今天天气怎么样 | ❌ MISS（正确） | 新意图，走 agent |

## 三、根因：`/embed` 拿不到向量

- 重启 Laya 服务后，`/embed` 端点**存在**（不再是 404），但调用返回：

```text
HTTP 400 {"ok": false, "error": "encoder returned a non-list vector", "error_type": "ValueError"}
```
- 即：**编码器入口找错了**（返回的不是 list，可能是 tensor / 生成器 / 需要额外转换）；
- 后果：`shortlist_memories` **每次都退回 2-gram Dice**；而「往前走」vs「往前挪一点」的 Dice 只有 **0.33**，低于 `min_score=0.45` → 候选为空 → **LLM 精排层也拿不到候选**，整条语义链路空转；
- **注意**：之前用 PowerShell 测出 400 时我误以为是中文编码问题，换 Python 复测后才拿到真实错误 —— 排错方向也要用对工具。

## 四、下一步（下一轮第一件事）

1. 修 `laya_service.py` 的编码器调用：探明 Laya 正确的 embed 入口（`laya.shortlist.embed_fn_from_agent` / 模型 encoder 的输出类型），必要时 `np.asarray(...).tolist()` 转换；
2. 修好后用 `.agent-bridge/tmp/embed_test.py` 直接验证「往前走 vs 往前挪一点」的余弦应显著高于无关文本；
3. 再跑一次相似指令探针（`semantic_probe.py`），确认「往前挪一点」能命中；
4. 最后跑 3 轮重复的长对话验证，给出命中率对比。
