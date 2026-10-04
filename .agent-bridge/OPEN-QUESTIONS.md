# 待用户处理清单（Lead 汇总）

> 更新于 2026-10-04 03:40。处理阶段已全部实现并通过验证，下面是需要你拍板或环境层面的事。

## 需要你看一眼的

1. **UI 实际效果**：双击 `xiaozhitemp/pc/启动机器人.bat` 即可（会自动拉起 Laya 服务，冷加载约 70 秒，然后开浏览器 http://127.0.0.1:8080）。机器人形象是按"瓦力式履带 + 240×240 圆形脸"做的默认样式，配色/五官/尺寸你看了再调。
2. **Agent 用哪个模型**：现在 `agent` 段缺失时会**沿用 `llm` 段**的 key 与模型（也就是普通回复和 agent 共用 doubao-seed-2-1-lite）。如果你想让 agent 用更强的模型，在 `config.json` 里加一段 `agent`（字段同名）即可，不用改代码。
3. **测试期语音**：UI 里用的是浏览器 speechSynthesis 念回复（不接真 TTS）。真设备接上后走原有 mimo TTS 链路（`tts_cloud.py` 那套没动）。

## 环境 / 工具层面

4. **系统 Python 的 torch 是坏的**（`cusolver64_12.dll` 加载失败，WinError 193）。将来做 YOLO/图像识别时会撞上。两条路：修 torch，或**照 Laya 的做法把视觉也做成独立 venv 服务**（推荐后者，干净且不污染主环境）。
5. **site-packages 里有个同名 `tests` 包**（ultralytics 带的）会遮蔽项目 `tests/`。已规避：统一用 `python -m unittest discover -s tests`。
6. **zcode 权限档互补不重叠**：`build` 能执行不能写、`edit` 能写不能执行、只有 `yolo` 两者都行。当前策略是"Worker 写代码、Lead 跑测试"。若你希望 Worker 自己迭代跑测试，需要放开 yolo（等于全权），我建议维持现状。

## 仓库层面（早先就发现的，仍未处理）

7. **`3d/` 与 `pcb/` 从未被任何提交跟踪**，是最新工作且**零备份**。建议尽快提交一次（publish 前先确认里面没有敏感信息）。
8. 工作区当前在 `feature/hardware-schematic`（真实工程），`main` 只有一个空初始化提交。要不要把 `main` 更新到当前状态、或改用 `main` 作主线，需要你定。
9. `xiaozhitemp/pc/config.json` 含 3 处真实 api_key（已被 .gitignore 忽略）；`xiaozhitemp/device/main/board_config.h` 里的 WiFi 口令**已进 git 历史**。要不要治理（轮换/迁到环境变量）由你决定。
