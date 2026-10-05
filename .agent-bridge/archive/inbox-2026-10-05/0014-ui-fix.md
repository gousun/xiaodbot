# 0014 回执 — UI 修复：手臂可见 + 瓦力比例 + 表情放大 + 布局收口

状态: READY（代码就绪，待 Lead 跑测试与截图复验；本轮未执行 python/unittest）

改动:
- `robot/pc/web/index.html` — 169 行重写为**单 SVG 整机**（viewBox `-10 0 340 640`）：
  - **比例**：头（240×240 圆屏）高度 240/640 ≈ 37.5%（≈1/3）；脖子 46px 明显可见 + 颈关节圆；机身 180×222 方形大块（y280-502）；履带 452-620 置底承重。整机填满左栏（CSS `width:100%`）。
  - **双手**：肩关节圆(78/242,310) + 大臂 + 肘关节 + 小臂 + **掌板 + 两指夹爪**（hand-*-finger-a/b），臂色 #7b8fa8/#93a8c4/#c3d2e4 与深色履带、机身明显拉开，绘制在履带之上、含 10° 常驻外倾角——静止时也"挂在机身两侧看得见"。
  - **履带对称**：左右同构（齿纹带 88×168 + 2 大轮 + 1 小轮），镜像坐标。
  - **屏幕质感**：圆屏加内发光描边（随表情变色）+ radialGradient 暗角。
  - 全部机身件包进 `<g id="body">`（turn/linear 的整车转向/位移作用于此组）；head 组绕颈关节 (160,252) 随 head_lift 转动。
  - 骨架调试 overlay 文本位置更新；既有控件（骨架/语音/⚙设置/满意度）全部保留。
- `robot/pc/web/robot.js` — 742 行重写：
  - 渲染几何随新整机更新：abduct 绕肩 `(78/242,310)`、含常驻外倾（左 `-(90-v)*0.5-10`，右镜像），lift 绕肘 `(78/242,388)`，夹爪开合仍由 lift 驱动（抬得越高张越开），head 改为 SVG 组旋转（不再用 CSS wrapper），履带纹理滚动+整车转向/位移（转向绕后轴 160,600）。
  - **五官放大 ~40%**：眼 18×25（原 14×19）、瞳孔 7.5×10、瞳孔活动半径 9、嘴 stroke 8 / 曲率 20 / 开口椭圆 15×15（原 6/12/11×13）；形状路径（arc/line/star/heart）同步放大；glow 描边随表情变色。
  - **对话历史**：新增 `loadConversationHistory()`，进页 `GET /api/conversation?limit=20` 按角色渲染气泡。
  - sampleAction / sampleExpression 语义与 0010/0012a 保持逐条一致（未改采样逻辑，只改渲染目标）。
- `robot/pc/web/style.css` — 157 行：`html/body 100%` + body flex column + `main flex:1` 左右栏等高（align-items: stretch）；`#history flex:1 + overflow-y:auto`（自适应内容、内部滚动、无大片空黑）；`#side-panel max-height + overflow-y:auto`；`.job-row`/`.bubble` 加 overflow-wrap、job summary 超 60 字截断；对比度提档：机身 #566680+浅描边、面板 #161e2a/边框 #324055、履带 #2a333f+浅齿纹。
- `robot/pc/ui_server.py` — 仅加一个只读接口：`GET /api/conversation?limit=20` → `{"ok":true,"turns":[...]}`，取 `store.recent_turns(limit)`；limit 非法回落 20、上限 200；**ctx 无 store → `{"ok":true,"turns":[]}`**（不 500）。
- `robot/pc/tests/test_ui_server.py` — 追加 **6 个**（43→49）：返回结构与字段齐全、limit 生效（最近 2 条正序）、limit 非法回落/超大截断、无 store 返回空数组（不 500）、空库空数组、响应体不含密钥类字段。

证据:
- `wc -l`（0013 后基线 → 本轮）：index.html 169、robot.js 742、style.css 157、ui_server 约 520、test 约 585。
- 视觉评审 6 条逐项落实对照：①双臂两段式+夹爪、亮色独立分组、外倾常驻角 ✓ ②履带左右同构（齿纹+2 轮+1 轮）✓ ③头 240/640≈1/3、机身 180×222、脖子 46px ✓ ④眼/嘴放大 35-67%、内发光+暗角 ✓ ⑤对话历史拉取渲染+面板内部滚动 ✓ ⑥机身/面板对比度提档 ✓。
- robot.js ↔ index.html id 交叉核对（含新 `body` 包裹组——自查发现缺它会让 applyState 的 turn/linear 变换空引用崩溃，已补上）。
- 约束遵守：后端 stdlib only；前端无 CDN/npm；未动 expression_model/memory_store/pipeline/agent_brain/action_model 逻辑；未动 config.json。
- 未跑 python（按简报），测试与截图复验由 Lead 代做。

阻塞: 无

疑问（需要 Lead 注意的假设）:
1. **外展极端值会轻微出画**：abduct=0 时左手指尖约到 x=-9（viewBox 左缘 -10 内）——可接受；若动作库出现更极端的外展，把 applyState 里的 0.5 系数再调小即可。
2. **头/车身的复合旋转**：body 整组随 turn 转 ±3°，head 嵌套其中再叠加 head_lift ±12.5°——两层变换在 SVG 里按嵌套顺序复合，肉眼应为"车身微转 + 头独立抬头"，截图复验时留意。
3. 对话历史只渲染文本气泡（不带路由可视化回放）——历史 trace 不落库，如需回放得存 package，超出本轮范围。
4. 历史气泡上限 20 条（limit 可调）；更早的对话仍在 conversation 表里。

建议下一步: Lead 代跑 `python -m unittest discover -s tests -v`（49 个 ui_server 测试应全绿），再用无头截图复验 0015a 清单六条是否闭合（尤其双臂与比例）。
