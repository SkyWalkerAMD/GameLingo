# GameLingo

面向 Windows 的**全游戏通用实时双向语音同传**工具，内置透明置顶、支持鼠标穿透的字幕浮窗，基于 **Gemini Live API**（默认 `gemini-live-1`，可选切换 `gemini-4-live-translate`）。

## 功能特点

- **音色工坊（去人机化 + 定制声线 + 2,000+ 真人音色库）**：内置 **Gemini Voice Design**（预置 *Summer Pockets* 鸣濑白羽风 / 空门苍风 / 久岛鸥风 / 䌷文德斯风声线模板，直连 `gemini-3.8-flash-lite-tts` 流式 24 kHz PCM 合成与 `speech_metadata.style` 语气控制）、**2,000+ 扩展真人音色库检索试听**，并支持配合 `gemini-4-live-translate` **实时复刻本人原声**。
- **持久 WebSocket 长连接 + 双路 Silero AI 人声过滤**：通过 Windows WASAPI 回环抓取任意耳机/游戏通道音频，内置 **Silero VAD ONNX**（`onnxruntime` CPU，听队友与回队友双路独立实例），在本地自动滤除枪声、爆炸、脚步与机械键盘声后再推流给 Gemini Live（省额度、不堵交火报点队列）；**默认同时支持“耳机中文语音播报 + 透明置顶中文字幕浮窗”**，双通道耳机物理防回声，同设备时自动启用 `EchoGate`。
- **一键总开关 + 切换/长按/自由麦控制**：顶部 **▶ 一键开启游戏同传** 同时启动听译与说译；回队友支持 **按键切换开关 (Toggle)**、**按键长按开关 (Hold)** 与 **自由麦常开 (Open Mic)** 三种模式，热键候选为 **`T`、`Y`、`MOUSE4`、`MOUSE5`**，可选控制「仅回队友语音」或「全部语音」，支持开关短提示音，24 kHz 译文语音直连持久 WebSocket 流式输出到 **VB-CABLE**。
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
- `gamelingo/gcp_client.py` 仍保留在仓库中以便历史参考/扩展，当前 GUI（`v0.9.0`）已精简为纯 Gemini Live 双向持久长连接 + 双路 Silero AI 人声过滤 + 音色工坊模式。
