# GameLingo

面向 Windows 的**全游戏通用实时双向语音同传**工具，内置透明置顶、支持鼠标穿透的字幕浮窗，基于 **Gemini Live API**（默认 `gemini-live-1`，可选切换 `gemini-4-live-translate`）。

## 功能特点

- **全球 70+ 语言全自动检测（无需手动选队友语言）**：通过 Windows WASAPI 回环抓取任意耳机通道/游戏输出声音，能量 VAD 自动断句并交由 Gemini Live 识别翻译，只在屏幕边缘弹出中文字幕（如 `[听·JA]`、`[听·RU]`、`[听·EN]`），**不播放中文声音、不盖住枪声和脚步声**。
- **回队友（按键说话 → 目标语言语音送入游戏麦）**：全局 PTT 热键（按住或切换，支持键盘与鼠标侧键）录制物理麦克风，由 Gemini Live 直接返回 24 kHz 语音输出到 **VB-CABLE**，游戏语音输入绑定 `CABLE Output`。
- **极简界面、开箱即用**：移除冗余语种、STT 模型与多游戏预设下拉框，统一内置通用游戏术语；修复深色高对比度 dropdown 显示。
- **安全凭据管理**：Gemini API Key 仅保存在本地 `config.local.json`（已加入 `.gitignore`），通过 `x-goog-api-key` WebSocket 请求头发送（绝不出现在 URL 中），错误日志自动脱敏。
- **一键打包 Windows `.exe`**：提供本地 PowerShell 5.1 打包脚本与 GitHub Actions 自动构建 Release 工作流。

## 快速开始

1. 准备一个允许调用 **Gemini API** 的密钥。
2. 在项目目录运行（Windows PowerShell 5.1，全部依赖与缓存留在项目目录内，不占 `C:` 盘）：
   ```powershell
   .\scripts\setup_env.ps1
   .\scripts\run.ps1
   ```
3. 在界面填入 **Gemini Key** 并保存，点击 **一键测试 Gemini Live** 验证 WebSocket 连通性。
4. 如需将翻译后的语音送入游戏麦克风，请安装 [VB-CABLE](https://vb-audio.com/Cable/) 并参考 [docs/vb-cable-and-audio-routing.md](docs/vb-cable-and-audio-routing.md)。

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

- 切勿将 `config.local.json`、`.env` 或任何 API Key 提交到公开仓库。
- `gamelingo/gcp_client.py` 仍保留在仓库中以便历史参考/扩展，当前 GUI（`v0.4.0`）已精简为纯 Gemini Live 模式（默认 `gemini-live-1`）。
