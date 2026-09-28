# 小智本地语音 · PC 桥接

局域网 WebSocket 桥接：设备（ESP32-S3）上传 PCM，PC 做本地 ASR，再调云端 LLM / TTS，把语音回传播放。协议见 `docs/compose/spec/xiaozhi-local-voice.md` [S2.4]。

## 安装

```powershell
cd pc
pip install -r requirements.txt        # 运行必需（websockets）
pip install faster-whisper             # 本地 ASR（可选）
pip install openai                     # LLM / TTS 客户端（可选，缺省走 urllib）
pip install edge-tts                   # 备选 TTS（还需系统安装 ffmpeg）
```

单测零第三方依赖，不需要安装以上任何包。

## 配置

```powershell
Copy-Item config.example.json config.json
# 编辑 config.json：填入 LLM base_url / api_key / model，
# 以及 TTS（provider=mimo/openai/edge）与 ASR（provider=mimo 或 whisper）
```

默认模板走小米 MiMo 云（`https://api.xiaomimimo.com/v1`）：
LLM `mimo-v2.6-flash`、ASR `mimo-v2.5-asr`（云识别，替代本地 faster-whisper）、
TTS `mimo-v2.5-tts`（SSE 流式回传设备，pcm16 24k → 重采样 16k）。
`asr.provider` 设为 `whisper` 可切回本地识别。

## 运行

**推荐：图形界面 + 一键启动**

- 双击 `一键启动.bat`：自动装依赖（缺 `websockets` 时）、创建 `config.json`（若不存在）、打开界面并启动服务。
- 界面包含：服务/设备连接状态、对话与错误日志、底部输入框（回车=文本注入）、「打开配置」按钮、「停止/启动服务」按钮。
- 也可手动：`python ui.py`。

**命令行（无界面）**

```powershell
python bridge.py            # 默认读 ./config.json
python bridge.py my.json    # 或指定配置
```

启动后打印本机局域网 IP，把它写进 `device/main/board_config.h` 的 `PC_HOST`。服务监听 `0.0.0.0:8765`。

## 文本注入

界面输入框（或命令行控制台）输入一行文本并回车 = 一次 ASR 结果，直接进入 LLM 管线（跳过 ASR，仍会发 `stt` 给设备显示）。无设备连接时忽略。

## 测试

```powershell
cd pc
python -m unittest discover -s tests -v
```

## 备注

- edge-tts 输出 MP3，必须用 **ffmpeg** 转成 16 kHz 单声道 s16le PCM；未装 ffmpeg 时 `EdgeTTS` 报错提示。
- 适配器全部 lazy import：依赖未安装时服务仍可启动，仅在对应调用时报清晰错误。
