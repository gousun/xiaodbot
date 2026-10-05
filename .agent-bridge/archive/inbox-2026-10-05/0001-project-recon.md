# 0001 回执 — 项目侦察（recon）

状态: DONE
改动: .agent-bridge/inbox/0001-project-recon.md — 新建本回执（本任务唯一交付物），未修改仓库任何已有文件
证据: 见下文 §6"证据"，全部命令为实际执行，输出为真实摘录
阻塞: 无
疑问: 见 §5"未知/待确认"（共 5 条，其中源码去向需 Lead 决策）
建议下一步: Lead 确认 device/pc 源码的原始工程路径并导入本仓库；入库前先把 `xiaozhitemp/pc/config.json` 写入 .gitignore（含明文 API Key）。

---

## 1. 这个项目是什么

**spheribot 是一个桌面机器人项目，横跨硬件 + 固件 + 上位机 + 3D 四个方向**，但目前仓库里只有"产物与配置"，没有源码：

| 目录 | 内容 | 性质 |
|---|---|---|
| `3d/` | 舵机1底、舵机1臂 的 SolidWorks 零件（.SLDPRT）及导出（.STL） | 3D 结构，伺服机构零件 |
| `pcb/` | 仅一个 `Gerber_PCB1_2026-10-03.zip`（328K） | PCB 已出 Gerber（当日导出），无 EDA 源工程 |
| `xiaozhitemp/device/` | `build/` + `sdkconfig`，工程名 `xiaozhi_device`，ESP-IDF（Xtensa 架构） | 固件构建产物，源码缺失 |
| `xiaozhitemp/pc/` | `config.json` + `__pycache__/`（8 个 .pyc）+ 空 `tests/` | Python 3.12 上位机，源码缺失 |
| `.agent-bridge/` | PROTOCOL.md、zcode-bridge.cjs、session.json、logs/ 等（19 文件） | 本协作机制基础设施 |

上位机 `pc/config.json` 显示其形态：WebSocket 服务（0.0.0.0:8765）+ 火山方舟豆包 LLM（`doubao-seed-2-1-lite-260915`）+ 小米 MiMo ASR/TTS（`mimo-v2.5-asr` / `mimo-v2.5-tts`），system_prompt 为"桌面语音助手"。`__pycache__` 模块名：asr_local、audio_util、bridge、llm_cloud、mimo_api、protocol、session、tts_cloud。

## 2. 当前阶段

**早期原型阶段，且仓库处于"半拷贝"状态。** 判断依据：

- 固件曾在 `E:/PROJECTS/spheribot/xiaozhitemp/device` 原地编译过（build/ 内有 `xiaozhi_device.elf` 9.0M、.map、libdriver.a 等完整产物）。
- PCB Gerber 于 2026-10-03（今天）导出，说明硬件侧推进到打样/待打样。
- git 仅 1 个空初始化提交 `4113d60 chore: initialize repository`，四目录全部 untracked —— **没有任何实质内容受版本控制**。

## 3. 缺口与风险

1. **【高危】源码整体缺失**：`find xiaozhitemp/pc -name "*.py"` → 0 个；`find xiaozhitemp/device -name "*.c" -not -path "*/build/*"` → 0 个。只剩 build 产物、.pyc 反编译物和配置，仓库不可构建、不可审计。
2. **【高危】明文 API Key**：`xiaozhitemp/pc/config.json` 内含方舟 Key（`ark-5d5f…`，本回执打码）与 MiMo Key（`sk-cucb…`，打码）。目录当前 untracked，一旦 `git add .` 即泄漏入库。
3. **体积风险**：`xiaozhitemp/` 1356 文件 131M，几乎全是 build 产物，不应入库；需 .gitignore（build/、__pycache__/）。
4. **pcb/ 无源工程**：只有 Gerber zip，无 .epro/.kicad_pro，后续改板无法追溯。

## 4. 结论

项目 = ESP32 小智语音桌面机器人（固件 + Python 上位机 + 舵机结构件 + PCB），处于原型验证期；**当前最紧迫的是把源码找回入库并隔离密钥，而不是新增功能**。

## 5. 未知/待确认（事实与猜测的分界）

1. **源码去向**（需 Lead 答复）：device 源码与 pc 的 .py 是从未拷入，还是被清理？原始工程在哪？
2. **芯片具体型号**：sdkconfig 仅见 `CONFIG_IDF_TARGET_ARCH_XTENSA=y`，ESP32 / ESP32-S3 待确认。
3. **pcb 与 3d 的关系**：该 PCB 是否即机器人主控板，与舵机结构件如何配合，无从核对。
4. **`xiaozhitemp` 的定位**：目录名像临时目录，是否长期保留、是否应改名为正式模块？
5. **ESP-IDF 版本**：build 元数据中未取到，待确认（影响可复现构建）。

## 6. 证据（命令 → 真实输出摘录）

```text
$ ls -la
.agent-bridge/  .git/  3d/  pcb/  xiaozhitemp/          （根目录仅此 5 项）

$ git log --oneline -15
4113d60 chore: initialize repository                       （仅 1 个提交）

$ git status --porcelain
?? .agent-bridge/      ?? 3d/      ?? pcb/      ?? xiaozhitemp/

$ for d in 3d pcb xiaozhitemp .agent-bridge; do find $d -type f | wc -l; du -sh $d; done
3d: 4 files, 388K        pcb: 1 files, 328K
xiaozhitemp: 1356 files, 131M    .agent-bridge: 19 files, 60K

$ ls -la 3d/ pcb/ xiaozhitemp/
3d: 舵机1底.SLDPRT/.STL  舵机1臂.SLDPRT/.STL
pcb: Gerber_PCB1_2026-10-03.zip
xiaozhitemp: device/  pc/

$ ls xiaozhitemp/pc/__pycache__/
asr_local  audio_util  bridge  llm_cloud  mimo_api  protocol  session  tts_cloud  （.cpython-312.pyc）

$ grep -o '"project_path"[^,]*' xiaozhitemp/device/build/project_description.json
"project_path": "E:/PROJECTS/spheribot/xiaozhitemp/device"
"project_name": "xiaozhi_device"

$ find xiaozhitemp/pc -name "*.py" | wc -l        → 0
$ find xiaozhitemp/device -name "*.c" -not -path "*/build/*" | wc -l   → 0

$ grep -m2 CONFIG_IDF_TARGET xiaozhitemp/device/sdkconfig
CONFIG_IDF_TARGET_ARCH_XTENSA=y   CONFIG_IDF_TARGET_ARCH="xtensa"

$ find . -path ./.git -prune -o -type f -printf '%s\t%p\n' | sort -rn | head -10
9067592  ./xiaozhitemp/device/build/xiaozhi_device.elf
8633043  ./xiaozhitemp/device/build/xiaozhi_device.map
6658080  ./xiaozhitemp/device/build/esp-idf/driver/libdriver.a
6083901  ./xiaozhitemp/device/build/build.ninja   （其余为 build 产物）
```
