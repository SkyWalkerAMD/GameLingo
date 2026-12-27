# VB-CABLE 安装与全游戏防回声路由指南

## 为什么要装 VB-CABLE？

GameLingo 可以不装任何驱动直接完成**听译（英 → 中字幕）**。但如果你希望**回译（你说中文 → 英文语音自动送进游戏麦克风）**，游戏需要一个“能读到程序播放音频”的虚拟麦克风设备，这就是 **VB-CABLE**。

## 1. 安装 VB-CABLE

1. 从 VB-Audio 官网下载 VB-CABLE Windows 驱动包（解压到非 `C:` 盘临时目录）。
2. 右键 **以管理员身份运行** `VBCABLE_Setup_x64.exe` 并安装。
3. 安装后重启系统（或重新插拔/刷新音频设备），在 GameLingo 点击 **刷新音频设备**，应该能看到：
   - 播放/TTS 输出列表中出现：`CABLE Input (VB-Audio Virtual Cable)`
   - 录音/游戏麦克风列表中出现：`CABLE Output (VB-Audio Virtual Cable)`

## 2. 推荐三路隔离配置（零回声）

### 场景 A：耳机分 Game / Chat 通道（如 INZONE H9 II）

如果游戏支持把“队友语音聊天输出”单独选到 Chat 通道：

- **游戏主声音（枪声/脚步）** → `INZONE H9 II - Game`
- **游戏队友语音输出** → `INZONE H9 II - Chat`
- **GameLingo 回环设备** → `头戴式耳机 (INZONE H9 II - Chat) [Loopback]`（几乎零枪声，识别最干净）
- **GameLingo 物理麦克风** → `耳机式麦克风 (INZONE H9 II - Chat)`
- **GameLingo TTS 输出** → `CABLE Input (VB-Audio Virtual Cable)`
- **游戏语音聊天输入（麦克风）** → `CABLE Output (VB-Audio Virtual Cable)`

### 场景 B：通过 OBS 独立采集游戏进程音轨

如果某款游戏不支持分离队友语音输出，但你已经在用 OBS 单独捕获了游戏进程音频：

1. 在 OBS **设置 → 音频 → 高级 → 监听设备** 中选一个不打扰你的输出通道（若只用一路 VB-CABLE，建议把 VB-CABLE 留给**回队友 TTS**，或者再装一个 Voicemeeter / Cable A+B 来分离监听通道）。
2. 将游戏进程音轨设为**仅监听**或**监听并输出**。
3. 在 GameLingo 的**回环设备**里选对应的播放设备即可。

### 场景 C：快速测试（暂未装 VB-CABLE）

- **回环设备**选你的耳机输出设备，直接启动 **听译**。
- **TTS 输出**先选你的耳机，点击 **翻译并播报**，自己先听一下英文语音效果与延迟。

## 3. 防回声注意事项

- 绝不要把 **GameLingo 的物理麦克风** 选成 `CABLE Output`，否则会出现自循环回声。
- 建议把游戏内语音聊天设为**始终按住/自由麦匹配 GameLingo PTT**，或给 GameLingo 设置与游戏内**不冲突**的热键（例如鼠标侧键 `MOUSE4`/`MOUSE5` 或 `V`/`G`）。
- 打 FPS 游戏时如果听译设备包含枪声，适当提高 **VAD 阈值**（如 `0.025 ~ 0.045`），减少误识别枪声消耗额度。
