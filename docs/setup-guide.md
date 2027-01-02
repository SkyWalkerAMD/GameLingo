# 部署与使用指南（v0.17.0）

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

同时仓库内提供了 `.github/workflows/build-windows.yml`，推送到 GitHub `main` 或打 `v*` 标签后会自动运行单元测试、构建单文件版 `GameLingo.exe`、执行 `GameLingo.exe --self-check` 冻结态冒烟验证并生成 SHA-256 校验文件。

## 4. 首次启动与一键开玩

界面分为两个分页：**主页**（开关、听队友/回队友状态卡、电平条、实时对话记录）和 **设置**（凭据、设备、热键、音色、字幕与测试）。窗口底部状态栏始终显示最新一条日志。程序已声明高 DPI 感知（150% / 200% 缩放清晰），并内置 Windows 单实例防双开保护与脱敏崩溃日志（`gamelingo-crash.log`）。

1. 打开 `GameLingo-v0.17.0.exe`（或运行 `scripts\run.ps1`；如在反作弊/管理员权限游戏内全局热键不响应，右键以管理员身份运行）。
2. 切到 **设置** 页，在「Gemini 凭据与模型」填入允许调用 `Gemini API` 的 **Gemini Key**（默认已勾选 **AI 人声过滤**），点顶部 **保存配置** → **一键测试 Gemini Live**（底部状态栏/主页日志确认双 `✓`）。
3. 如需定制角色声线或试听更多自然人声：在 **设置 → 回队友与热键** 点 **「音色工坊」**，可在 **「定制角色声线」** 页用预置模板生成并耳机试听，也可在 **「2,000+ 真人扩展音色库」** 按性别/音调搜索试听，选中后点 **「✓ 设为回队友音色」** 立即生效。
4. 在 **设置 → 听队友** 确认：
   - **回环设备**：游戏声音所在通道（如 `扬声器 (INZONE H9 II - Game) [Loopback]`）
   - **译成**：`简体中文 (zh-CN)` 或 `繁體中文 (zh-TW)`
   - **语音播报**：默认勾选 **耳机播报中文语音**（随时可取消切换纯字幕）
   - **播报设备**：推荐选与回环不同的独立耳机通道（如 `头戴式耳机 (INZONE H9 II - Chat)`，界面显示 **`双通道物理隔离 ✓`**）
5. 在 **设置 → 回队友与热键** 确认：
   - **真实麦克风**：选你的物理耳机麦克风（如 `耳机式麦克风 (INZONE H9 II - Chat)`，绝不选 `CABLE Output`）
   - **送入虚拟线**：选 `CABLE Input (VB-Audio Virtual Cable)`，底部显示绿色 **`✓ 链路正常：送入 CABLE Input ══▶ 游戏内麦选 CABLE Output`**
   - **控制方式与热键**：可选 **按键切换开关 (Toggle)**、**按键长按开关 (Hold)** 或 **自由麦常开 (Open Mic)**，默认候选 **`T` / `Y` / `MOUSE4` / `MOUSE5`**，也可点击 **测键** 绑定 `F1–F12`、`RALT`/`RCTRL` 等自定义键位（重启自动保留），字母/数字热键自动忽略 `Ctrl/Alt/Win` 组合防误触；并可设置控制「仅回队友语音」或「全部语音」
   - **我说的语言**：默认 **自动识别：中文翻译 · 日/英原样转述**——说中文译成「译成」里的目标语言，说日文/英语原样转述给队友；如果只说中文且想要最强的中文锁定，可改选 **只说中文：全部翻译**。Live 模型已锁定为 `gemini-live-1`。
   - **响应速度与稳定性**：服务端固定 `400 ms` 断句 + 热待机 + 上下文滑动窗口压缩，支持长局连续开黑与多人连麦抢话自动打断；字幕浮窗支持多显示器负坐标/副屏记忆、不抢占全屏/无边框游戏焦点，触底自动上推不裁切底行。
   - **游戏术语与自定义词表**：已默认预配并全开 **通用 + 战地系列 + 猎杀对决 + 瓦洛兰特** 中/日/英双语词包（151 项，无需切游戏下拉框）；在「自定义术语」输入框用逗号或顿号填地图点位/枪名/队友外号，优先级最高（前 220 项注入 Live），点 **应用词表** 可在不关程序的情况下直接热重启生效（静音态不会误开麦）。
6. 在 **设置 → 字幕浮窗与语音测试** 点 **测耳机中文播报** 与 **测回队友（虚拟麦）** 确认双路通畅。
   - **流式字幕**：队友一开口，浮窗最下面一行就先显示他的原文（需勾选「显示原文」），译文边出边补，末尾带 `…`；这句话翻译完后，这一行换成正式字幕（颜色变亮、`…` 消失），回队友字幕不会抹掉进行中的听译流式行。
   - **配置容错**：`config.local.json` 采用 `fsync` 原子落盘并兼容 UTF-8 BOM；若文件意外损坏会自动备份为 `config.local.json.corrupt.<时间>.bak` 并提示，防止原配置丢失。
7. 回到 **主页**，开游戏后点绿色 **▶ 一键开启游戏同传**（或在待机状态下直接按设定的热键）；两张状态卡的灯变绿即表示对应方向已在工作。
