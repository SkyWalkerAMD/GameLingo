# VB-CABLE 安装与全游戏防回声路由指南（v0.5.0）

## 1. 为什么要装 VB-CABLE？

- **听队友（70+ 语种 → 中文语音播报 + 中文字幕）**：**不需要** VB-CABLE，直接走 Windows WASAPI 回环与耳机输出即可工作。
- **回队友（你说中文 → 英文语音自动送进游戏麦克风）**：需要 **VB-CABLE** 提供虚拟麦克风 `CABLE Output`。

安装方法：下载 [VB-CABLE](https://vb-audio.com/Cable/) 解压到非 `C:` 盘，右键以管理员身份运行 `VBCABLE_Setup_x64.exe` 安装（安装后一般无需重启，点击 GameLingo 的 **刷新音频设备** 即可看到 `CABLE Input` / `CABLE Output`）。

## 2. 推荐四路完全隔离配置（双通道耳机，零回声）

以具备 `Game` + `Chat` 双通道的耳机（如 Sony **INZONE H9 II**）为例：

| 位置 | 选项 | 推荐设备 | 作用 |
| :--- | :--- | :--- | :--- |
| **Windows 系统默认播放** | 默认输出 | `扬声器 (INZONE H9 II - Game)` | 游戏枪声/脚步 + 队友原声 |
| **GameLingo → 听队友** | 回环设备 | `扬声器 (INZONE H9 II - Game) [Loopback]` | 捕获游戏里的队友语音 |
| **GameLingo → 听队友** | 中文播报设备 | `头戴式耳机 (INZONE H9 II - Chat)` | 同一副耳机播放中文同传，**物理零回声** |
| **GameLingo → 回队友** | 物理麦克风 | `耳机式麦克风 (INZONE H9 II - Chat)` | 按住 PTT 录制你说的话（**绝不选 `CABLE Output`**） |
| **GameLingo → 回队友** | 虚拟麦输出 | `CABLE Input (VB-Audio Virtual Cable)` | 把翻译后的英文语音送入虚拟声卡 |
| **游戏内语音设置** | 麦克风输入 | `CABLE Output (VB-Audio Virtual Cable)` | 队友听到翻译后的英文语音 |

## 3. 单通道耳机防自反馈说明

如果你的耳机只有一个播放通道，不得不把 **回环设备** 和 **中文播报设备** 选成同一个设备：
- GameLingo 会自动检测同端点并显示黄色提示 **`同设备 · 防回声门控已启用`**；
- 程序在播放中文语音期间及结束后 **280 ms** 自动暂停回环采集（`EchoGate`），防止软件听到自己播出的中文声音进入死循环。

## 4. 实战微调建议

- **枪声/环境音较多时**：适当把 **VAD 阈值** 调高到 `0.025 ~ 0.045`；若队友说话断句偏慢，把 **静音(ms)** 调到 `450 ~ 600`。
- **独占全屏游戏看不到浮窗**：将游戏显示模式设为**无边框窗口（Borderless）**，或直接开 **耳机播报中文语音**（独占全屏下不受影响）。
- **绝不要把 `CABLE Input` 设为 Windows 默认播放设备**，也不要把 `CABLE Output` 选进 GameLingo 的物理麦克风。
