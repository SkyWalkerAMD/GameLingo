# 部署与使用指南

## 1. Google Cloud 项目准备

在你的 Google Cloud 控制台中，选择绑有结算额度的项目并启用以下三个 API：

1. **Cloud Speech-to-Text API**
2. **Cloud Translation API**（Basic v2）
3. **Cloud Text-to-Speech API**

然后创建（或使用已有的）API Key。建议在 API Key 限制中仅勾选以上三个 API 以提升安全性。

> **安全提醒**：不要把 API Key 写入代码、README 或提交到 GitHub。程序只读取你本地的 `config.local.json`（已被 `.gitignore` 忽略）或环境变量 `GOOGLE_CLOUD_API_KEY`。

## 2. 从源码运行（Windows PowerShell 5.1）

```powershell
Set-Location 'F:\Gemini\Antigravity Projects\GameLingo'
.\scripts\setup_env.ps1
.\scripts\run.ps1
```

`setup_env.ps1` 会把 `.venv`、`.pip-cache`、`.tmp` 全都创建在项目根目录内，避免占用 `C:` 盘。

## 3. 打包独立 Windows 可执行文件

- 生成**目录版**（启动更快）：
  ```powershell
  .\scripts\build_exe.ps1
  ```
  产物：`dist\GameLingo\GameLingo.exe`
- 生成**单文件版**（方便分发）：
  ```powershell
  .\scripts\build_exe.ps1 -OneFile
  ```
  产物：`dist\GameLingo.exe`

同时仓库内提供了 `.github/workflows/build-windows.yml`，推送到 GitHub `main` 或打 `v*` 标签后会自动运行单元测试并构建单文件版 `GameLingo.exe` 及 SHA-256 校验文件。

## 4. 首次启动自检

1. 打开 `GameLingo.exe` 或运行 `scripts\run.ps1`。
2. 在 **1. Google Cloud 凭据与游戏术语预设** 中填入 API Key，点击 **保存配置**。
3. 点击 **一键测试 API 三件套**，日志会依次显示 Translation、Text-to-Speech、Speech-to-Text 的连通结果。
4. 如需把生成的英文语音送入游戏麦克风，请参考 [vb-cable-and-audio-routing.md](./vb-cable-and-audio-routing.md)。
