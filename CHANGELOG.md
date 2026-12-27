# Changelog

所有日期均按 **Asia/Tokyo (UTC+9 / JST)** 记录。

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
