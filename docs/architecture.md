# GameLingo 架构说明

GameLingo 是面向 Windows 的全游戏通用实时双向语音同传桌面工具，当前 `v0.1.0` 基于 **Google Cloud 三件套 REST API**（API Key 模式）构建，无需复杂的 GCP IAM / Service Account 即可快速运行。

## 整体数据流

```text
[听队友 / 英 → 中（只出字幕，不盖脚步声）]
  游戏语音输出 / INZONE Chat / OBS 监听设备
        │  WASAPI Loopback (PyAudioWPatch)
        ▼
  48 kHz Stereo → 16 kHz Mono PCM16 + 能量 VAD 断句 (含 250 ms 预缓冲)
        │  POST speech.googleapis.com/v1/speech:recognize  (X-Goog-Api-Key)
        ▼
  Cloud Speech-to-Text (带游戏术语 speechContexts)
        │  POST translation.googleapis.com/language/translate/v2
        ▼
  Cloud Translation v2
        │
        ▼
  透明置顶、支持鼠标穿透的字幕浮窗 (tkinter + WS_EX_TRANSPARENT)

[回队友 / 中 → 英（按键说话送入游戏麦）]
  物理麦克风 (如 耳机式麦克风 INZONE H9 II - Chat)
        │  全局热键 (Win32 GetAsyncKeyState, hold / toggle)
        ▼
  16 kHz Mono PCM16
        │  Cloud Speech-to-Text (cmn-Hans-CN)
        ▼
  Cloud Translation v2 (zh-CN → en)
        │  POST texttospeech.googleapis.com/v1/text:synthesize (LINEAR16)
        ▼
  WAV 解码 → 重采样至设备采样率/声道 (如 48 kHz Stereo)
        │
        ▼
  虚拟声卡 CABLE Input (VB-CABLE)  ──► 游戏内语音输入选择 CABLE Output
```

## 安全与凭据隔离

- API Key 仅通过 HTTP 请求头 `X-Goog-Api-Key` 发送，绝不出现在 URL query string 中。
- 异常信息和日志会经过 `redact_secret()` 脱敏处理，确保 Key 不会泄露。
- 用户本地配置 `config.local.json`、环境变量文件 `.env`、`*service-account*.json`、构建产物和缓存目录均已写入 `.gitignore`。
- 所有虚拟环境、pip 缓存、PyInstaller 缓存与构建产物均保持在项目目录内，避免写入 `C:` 盘。

## 模块划分

| 模块 | 职责 |
| :--- | :--- |
| `gamelingo/config.py` | 配置数据结构、游戏术语预设、本地原子保存/读取 |
| `gamelingo/gcp_client.py` | Google Cloud STT / Translation / TTS REST 客户端、WAV 解码与一键自检 |
| `gamelingo/audio.py` | WASAPI 回环设备枚举、重采样、能量 VAD 分句、PTT 麦克风录音与线程安全播放 |
| `gamelingo/hotkey.py` | 基于 Win32 `GetAsyncKeyState` 的零依赖全局按键监听 |
| `gamelingo/overlay.py` | 无边框、置顶、可穿透、可拖动的深色字幕浮窗 |
| `gamelingo/app.py` | 主控制面板 GUI 与异步工作线程调度 |
| `main.py` | 程序与 PyInstaller 打包入口 |

## 后续可扩展方向

- **v0.2 候选 — 真流式逐字字幕**：接入 Service Account JSON + `google-cloud-speech` gRPC `StreamingRecognize`。
- **v0.2 候选 — Gemini Live 端到端翻译后端**：在同一个 GUI 内增加后端切换，接入 **`gemini-4-live-translate`** WebSocket，进一步降低延迟并支持即时音色复制。
- **v0.3 候选 — Antigravity 联动 / 插件封装**：导出本地只读对话记录或提供 MCP 查询工具，方便在对话中复盘战术报点或查询术语。
