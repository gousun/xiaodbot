# 0007 回执 — llm_reply.py（普通 LLM：单块记忆上下文 → 语音回复）

状态: READY（代码就绪，待 Lead 跑测试；本轮未执行 python/unittest）

改动:
- `xiaozhitemp/pc/llm_reply.py` — 329 行，新建。
  - **纯函数**：`build_memory_context(memory)`（【记忆块】六行格式；字段缺失/None/空串安全跳过；action 取 `name（label）`/`name`/`label`/字符串，None/空 dict 不出"动作"行；satisfaction 1/True→满意、0/False→不满意、None/其它→不出行；**任何怪值都不抛异常**）；`build_messages(user_text, memory, *, history)`（system=人设+“50 字以内”+“只依据记忆块不要编造”规则 + 可选 history（非法条目跳过）+ user=记忆块/“（没有相关记忆）”拼“用户说：…”）；`clean_reply(text)`（去首尾空白、成对引号（直/弯两种）、`回复：/回复:/答复：/答复:` 前缀（可嵌套，迭代至稳定，上限 6 轮）、多余换行折叠为单换行；空结果返回空串，None 也返回 ""）。
  - **配置**：`load_reply_config(config=None, path="config.json")`（config 映射优先于读文件；文件缺失/JSON 坏/段缺失/键缺失一律回落默认，不抛异常；api_key 缺失为 ""；temperature/timeout/max_tokens 做容错强转；**thinking 键被刻意忽略**）。
  - **生成器**：`ReplyGenerator(client=None, *, config=None, client_factory=None)`；client 注入 > client_factory > 默认 CloudLLM（构造时**强制 `thinking="disabled"`**，system_prompt=人设+记忆规则）；`async generate()` 消费 `stream_chat` 异步迭代器拼接后 clean，`LlmError` **原样上抛**；`generate_sync()`（无循环 asyncio.run，已在循环内开 daemon 线程跑新 loop，异常跨线程原样重抛）；`generate_with_fallback()` → `(文本, False)` 或失败/空结果 `((memory.reply_text | DEFAULT_FALLBACK), True)`，失败必 `logging.warning`（logger `xiaozhi.llm_reply`），非 LlmError 异常不吞（视为 bug 上抛）。
  - **复用而非重写**：`from llm_cloud import CloudLLM, LlmError`。因 `CloudLLM.stream_chat(user_text)` 只收一段 user 字符串（system 在构造参数里），`generate` 把 history 折叠为“用户说：/机器人说：”文本行 + 记忆块 + 本轮输入，与 `build_messages` 共用 `_user_payload`/`_history_turns`，两路措辞一致。
- `xiaozhitemp/pc/tests/test_llm_reply.py` — 348 行，**36 个 test**，全不连网（假客户端是 async generator；配置测试用 tempfile）。
  - build_memory_context 8（全字段精确串/缺字段/空记忆/无动作/action 变体/满意度四态/keywords 列表去空/怪值不抛）
  - build_messages 4（system+user 结构与措辞、history 顺序、memory=None 措辞、非法 history 跳过）
  - clean_reply 5（空白换行、成对引号、回复：前缀、嵌套引号+前缀、空结果含 None）
  - generate 6（多增量拼接、LlmError assertIs 原样抛、清洗模型口头禅、payload 带记忆块、无记忆 payload、history 在输入之前）
  - sync+fallback 5（generate_sync 可用、reply_text 兜底、DEFAULT_FALLBACK 兜底、空结果兜底均 assertLogs WARNING、成功 fallback=False）
  - 客户端构造 2（**RecordingFactory 断言收到的构造参数 thinking=="disabled"**、人设+规则进 system_prompt；空 config 用模块默认值）
  - 循环内 generate_sync 1（IsolatedAsyncioTestCase，走开线程分支）
  - load_reply_config 5（读文件 llm 段全键、文件缺失、段/键缺失不炸且 api_key=""、None/坏值回落、config 映射优先于 path）

证据:
- `wc -l llm_reply.py tests/test_llm_reply.py` → 329 / 348；`grep -c "def test_" tests/test_llm_reply.py` → 36（≥18）
- `grep -n "import llm\|from llm"` → llm_reply.py 仅 `from llm_cloud import CloudLLM, LlmError`（测试另 import llm_reply/llm_cloud），无顶层网络/第三方 import；未跑 python（按简报），测试由 Lead 代跑。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **generate 与 build_messages 的分工**：CloudLLM.stream_chat 只吃一段 user 字符串、system 来自构造参数，所以 generate 的 payload = history 文本行 + `_user_payload`（与 build_messages 的 user 消息完全同源）；system 规则通过构造 CloudLLM 时 `persona + MEMORY_RULES` 传入。若后续 pipeline 想用原生 messages 列表直调别的客户端，build_messages 可直接用。
2. config 的 `thinking` 键被**无视**（无条件 disabled）；若有人想让配置能开思考，需要明确改回来——目前按硬约束锁死。
3. `generate_with_fallback` 只捕 `LlmError`（契约内的失败）；其它异常视为 bug 上抛，不进兜底。若想要“任何异常都兜底”，一行可改。
4. clean_reply 只剥“成对”引号（直 " ' 和弯 “ ” ‘ ’），未包含「」《》（避免误伤书名/标题类正文）；多余的“回复：”前缀支持嵌套剥除。
5. 满意度非 0/1/None 的怪值（如字符串）按“无该行”处理，不抛异常。
6. DEFAULT_FALLBACK 文案我定的：“抱歉，这一下我没答上来，等我学一学再回答你。”——要换措辞改常量即可。

建议下一步: Lead 在 `xiaozhitemp/pc/` 下代跑 `python -m unittest discover -s tests -v`（36 个应全绿；累计 0004-0007 共 36+41+32+35+111 中新增部分一并验证）。
