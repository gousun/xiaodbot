# 0002 — ZCode 自述对接接口与协作方式

- **编号**: 0002
- **背景**: DSH Lead 目前是**逆向**出来的对接方式（靠读 `zcode.cjs` 与 `app.asar` 才找到 `ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 等三个环境变量，headless `-p` + `--resume` 可用）。这套路子能跑，但属于外部猜测。现在要你**以 ZCode 自身为准**，把对外可用的对接面讲清楚，并给出你推荐的协作方式。你是当事人，你最清楚。
- **具体动作**（每一条都要**真的跑命令/读文件**验证，不许凭印象写）:
  1. `node E:\zcode\resources\glm\zcode.cjs --help` 与 `doctor`，逐项说明每个参数/子命令在对接口中的用途。
  2. `app-server --stdio` —— 桌面版就是用 `ZCode.exe zcode.cjs app-server --stdio --surface desktop` 起来的。请说明这个 **ZCode Protocol** 的：
     - 传输与帧格式（换行分隔 JSON？JSON-RPC 2.0？自定义 envelope？）
     - 初始化握手（要发什么、会回什么）
     - 一轮对话的方法名/字段（发消息、收流式事件、中断、结束）
     - 有无文档、schema 或可 `--help` 的入口；找不到就明说"未找到"，并给出你实际观察到的证据（例如抓一段 stdio 交互）
     - **最小可用示例**：一段能让人复制的 JSON 序列
  3. 会话持久化：session 存哪（`~/.zcode/cli/db/db.sqlite`？rollout jsonl？），`--resume`/`--continue` 的确切语义，会话能否跨进程/跨机器复用，并发同一 session 会怎样。
  4. 除 CLI/app-server 之外，还有没有别的对接面：本地 HTTP/WebSocket 端口、named pipe、MCP（`.mcp.json`）、hooks、plugins、skills、slash commands、`--attach` 附件、`--target` 目标、`--surface`。逐项说明"是否能被外部 agent 用来驱动你"。
  5. 权限面：`--mode build|edit|plan|yolo` 的实际差别；`--disallowed-tools` 的粒度（工具名？通配？）；headless 下的默认权限与危险动作边界。
  6. **推荐方案**：外部 agent（DSH）要和你长期协作，你推荐哪种接口组合？给出：推荐接口 + 消息格式 + 最小示例 + 坑（至少 3 条）+ 你不推荐的方式及原因。
  7. **对我们现有 bridge 的评价**：读 `.agent-bridge/zcode-bridge.cjs`、`zcode-dispatch.cjs`、`PROTOCOL.md`，指出哪里做得对、哪里有隐患（例如环境变量注入是否会被版本升级破坏、`--resume` 并发、上下文窗口增长、错误码处理），并给出具体改进建议。
- **交付物**: `.agent-bridge/inbox/0002-zcode-integration.md`
- **验收标准**:
  - 上面 7 项逐项有对应小节，不许漏项；
  - 每条结论都带"证据"（真实命令 + 真实输出摘录），看不出来的写 UNVERIFIABLE 并说明尝试过什么；
  - 至少有 1 个**可直接复制运行**的最小对接示例；
  - "推荐方案"必须是明确选择（不许"都可以，看情况"）。
- **边界**: 只读调研 + 只允许新建 `.agent-bridge/inbox/0002-zcode-integration.md`。**禁止**修改仓库已有文件、禁止改 `.git`、禁止改 `.agent-bridge/` 下任何已有文件。禁止执行任何破坏性命令。
- **时间盒**: 8 分钟。
