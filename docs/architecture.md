# GameLingo 架构说明（v0.9.0）

GameLingo 是面向 Windows 的全游戏通用实时双向语音同传桌面工具。`v0.9.0` 采用 **Gemini Live API（`v1beta BidiGenerateContent` 双向持久 WebSocket 长连接）** + **Gemini Voices API / 3.8 Streaming TTS 音色工坊** + **双路本地 Silero VAD ONNX 神经网络人声过滤** + 进程级序列化 `_PortAudioManager` 音频引擎，默认模型为 **`gemini-live-1`**（支持全球 70+ 语言全自动检测）。自 `v0.12.0` 起界面与配置均锁定 `gemini-live-1`，旧配置里的 `gemini_live_translate` 后端与「复刻本人原声」音色会在加载时自动迁移；`gemini_live_client.py` 中的 Live Translate 协议适配代码保留但不再从界面调用。

## 整体数据流

```text
[听队友 / 70+ 语种 → 中文语音 + 中文字幕（一键切换）]
  游戏/耳机回环通道 (如 INZONE H9 II - Game [Loopback])
        │  WASAPI Loopback (非阻塞轮询) + Silero VAD ONNX (抗枪声/爆炸/脚步) + 300 ms 预缓冲
        │  (若与播报设备同端点，自动经 EchoGate 屏蔽回放窗口)
        ▼
  16 kHz Mono PCM16 实时分片流
        │  持久 WebSocket (wss://.../BidiGenerateContent, x-goog-api-key Header)
        ▼
  Gemini Live (`gemini-live-1`, responseModalities=["AUDIO"] + outputAudioTranscription)
        ├──► 24 kHz 中文语音 PCM 流 ──► StreamingAudioPlayer ──► 耳机播报通道 (如 INZONE H9 II - Chat)
        └──► 译文 + 原文转写 ─────────► 透明置顶鼠标穿透字幕浮窗 + 日志

[回队友 / 切换·长按·自由麦 → 目标语言语音送入虚拟线]
  真实麦克风 (如 耳机式麦克风 INZONE H9 II - Chat)
        │  全局热键 (12 ms GetAsyncKeyState: T / Y / MOUSE4 / MOUSE5, toggle / hold / open_mic)
        │  StreamingMicListener + 独立 Silero VAD ONNX (抗键盘/鼠标/风扇声) 或 LivePttMicStreamer (Hold)
        ▼
  16 kHz Mono PCM16 ──► 持久 WebSocket Gemini Live (去人机化自然开黑口语)
        ├──► [预设音色 / 本人原声复刻] 24 kHz 亚秒直连流式播报 ──► [送入虚拟线: CABLE Input]
        └──► [定制声线 voice_... / 3.8 TTS 引擎] 译文 ──► gemini-3.8-flash-lite-tts (audio/l16 流式 + speech_metadata.style) ──► [送入虚拟线: CABLE Input]
                                                                                                                                    ║
                                                                                                                      [游戏拾音: CABLE Output] ──► 队友听到自然人声
```

## 长连接省流与低延迟策略

- **预建连接**：点击启动时主动完成 WebSocket 握手与 `setup`，第一句队友报点即享零握手延迟。
- **热待机（v0.13.0 起）**：连续 100 秒无语音时，先关闭空闲连接（避开服务端 120 秒空闲断连 `1008`），再立刻静默建好一条新连接，下一句话不用再付约 2 秒的握手 + `setup` 时间；空闲连接不发送音频，不消耗 token。
- **服务端断句（v0.13.0 起）**：`gemini-live-1` 的 `setup` 带 `realtimeInputConfig.automaticActivityDetection.silenceDurationMs = 400`（常量 `LIVE_SERVER_SILENCE_MS`，听译与说译都用）。默认服务端断句是「说完 → 首个译音」延迟的主要来源；实测 400 ms 不比默认更容易把一句话切成两段。手动 VAD（`activityStart`/`activityEnd`）实测反而慢约 300 ms，未采用。Live Translate 分支不加此配置。
- **自动会话轮换**：累计完成 12 轮对话或收到服务端 `GoAway` 信号时，在句间无缝轮换新会话，防止长对话上下文膨胀拉高输入 token 账单。
- **流式字幕（v0.14.0 起，仅听译）**：`PersistentLiveListenSession(on_partial=...)` 每收到一段 `inputTranscription` / `outputTranscription` 就回调一次「到目前为止的原文、译文」，整句结束（`_flush_turn`）时先回调一次空串清掉流式行，再回调 `on_turn_complete`。UI 线程 `_poll_ui_queue` 每 25 ms 只取最新一条流式更新（`subtitle_live`），`SubtitleOverlay.set_live_entry()` 只改已有 Label 的文字、不重建整个浮窗；`push_entry()` 写入正式字幕时替换流式行；流式行 10 秒没有更新会自动移除（断线兜底）。

- **线程安全音频引擎（`_PortAudioManager`）与前端语音增强（v0.15.0 起）**：
  - `AudioResampler`：跨 50 ms 分块保持 31 阶 Blackman-sinc 抗混叠滤波尾与连续相位（48 kHz → 16 kHz 采用精确 3:1 抽取，消除分块边界 20 Hz 咔哒声）；5.1 / 7.1 环绕声回环自动丢弃 LFE 低音炮通道（通道 3）并提高中置/左右声道权重，防止爆炸低频淹没队友语音。
  - `LoopbackFrameAssembler`：WASAPI 回环短读时保留半帧音频，仅在真正静音空闲（≥ 90 ms）时对尾帧补零并输出静音帧，消除句中偶发丢字。
  - `HighPassFilter`（85 Hz 二阶 Butterworth）+ 自适应底噪跟踪 `VoicePreProcessor`：听译回环增加 85 Hz 高通滤除爆炸/引擎底噪；麦克风 AGC 自适应跟踪环境底噪，词间停顿不再把风扇/呼吸声拉大到 4× 增益；`StreamingVadSegmenter` 在说话过程中保持 Silero VAD RNN 状态连续。
  - `gemini-live-1` 听译与说译均使用 `temperature = 0.2` 与扩充后的中/日/英双语战术术语词表（v0.16.0 起预配通用 + 战地系列 + 猎杀对决 + 瓦洛兰特 151 项双语映射，用户自定义词条排在最前，`MAX_GLOSSARY_PHRASES = 220` 不截断），降低嘈杂环境下的幻听与黑话直译错误。

## 线程安全音频引擎（`_PortAudioManager`）

- Windows 下的 PortAudio `Pa_Initialize()` / `Pa_Terminate()` 非线程安全；并发创建多个 `PyAudio()` 实例会触发 `pa_front.c:233` 断言崩溃。
- `gamelingo/audio.py` 将所有 `PyAudio` 初始化、WASAPI 设备枚举与流开关收敛至单一互斥锁保护的 `_PortAudioManager` 单例，并跟踪活动流句柄，确保有流运行时绝不触发 `terminate()`，彻底消除多线程竞态。

## 双通道物理隔离与路由防呆校验

- 对于双通道耳机（如 Sony INZONE H9 II 的 `Game` 与 `Chat`）：回环捕获 `Game [Loopback]`、中文语音播报到 `Chat`，用户在同一副耳机里同时听到游戏声与中文同传，物理零回声。
- 若用户将回环与中文播报设为同一播放设备，程序自动开启 **`EchoGate`**，在中文语音播放期间及结束后 280 ms 暂停回环送音，杜绝自触发死循环。

## 安全与凭据隔离

- Gemini API Key 仅通过 WebSocket 握手请求头 `x-goog-api-key` 发送，绝不出现在 URL query string 中。
- 异常信息和日志经过 `redact_secret()` 脱敏，确保密钥不泄露。
- `config.local.json`、`.env`、`.venv/`、缓存与构建产物均在 `.gitignore` 中隔离，并全部落在项目目录（非 `C:` 盘）。
