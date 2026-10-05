# 0017 回执 — UI 收尾三项

状态: READY
（edit 档无执行权限，未跑任何命令与浏览器验证；改动为纯视觉，等 Lead 代跑/截图复核）

## 改动

### robot/pc/web/index.html
- 履带外壳（左右 2 个 rect）：fill `#2a333f` → `#3a4656`（提一档中灰）、stroke `#4a5867` → `#9db1cc`（浅色轮廓，与机身描边同色）
- 履带轮（左右共 6 个 circle）：fill `#1a212b` → `#141a23`（更暗，与提亮后的壳拉开）、stroke `#566680` → `#a8b8cc`（亮描边，承重结构一眼可读）
- 删除 `#mouth-g` 整组（`#mouth-curve` path + `#mouth-open-e` ellipse），圆屏成纯眼睛脸
- 双眼 `translate(118,104)/(202,104)` → `translate(118,118)/(202,118)`：去嘴后眼睛下移 14px 视觉居中
- 同步 2 处注释（"眼睛+嘴" → "纯眼睛脸（0017 去嘴）"）

### robot/pc/web/robot.js
- `buildTrackRibs` 齿纹线：stroke `#4a5867` → `#8296ad`、宽 5 → 4（齿纹在提亮壳上可读，又不抢轮子）
- 删除 `mouthCurve`/`mouthOpenE` 两个 DOM 引用及 `renderExpression` 中 6 行嘴部渲染；`state.mouth` 仍随 spec 返回（与 Python expression_model 对齐，仅不渲染），后端未动
- `mouthOscillating` 更名 `speaking`（含 speak() 的 onstart/onend/onerror 3 处回调，纯改名，零语义变化）
- 说话反馈改用眼睛（与待机的偶发眨眼/看别处明显不同）：`eyes.openness ×(0.88 + 0.14·sin(now/70))` 约 2.3Hz 呼吸缩放 + `pupil_x += 0.08·sin(now/140)` 瞳孔微动；对非 round 形状（arc/line/star/heart）经 `scale()` 同样生效
- 表情/动作插值、`/api` 调用、设置面板代码一行未动

### robot/pc/web/style.css
- 新增 `#history:empty::before`：灰字"还没聊过，跟小 S 打个招呼吧"（`#5a6d84`，13px，flex `margin:auto` 居中）。纯 CSS：首条消息入列后 `:empty` 失效自动消失，零 JS 改动，对话区不再一整片空白

## 去嘴后 5 表情区分（Lead 截图复核用）
| 表情 | shape | openness | squint | 瞳孔 | 动画 | 颜色 |
|---|---|---|---|---|---|---|
| happy | arc_up 倒 U 笑眼 | 0.65 | +0.35 眼角内倾 | 随 bounce 上下弹 | bounce 900ms | 青 #7CE0FF |
| sad | arc_down 八字愁眼 | 0.45 半闭 | −0.2 | pupil_y −0.3 上飘望天 | blink | 冷蓝 #7CB8FF |
| angry | line 直线眼（全宽） | 0.6 | −0.6 双眼镜像内旋成 V 怒眉 | pupil_y 0.15 | shake 左右抖 500ms | 红 #FF6B6B |
| surprised | round 大圆眼 | 0.98 满睁、瞳孔全露 | 0 | 居中 | blink | 黄 #FFE066 |
| sleepy | line 细缝（短细淡） | 0.15 近全闭 | 0 | 随动画缓慢下坠 | sleepy 3s 长眨 | 灰蓝 #A0B8C8 |

angry 与 sleepy 同为 line，靠三重差异区分：宽度/粗细（全宽 vs 细短）、V 形内倾（squint −0.6）、红+抖动 vs 灰蓝+缓坠。happy 与 sad 是 arc_up/arc_down 镜像弧，方向相反。

## 证据
无（edit 档禁止执行命令）。静态自查：编辑前全量阅读三文件，逐处 Edit 精确匹配替换成功；robot.js 中 `mouth-curve`/`mouth-open-e`/`mouthOscillating` 已知引用全部清除，无残留 `getElementById` 悬空引用。

阻塞: 无
疑问: 无
建议下一步: Lead 启服务截图复核三项，重点看履带在深底上的对比度、去嘴后脸部留白、说话时眼睛节奏是否与待机可辨。
