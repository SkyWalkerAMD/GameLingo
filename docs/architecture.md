# GameLingo 架构说明（v0.17.0）

GameLingo 是面向 Windows 的全游戏通用实时双向语音同传桌面工具。采用 **Gemini Live API（`v1beta BidiGenerateContent` 双向持久 WebSocket 长连接）** + **Gemini Voices API / 3.8 Streaming TTS 音色工坊** + **共享单 Session 双路本地 Silero VAD ONNX 神经网络人声过滤** + 进程级序列化 `_PortAudioManager` 音频引擎，模型固定锁定 **`gemini-live-1`**（支持全球 70+ 语言全自动检测），旧配置里的 `gemini_live_translate` 后端与「复刻本人原声」音色会在加载时自动迁移；`gemini_live_client.py` 中的 Live Translate 协议适配代码保留但不再从界面调用。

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
- **热待机与精确计时（v0.13.0 / v0.17.0）**：按实际向服务端发送业务帧的 `last_tx_t` 计算 100 秒静音预算（空事件不重置计时），到期先关闭空闲连接避开服务端 120 秒空闲断连 `1008` 并立即静默建好新连接；瞬时网络中断/`1006`/`1011` 后保持热待机 + 抖动退避，不可恢复鉴权/参数错误（`api key not valid`/`spend cap`/`1007`）立即停止重试并在浮窗告警。
- **上下文压缩与优雅轮换（v0.17.0）**：`gemini-live-1` 听译与说译 `setup` 均启用 `contextWindowCompression.slidingWindow` 消除长局 15 分钟纯音频硬断连风险，并统一清洗 `voice_*`/`voicekey_*` 定制声线 ID；12 轮轮换与 `GoAway`（解析 `timeLeft` 并立即唤醒 `sender()`）均通过 `pending_turns` 递减计数等待全部在途回合返回 `turnComplete` 后再平滑换连，不丢句。
- **打断响应与有界队列（v0.17.0）**：发送队列 `_in_queue` 限容 120 项并重连前裁剪超过 4 秒的过期音频；解析 `serverContent.interrupted` 及时清空流式字幕并冲洗 Live 直连播放器（3.8 TTS 模式下不误切正在播报的 TTS 音频）；`request_stop()` 立即取消握手/退避任务实现亚秒级停机。
- **流式字幕与防抢焦点浮窗（v0.14.0 / v0.17.0）**：`PersistentLiveListenSession(on_partial=...)` 增量刷新流式字幕，`_poll_ui_queue` 单批限流 64 条、合并电平并按方向隔离流式行（说译完成不抹掉进行中的听译流式字幕）；`SubtitleOverlay` 使用 64 位安全 `SetWindowLongPtrW` + `WS_EX_NOACTIVATE` + `SWP_FRAMECHANGED` + `SW_SHOWNOACTIVATE` 不抢全屏游戏焦点，经 Win32 `EnumDisplayMonitors` 保留多显示器负坐标/副屏记忆并在触底时自动向上推移不裁切最新行。

- **线程安全音频引擎（`_PortAudioManager`）与前端语音增强（v0.15.0 / v0.17.0）**：
  - `AudioResampler`：跨 50 ms 分块保持自适应阶数（31–191 taps）Blackman-sinc 抗混叠滤波尾、连续分数相位（修复 44.1 kHz / 8 kHz 蓝牙 HFP 相位偏移并支持跨块奇数字节拼接）；5.1 / 7.1 环绕声回环自动丢弃 LFE 低音炮通道（通道 3）并将权重严格归一化至 `1.00` 消除滤波前削波。
  - `LoopbackFrameAssembler`：WASAPI 回环短读时保留半帧音频，仅在真正静音空闲（≥ 90 ms）时补零；`StreamingLoopbackListener` 新增 `is_active()` 失联检测、门控前移至 DSP 之前与 3 次退避重建流。
  - `HighPassFilter`（85 Hz 二阶 Butterworth + denormal 清理）+ `VoicePreProcessor`（先算 `speech_gate` 再更新噪底，含稳态高风扇噪底慢收敛与逐样本增益斜坡）；`SileroVadDetector` 通过内存字节流共享单 `InferenceSession` 权重，双路独立状态并在句末/长静默自动重置防 LSTM 漂移。
  - `StreamingAudioPlayer` 具备 3 秒队列上限防团战延迟雪崩、有状态 `AudioResampler`、`<=40 ms` 小块可打断写入、`flush()` 与 3 秒流热保活；`_PortAudioManager.abort_stream()` 在管理器锁内经 `pyaudio.pa.abort_stream(stream._stream)` 立即中止底层流防阻塞与 UAF。
  - `gemini-live-1` 听译与说译均使用 `temperature = 0.2` 与扩充后的中/日/英双语战术术语词表（预配通用 + 战地系列 + 猎杀对决 + 瓦洛兰特 151 项双语映射，用户自定义词条排在最前，`MAX_GLOSSARY_PHRASES = 220` 不截断）。

## 线程安全音频引擎（`_PortAudioManager`）

- Windows 下的 PortAudio `Pa_Initialize()` / `Pa_Terminate()` 非线程安全；并发创建多个 `PyAudio()` 实例会触发 `pa_front.c:233` 断言崩溃。
- `gamelingo/audio.py` 将所有 `PyAudio` 初始化、WASAPI 设备枚举与流开关收敛至单一互斥锁保护的 `_PortAudioManager` 单例，并跟踪活动流句柄，确保有流运行时绝不触发 `terminate()`，彻底消除多线程竞态。

## 双通道物理隔离与路由防呆校验

- 对于双通道耳机（如 Sony INZONE H9 II 的 `Game` 与 `Chat`）：回环捕获 `Game [Loopback]`、中文语音播报到 `Chat`，用户在同一副耳机里同时听到游戏声与中文同传，物理零回声。
- 若用户将回环与中文播报设为同一播放设备，程序自动开启引用计数式 **`EchoGate`**（`acquire()` / `release()`，并在回环 DSP 之前截断回声），在中文语音播放期间及结束后 280 ms 暂停回环送音，杜绝自触发死循环及预览/实时播报并发踩踏。

## 安全、持久化与运行保障

- Gemini API Key 仅通过 WebSocket / HTTP 请求头 `x-goog-api-key` 发送，绝不出现在 URL query string 中；`voices.py` 全部异常重抛采用 `from None` 切断请求头泄漏链。
- 异常信息、日志与无控制台崩溃落盘（`gamelingo-crash.log`）均经过脱敏处理，确保 `AIza...` 密钥与私有 `voice_...` ID 不泄露。
- `config.py` 读取兼容 `utf-8-sig` BOM、损坏配置自动备份为 `.corrupt.<timestamp>.bak` 后恢复默认；写入采用唯一临时文件 + `fsync` + 短重试原子替换，失败即清理临时文件。
- `main.py` 具备 Windows 单实例互斥锁与 `--self-check` 冻结态自检入口，GitHub Actions 采用最小权限拆分（`build-windows` 只读、`release` 仅 tag 写权限）并在发布前对单文件 exe 执行 `--self-check` 冒烟门禁。
- `config.local.json`、`.env`、`.venv/`、缓存与构建产物均在 `.gitignore` 中隔离，并全部落在项目目录（非 `C:` 盘）。
