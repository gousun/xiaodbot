# STATUS.md — 处理阶段进度总览

> 最后更新: 2026-10-04 13:25 (+08)。主线已切 **main**；目录已重构为 `robot/`。

## 测试基线

```text
$ cd E:\PROJECTS\spheribot\robot\pc && python -m unittest discover -s tests
Ran 322 tests in 13.4s — OK
```

## 本轮基础设施变更（Lead 直接执行）

| 项 | 内容 |
|---|---|
| 主线 | 处理阶段提交为 `c05daa4` 并**快进合并到 main**，工作区现在在 main |
| 目录 | `xiaozhitemp/` → `robot/`：`robot/pc/`（上位机）、`robot/firmware/`（下位机占位 + 接口约定 README） |
| 删除 | `device/`（小智 ESP32 固件）、`docs/`（小智规格）、`pc/ui.py`（tkinter 旧界面）、`pc/asr_local.py`（本地 whisper）；git 历史可找回 |
| ASR | 统一走配置驱动的云适配器（base_url/api_key/model 全可配，UI 设置面板要用） |
| .gitignore | 新增 `/3d/ /pcb/`（用户要求不入库）、`robot/pc/config.json`（含密钥）、`*.db`、`.agent-bridge/logs|tmp|inbox|outbox` |
| torch | **已修好**：`2.14.1+cu126`、`cuda_available True`、RTX 4060 |
| LLM/Agent | 切到 **DeepSeek 官方**：`https://api.deepseek.com` + `deepseek-flash`；普通回复 `thinking=disabled`、agent `thinking=enabled` |

## torch 修复根因（值得记）

- 现象：`import torch` 报 `WinError 193` 加载 `cusolver64_12.dll`。
- 常规重装 cu126 **无效**（改报 `nvJitLink_130_0.dll`）。
- 真根因：`torch/lib` 里残留**上一次安装的 CUDA 12/13 DLL**，它们**不在 RECORD 清单**里 → pip 卸载不删；torch 启动遍历目录加载所有 DLL → 撞孤儿文件。
- 修法：按 RECORD 精确比对，删 9 个未记录二进制（**1071 MB**）。修后 import 正常、CUDA 可用、ultralytics 可用。
- PATH 里的 CUDA Toolkit v13.1 已排除为原因。

## DeepSeek 接入要点

- 官方只有两个模型：`deepseek-flash`、`deepseek-v4-pro`（没有 "v4.1-flash"）。
- **关思考用顶层参数** `thinking={"type":"disabled"}`（实测 0.6s、无 reasoning、6 tokens）；裸 HTTP 下 `extra_body` 包一层无效，但 openai SDK 会平铺，所以走 SDK 的现有代码是对的。

## 待办

| # | 内容 | 状态 |
|---|---|---|
| 0013 | Web UI：双手可见 + 圆屏眼睛 + 表情播放 + 设置面板 | ⏳ 运行中 |
| 0012b | 表情接进 pipeline/agent/session + LLM 带近期对话上下文 | ⏳ 简报就绪 |
| 0015 | zcode 视觉检查机器人渲染 | ⏳ |
| 0016 | 完整测试 + 真对话找 bug | ⏳ |
