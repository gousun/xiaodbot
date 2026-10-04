# 0007 — llm_reply.py（普通 LLM：单块记忆上下文 → 语音回复）

- **编号**: 0007
- **权限档**: edit。**你不能执行命令**，不要跑 python；测试由 Lead 代跑。回执状态写 `READY`。
- **背景**: 命中记忆后，把**该单块记忆**当上下文，让普通 LLM 生成一句简短口语化回复。设计见 `.agent-bridge/design/ROBOT-PROCESSING-STAGE.md` 第 7 节。
- **硬约束**: **thinking 必须 disabled**（开思考首字延迟从 0.66s 涨到 6s）。Agent 才开思考（0008），别混。

## 关键：复用现有模块，不要重写 HTTP 客户端

`xiaozhitemp/pc/llm_cloud.py` 已有 `CloudLLM`：
```python
CloudLLM(base_url, api_key, model, temperature=0.7, max_tokens=None,
         system_prompt=None, thinking="disabled"/"enabled"/None, timeout=60.0)
async for delta in llm.stream_chat(user_text): ...   # 异步流式；__call__ 同义
```
**直接用它**（`from llm_cloud import CloudLLM, LlmError`），你只负责"记忆上下文 → 提示词 → 收集流式增量 → 清洗输出"。

## 允许创建/修改这 2 个文件
1. `xiaozhitemp/pc/llm_reply.py`
2. `xiaozhitemp/pc/tests/test_llm_reply.py`

## API（名字照用）

**纯函数（无 IO，必须好测）**
- `build_memory_context(memory: Mapping[str, Any]) -> str`
  把一条记忆格式化成紧凑上下文，形如：
  ```text
  【记忆块】标题：打招呼
  关键词：你好, 嗨
  上次回复：你好呀，我是小 S
  备注：用户喜欢被叫"小 S"
  动作：wave（挥手打招呼）        ← 无动作时不出现这一行
  满意度：满意                      ← satisfaction 为 None 时不出现
  ```
  要求：字段缺失/为 None/空串要安全跳过；`action` 可能是 dict（取 `label` 或 `name`）也可能是 None；**不许抛异常**。
- `build_messages(user_text: str, memory: Mapping[str, Any] | None, *, history: Sequence[Mapping[str,str]] | None = None) -> list[dict]`
  产出 OpenAI 风格 messages：system（人设 + "回答简短口语化，通常 50 字以内" + 只依据记忆块，不要编造）+ 可选 history + user（`build_memory_context` 拼上本次用户输入）。
  `memory=None`（MISS 兜底场景）时仍要能产出合法 messages，并明确告诉模型"没有相关记忆"。
- `clean_reply(text: str) -> str`：去掉首尾空白、成对引号、模型爱加的 `"回复："` 前缀、多余换行；**空结果返回空串**（由调用方决定兜底）。

**生成器**
- `class ReplyGenerator`：`__init__(self, client=None, *, config=None, client_factory=None)`
  - `client` 可注入（测试用假客户端）；不注入时用 `client_factory` 或默认从 config 造 `CloudLLM`（`thinking="disabled"` 强制）。
  - `async def generate(self, user_text, memory=None, *, history=None) -> str`：消费 `stream_chat` 的异步迭代器，拼接后 `clean_reply` 返回；底层抛 `LlmError` 时**原样抛** `LlmError`（不要吞）。
  - `def generate_sync(self, user_text, memory=None, *, history=None) -> str`：同步包装（无事件循环时 `asyncio.run`；已在循环里则开新线程跑，别炸）。
  - `def generate_with_fallback(...) -> tuple[str, bool]`：失败或空结果时返回 `(兜底文本, True)`；兜底顺序 = 记忆里的 `reply_text` → 模块常量 `DEFAULT_FALLBACK`；成功返回 `(文本, False)`。**不许静默**：失败要 `logging.warning`。
- `load_reply_config(config: Mapping[str, Any] | None = None, path="config.json") -> dict`：从 `config.json` 的 `llm` 段取 base_url/api_key/model/temperature/max_tokens/system_prompt/timeout，读不到用模块默认值；`api_key` 缺失不要抛异常（留给调用方判断）。

## 测试（`tests/test_llm_reply.py`）
`unittest`（异步用 `asyncio.run` 或 `IsolatedAsyncioTestCase`），**至少 18 个**，必须覆盖：
`build_memory_context` 全字段/缺字段/空记忆/无动作/满意度 None/action 为 dict；`build_messages` 结构（system+user 存在、有 history 时顺序正确、memory=None 时的措辞）；`clean_reply` 去引号/去"回复："前缀/去多余换行/空串；`generate` 正常拼接多段增量；`generate` 遇 `LlmError` 原样抛出；`generate_with_fallback` 用记忆 reply_text 兜底、无 reply_text 时用常量兜底、成功时 fallback=False；`generate_sync` 可用；注入假客户端时**确认 system_prompt 里含 thinking 关闭的配置传递**（断言假客户端收到的构造参数里 thinking == "disabled"）；`load_reply_config` 缺段/缺键不炸。
- 假客户端写成 `async def stream_chat(self, user_text)` 的 async generator，**不许真连网**。

## 约束
- stdlib only（`asyncio`/`json`/`logging`/`typing`），可 import 本仓库的 `llm_cloud`。
- 风格对齐 `protocol.py` / `action_model.py`。不许改 `llm_cloud.py` 等其它文件。

## 时间盒
15 分钟。做完就交。
