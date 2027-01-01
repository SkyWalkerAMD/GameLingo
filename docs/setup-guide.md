# 部署与使用指南（v0.9.0）

## 1. Gemini API Key 准备

1. 在 Google AI Studio 或 Google Cloud 控制台（`API 和服務 → 憑證`）准备一个允许调用 **`Gemini API`** 的密钥（如 `Default Gemini API Key`）。
2. 注意：**不要**把仅限 `Translation / Speech-to-Text / Text-to-Speech` 三件套的 Key 填进 Gemini Key 输入框，否则会返回 `1008 Permission denied`。
3. 如使用预付/赠金额度，可在 Google AI Studio `Billing` 中保持 **`Auto-reload: Off`**。

> **安全提醒**：不要把 API Key 写入代码、README 或提交到 GitHub。程序只读取你本地的 `config.local.json`（已被 `.gitignore` 忽略）或环境变量 `GEMINI_API_KEY`，并通过 `x-goog-api-key` 请求头传输。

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

## 4. 首次启动与一键开玩

1. 打开 `GameLingo-v0.9.0.exe`（或运行 `scripts\run.ps1`；如在反作弊/管理员权限游戏内全局热键不响应，右键以管理员身份运行）。
2. 填入允许调用 `Gemini API` 的 **Gemini Key**，默认已勾选 **AI 人声过滤 (Silero · 抗枪声/脚步/键盘)**，点击 **保存配置** → **一键测试 Gemini Live**（确认双 `✓`）。
3. 如需定制角色声线或试听更多自然人声：点击卡片 3 的 **「音色工坊」**，可在 **「定制角色声线」** 页直接用预置的 *Summer Pockets* 模板（鸣濑白羽风 / 空门苍风 / 久岛鸥风 / 䌷文德斯风）生成并耳机试听，也可在 **「2,000+ 真人扩展音色库」** 按性别/音调搜索试听，选中后点 **「✓ 设为回队友音色」** 立即生效。
3. 在 **2. 听队友** 确认：
   - **回环设备**：游戏声音所在通道（如 `扬声器 (INZONE H9 II - Game) [Loopback]`）
   - **输出中文**：`简体中文 (zh-CN)` 或 `繁體中文 (zh-TW)`
   - **语音播报**：默认勾选 **耳机播报中文语音**（随时可取消切换纯字幕）
   - **播报设备**：推荐选与回环不同的独立耳机通道（如 `头戴式耳机 (INZONE H9 II - Chat)`，界面显示 **`双通道物理隔离 ✓`**）
4. 在 **3. 回队友与全局热键控制** 确认：
   - **真实麦克风**：选你的物理耳机麦克风（如 `耳机式麦克风 (INZONE H9 II - Chat)`，绝不选 `CABLE Output`）
   - **送入虚拟线**：选 `CABLE Input (VB-Audio Virtual Cable)`，底部显示绿色 **`✓ 链路正常：送入 CABLE Input ══▶ 游戏内麦选 CABLE Output`**
   - **控制方式与热键**：可选 **按键切换开关 (Toggle)**、**按键长按开关 (Hold)** 或 **自由麦常开 (Open Mic)**，热键候选为 **`T` / `Y` / `MOUSE4` / `MOUSE5`**，并可设置控制「仅回队友语音」或「全部语音」
5. 点 **测耳机中文播报** 与 **测回队友(虚拟麦)** 确认双路通畅。
6. 开游戏后点顶部绿色 **▶ 一键开启游戏同传**（或在待机状态下直接按设定的热键）即可开玩。
