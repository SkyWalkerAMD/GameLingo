# GameLingo

面向 Windows 的**全游戏通用实时双向语音同传**工具，内置透明置顶、支持鼠标穿透的字幕浮窗，基于 **Google Cloud 三件套**（Speech-to-Text + Translation v2 + Text-to-Speech v1）。

## 功能特点

- **听队友（英 → 中字幕浮窗）**：通过 Windows WASAPI 回环抓取任意耳机通道/游戏输出声音，能量 VAD 自动断句并带游戏术语增强（`speechContexts`），只在屏幕边缘弹出中文字幕，**不播放中文声音、不盖住枪声和脚步声**。
- **回队友（中 → 英语音进游戏麦）**：全局 PTT 热键（按住或切换，支持键盘与鼠标侧键）录制物理麦克风，识别翻译后由 Cloud TTS 合成英文语音输出到 **VB-CABLE**，游戏语音输入绑定 `CABLE Output`。
- **全游戏通用**：内置 `Hunt: Showdown 1896`、`战术射击 FPS`、`合作 / MMO`、`通用` 等术语预设，任意 Windows 游戏均可复用同一套路由。
- **安全凭据管理**：API Key 仅保存在本地 `config.local.json`（已加入 `.gitignore`），只通过 `X-Goog-Api-Key` HTTP 请求头发送，错误日志自动脱敏。
- **一键打包 Windows `.exe`**：提供本地 PowerShell 5.1 打包脚本与 GitHub Actions 自动构建 Release 工作流。

## 快速开始

1. 在 Google Cloud 项目中启用 **Speech-to-Text**、**Translation**、**Text-to-Speech** 三个 API，准备好 API Key。
2. 在项目目录运行（Windows PowerShell 5.1，全部依赖与缓存留在项目目录内，不占 `C:` 盘）：
   ```powershell
   .\scripts\setup_env.ps1
   .\scripts\run.ps1
   ```
3. 在界面填入 API Key 并保存，点击 **一键测试 API 三件套** 验证连通性。
4. 如需将翻译后的英文语音送入游戏麦克风，请安装 [VB-CABLE](https://vb-audio.com/Cable/) 并参考 [docs/vb-cable-and-audio-routing.md](docs/vb-cable-and-audio-routing.md)。

## 打包为独立 `.exe`

```powershell
# 目录版（启动更快）
.\scripts\build_exe.ps1

# 单文件版
.\scripts\build_exe.ps1 -OneFile
```

## 文档

- [架构说明](docs/architecture.md)
- [部署与使用指南](docs/setup-guide.md)
- [VB-CABLE 安装与防回声路由指南](docs/vb-cable-and-audio-routing.md)
- [更新日志](CHANGELOG.md)

## 注意事项

- 当前 `v0.1.0` 使用 REST API Key 模式（VAD 断句/按键松开发送），无需 Service Account；后续可扩展 gRPC 真流式字幕及 Gemini Live (`gemini-4-live-translate`) 后端切换。
- 切勿将 `config.local.json`、`.env` 或任何 API Key 提交到公开仓库。
