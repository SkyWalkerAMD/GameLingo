# Changelog

所有日期均按 **Asia/Tokyo (UTC+9 / JST)** 记录。

## [0.4.1] - 2026-12-27

### Fixed
- 修复 `models/gemini-live-1` 拒收纯 `TEXT` 响应模态（WebSocket `1007`）的问题：听译模式改为 `responseModalities: ["AUDIO"]` + `outputAudioTranscription: {}`，客户端读取译文字幕并丢弃音频字节，保持字幕静默不盖脚步声。
- 优化 `_friendly_error()` 区分 `Spend cap breached` 与 `Permission denied`，避免消费上限报错误提示“无权限”。

## [0.4.0] - 2026-12-27

### Changed
- **游戏预设精简为仅内置 `通用 (Generic)`**：移除界面中的游戏预设下拉框（`Hunt: Showdown 1896`、`战术射击 FPS`、`合作 / MMO`），统一内置通用术语。
- **修复深色界面对比度与截断**：修复 Windows `clam` 主题下只读 `Combobox` 与 `Spinbox` 白底浅灰字难以辨认的问题，下拉弹出列表改为深色高对比度；将顶部提示文字独立换行完整显示，不再被截断。
- **增强 Gemini `1008 Permission denied` 错误提示**：自检或连接遇到 `1008` / `Permission denied` 时自动脱敏并明确提示需填入允许调用 **Gemini API** 的密钥（不要填仅限 Translation/STT/TTS 三件套的 Key）。
- 新增单元测试验证 `1008` 错误脱敏与提示文案。

## [0.3.0] - 2026-12-27

### Changed
- **精简界面并全面切换至 Gemini Live API（`v1beta BidiGenerateContent` WebSocket）**：
  - 默认接入 **`gemini-live-1`**，保留可选切换 **`gemini-4-live-translate`**；通过 `x-goog-api-key` 请求头传递 Gemini API Key（不出现在 URL 中），报错自动脱敏。
  - **全球 70+ 语言全自动检测**：移除冗余的“亚服 4 语 / 欧服 4 语 / 8 语并行 / 单语选择 / STT 模型”下拉项，队友语音直接交由 Gemini Live 自动检测并翻译成目标语言字幕。
  - 听译模式在 `gemini-live-1` 上使用纯 `TEXT` 响应模态（省音频输出额度且不盖脚步声）；说译模式使用 `AUDIO` 响应模态（默认音色 `Fola`，24 kHz PCM 输出至 VB-CABLE）并过滤 `<=4` 字节前导静音包。
  - 新增 `gamelingo/gemini_live_client.py` 与 `websockets` 依赖。
  - 界面内置 **一键测试 Gemini Live**（验证 WebSocket 握手与实时翻译）。
- 保留 `gamelingo/gcp_client.py` 模块作为历史兼容库。

## [0.2.0] - 2026-12-27

### Added
- 新增 **多语言自动检测**（基于 Google Cloud Speech-to-Text v1 `alternativeLanguageCodes` 与 Translation v2 自动源语言检测）：
  - **默认 `auto:asia`（1+3 单次请求，1× STT 额度）**：主语言 `en-US` + 备选 `ja-JP`、`ko-KR`、`ru-RU`。
  - **可选 `auto:8`（并行 2 路 STT，2× STT 额度）**：同时覆盖英语、日语、韩语、俄语、德语、法语、西班牙语、意大利语 8 种语言，按置信度择优并在单路异常时自动降级保留另一路结果。
  - **可选 `auto:eu`（1+3 单次请求）**：德语、法语、西班牙语、意大利语。
  - 单语下拉框补充 `意大利语 (it-IT)`。
- 字幕浮窗与实时日志新增检测到的语言标签（如 `[听·JA]`、`[听·RU]`、`[听·DE]`、`[听·IT]`）。
- 新增 5 项单元测试覆盖默认 1+3 配置、8 语并行择优、单路容错、意大利语支持与 Translation v2 省略 `source` 自动检测。

## [0.1.0] - 2026-12-27

### Added
- 初始化 **GameLingo** 全游戏通用实时双向语音同传桌面项目（Windows，基于 Python 3.14 + `tkinter` + `PyAudioWPatch` + `numpy` + `requests`）。
- 实现 `gamelingo/gcp_client.py`：
  - 接入 **Google Cloud 三件套** REST 接口：Speech-to-Text v1（`speech:recognize`）、Translation v2（`translate/v2`）、Text-to-Speech v1（`text:synthesize`）。
  - 严格通过 `X-Goog-Api-Key` 请求头传递 API Key（不出现在 URL 中），并对错误详情执行密钥脱敏。
  - 支持 WAV 容器自动解码为原始 PCM16、HTML 实体反转义，以及内置 **一键测试 API 三件套**（Translate → TTS → STT 闭环校验）。
- 实现 `gamelingo/audio.py`：
  - 枚举 WASAPI 回环设备、物理麦克风和播放设备。
  - 内置 `numpy` 立体声混音与重采样（支持 48 kHz ↔ 16 kHz / 24 kHz ↔ 48 kHz）、能量型 VAD 断句器（含 250 ms 预缓冲防吞字）。
  - 实现线程安全的 `LoopbackListener`、`MicPttRecorder`、`AudioPlayer`。
- 实现 `gamelingo/hotkey.py`：基于 Win32 `GetAsyncKeyState` 的零依赖全局 PTT 热键监听（支持 `hold` / `toggle` 模式及鼠标侧键 `MOUSE4`/`MOUSE5`）。
- 实现 `gamelingo/overlay.py`：无边框、置顶、半透明深色字幕浮窗，支持 `WS_EX_LAYERED | WS_EX_TRANSPARENT` 鼠标穿透锁定、拖动定位、自动清屏与原文切换。
- 实现 `gamelingo/app.py` 与 `main.py`：深色控制面板 GUI，内置多游戏术语预设（通用、`Hunt: Showdown 1896`、战术射击 FPS、合作/MMO）、实时电平表、字幕/热键/音色控制及测试播报功能。
- 新增 `scripts/setup_env.ps1`、`scripts/run.ps1`、`scripts/build_exe.ps1`（严格兼容 Windows PowerShell 5.1，虚拟环境与构建缓存全留在项目目录内，不污染 `C:` 盘）。
- 新增 `.github/workflows/build-windows.yml`：GitHub Actions 自动运行单元测试、构建单文件 Windows `GameLingo.exe` 与 SHA-256 校验文件，并在打 `v*` 标签时自动发布 Release。
- 新增 `tests/test_core.py` 单元测试与 `docs/` 完整文档（架构说明、部署指南、VB-CABLE 防回声路由）。
- 配置 `.gitignore` 隔离 `config.local.json`、`.env`、Service Account JSON、虚拟环境与构建产物。
