# Changelog

所有日期均按 **Asia/Tokyo (UTC+9 / JST)** 记录。

## [0.17.0] - 2027-01-02

### Fixed (稳定性与 P0/P1 核心治理)
- **修复静音态热改词表崩溃与误开麦（P0-1）**：`app.py` 新增 `_restart_speak_preserving_state()`，移除 `_apply_glossary_live()` 中不存在的 `_set_toggle_mic_active` 调用；在默认 `toggle` 静音状态下点击「应用词表」或切换音色/语种时，仅热重建持久 WebSocket 会话而不再强制打开麦克风。
- **修复启用定制声线后听译长连接永久建连失败（P0-2）**：`gemini_live_client.py` 抽取公共 `_sanitize_live_prebuilt_voice()`，在 `build_incoming_setup()` 与 `build_outgoing_setup()` 的 `gemini-live-1` 分支统一清洗 `voice_*` / `voicekey_*` / `replicate`，避免非法定制声线 ID 传入 `prebuiltVoiceConfig.voiceName`。
- **修复 WASAPI 回环失联静默卡死与 PortAudio 阻塞停机僵尸锁死（P0-3 / P0-4）**：
  - `StreamingLoopbackListener` 新增 `stream.is_active()` 失联检测、移除短读 `OSError` 静默吞错、在等待后重读可用帧数，并支持 3 次退避自动重建流与 `on_fatal_stop` 状态同步（`StreamingMicListener` 同步支持通道数回退与自动重连）。
  - `_PortAudioManager` 改为持有真实流对象映射并新增受锁保护的 `abort_stream()`（优先经 `pyaudio.pa.abort_stream(stream._stream)` 立即中止底层流，关流后调用为空操作杜绝 UAF 竞态）与 `shutdown(force=True)`，彻底解除 `stop()` 遇失联端点时的僵尸线程与“刷新设备”锁死。
  - `_enumerate_from_pa()` 补齐无 WASAPI 与单设备 `OSError` 异常隔离。
- **修复 Hold 热键 83 Hz 死循环风暴与热键误触发（P0-5）**：
  - `GlobalHotkeyWatcher` 的 `hold` 模式改为上升沿激活，校验失败回调 `sync_active(False)` 不再以 83 Hz 狂刷提示音和日志；`_run()` 全程异常保护并上报 `on_error`，线程永不静默死亡；`open_mic`/暂停态改事件等待零高频轮询；`toggle` 模式摒弃跨进程竞争的 `0x0001` 位并屏蔽字母/数字热键的 `Ctrl/Alt/Win` 修饰组合；`capture_next_pressed_key()` 剔除通用 `0x10/0x11/0x12`，正确识别 `RALT`/`RCTRL`。
  - 启动时保留「测键」绑定的任意自定义热键（不再重启重置回 `T`），测键期间暂停热键响应且先更新键位再恢复。
- **修复播报队列无界延迟雪崩并支持即时打断（P0-6）**：
  - `StreamingAudioPlayer` 增设 `MAX_QUEUE_BYTES`（3 秒上限，超限丢弃最旧未播分片）、新增 `flush()` / `interrupt()` 立即清空待播队列并中止当前播放、采用有状态 `AudioResampler` 与 `<=40 ms` 小块可打断写入消除分片边界咔哒声，输出流热保活 3 秒避免 400 ms 网络抖动截尾。
- **修复 Gemini Live 长连接轮换丢句、热待机退化与打断信号处理（P1-1 ~ P1-5）**：
  - `build_incoming_setup()` / `build_outgoing_setup()` 为 `gemini-live-1` 启用 `contextWindowCompression.slidingWindow`，消除长局 15 分钟纯音频硬断连风险。
  - `PersistentLiveListenSession` 维护精确的 `pending_turns` 计数（每次 `turnComplete` 减 1 而不直接归零，保障双句连发遇 12 轮/`GoAway` 不截杀第二句）、解析 `goAway.timeLeft` 并立即唤醒空闲 `sender()`、`receiver()` 增加 `finally` 兜底清理未完成流式字幕与音频轮次。
  - 解析 `serverContent.interrupted`（`parse_server_content_ex()`），抢话打断时清空缓冲、清流式字幕并冲洗 Live 直连播报队列（同时在 3.8 TTS `suppress_audio=True` 模式下不误切正在播报的 3.8 TTS 语音）；跳过 `thought` part 并防 base64/奇数字节异常。
  - 精确按实际 `ws.send` 业务流量计算 100 s 热待机余量（空事件不再重置计时撞上 120 s `1008`）；可恢复断连保持 `eager_connect = True` 与抖动退避（健康长连接 `>=10 s` 自动重置退避），不可恢复错误（`api key not valid` / `permission denied` / `spend cap` / `1007`）触发 `on_fatal_error` 停止无限重连并在浮窗红字告警；`_in_queue` 有界限容（120 项）+ 过期旧音频裁剪 + `request_stop()` 立即取消握手与休眠 + 闭环 `RuntimeError` 防护。
- **修复音频 DSP 精度、回声门控竞态与 Silero VAD 漂移（P1-8 ~ P1-11）**：
  - 修复 `AudioResampler` 非整数采样率（44.1 kHz / 8 kHz 蓝牙 HFP）每块多跳 1 采样的 `+1.0` 相位 Bug，并按抽取比自适应扩展 FIR 阶数（31–191 taps，改善 96 kHz / 192 kHz 抗混叠）及跨块奇数字节拼接。
  - 5.1 / 7.1 下混权重严格归一化至 `1.00`（跳过 LFE 且保持中置人声响度）消除滤波前削波；全链路 PCM16 工具函数兼容奇数字节输入；`prepare_output_pcm16` 补齐下采样抗混叠、除零防护与高音量 `tanh` 软限幅。
  - `VoicePreProcessor` 改为先算 `speech_gate` 再更新噪底估计，加入稳态高风扇噪底（`< 0.017 RMS` 连续 8 帧）慢收敛与逐样本增益斜坡（消除块边界拉链声），同时完整保护 `0.018–0.021 RMS` 夜间轻声说话不抽搐、防 `noise_floor=0` 除零。
  - `EchoGate` 升级为引用计数（`acquire()` / `release()`）消除预览/测试/实时播报并发踩踏；`StreamingLoopbackListener` 将门控检查前移至 DSP/拼帧之前防解封瞬间漏回声。
  - `SileroVadDetector` 改用内存字节流加载共享单 `InferenceSession` 权重（防非 ASCII 路径问题与双倍内存），扩充 `except (ImportError, OSError)` 保护缺 VC++ 运行库；`StreamingVadSegmenter` 全程 `RLock` 保护，低静音跳帧、句末与长时非语音自动重置 LSTM 状态防漂移。
- **修复音色工坊跨线程 Tk 违例、`requests.Session` 并发与异常脱敏（P1-6 / P1-7 / P2）**：
  - `_play_headset_preview_pcm()` 改为仅读纯 Python 配置字段不再跨线程访问 `tk.StringVar`；`VoiceStudioDialog` 绑定 `<Destroy>` 取消定时器、出声前校验未关闭与序号防乱序、打开不再覆盖已保存语气、删除当前在用音色自动回退 `Achernar`、新增音色库分页「加载更多」并按屏幕工作区自适应尺寸。
  - `GeminiVoicesClient` 改用 `threading.local()` 线程隔离 `Session` 并提供 `close()`、所有异常重抛改为 `from None` 切断请求头泄漏链、修复 SSE `"error": null` 误判与 `status == "failed"` 检测、`delete_voice` 去前缀并 URL 编码；`_speak_tts_worker_loop` 接收快照并外层兜底 `Exception`；`extract_pcm_from_wav()` 校验 16-bit 位宽与损坏拦截。
- **修复关窗僵尸化、测耳机播报 Prompt 错配、字幕浮窗多屏/防抢焦点/防掉底与配置防损坏（P1-12 ~ P1-15）**：
  - `_collect_config()` / `_apply_vad_live()` 对 Spinbox 做安全解析钳制；`_on_close()` 分段容错 + 并发 `request_stop()` 扇出 + 保留 `_speak_tts_queue` `None` 退出哨兵，彻底消除关窗卡死与无法关闭。
  - `_poll_ui_queue()` 设单批 64 条上限、合并去重电平更新、按方向隔离流式字幕与正式字幕、修复长连接「已就绪」状态恢复浮窗顶栏；`_log()` 裁剪保留最多 800 行；运行中切换设备/语种自动安全热重启。
  - 「测耳机中文播报」改为 `direction="incoming"` 走听译 `build_incoming_setup()`，不再误走外发英文原样复读 Prompt。
  - `SubtitleOverlay` 与 `ui_scale.py`：64 位安全 `SetWindowLongPtrW` + `WS_EX_NOACTIVATE` + `SetWindowPos(SWP_FRAMECHANGED)` + `SW_SHOWNOACTIVATE` 防止抢占全屏游戏焦点；通过 Win32 `EnumDisplayMonitors` 完整支持多显示器负坐标与副屏记忆；触底自动向上推移防止最新行掉出屏幕；`visible=False` 消除启动闪窗；主体全区域支持拖拽；`scale_from_dpi` / `px` 增加 `NaN`/`Inf` 防护并校验 Win32 DPI API 返回值。
  - `load_config()` 改用 `utf-8-sig` 兼容 BOM，解析失败或非对象 JSON 时先自动备份 `config.local.json.corrupt.<timestamp>.bak` 再恢复默认并告警，全 47 字段做类型强转与范围钳制；`save_config()` 使用唯一临时文件 + `fsync` + 短重试 `os.replace` 且失败必清理临时文件不留明文密钥。
  - `main.py` 新增 Windows 单实例互斥锁、脱敏崩溃日志落盘（`gamelingo-crash.log` 剥离 `AIza...` / `voice_...`）及冻结态自检参数 `--self-check`；GitHub Actions 拆分最小权限 `build-windows` (`contents: read`) + `release` (`contents: write`) 并在打包后执行 `GameLingo.exe --self-check` 冒烟门禁；同步更新 `config.example.json`。

### Verified
- **独立只读红队代码复审**：排查并即时收口全部 3 项 High（`pyaudiowpatch.pa.abort_stream` 与关流 UAF 保护、`已就绪` 浮窗状态恢复、`pending_turns` 递减防双句轮换丢句）、2 项 Medium（3.8 TTS 禁误打断、`VoicePreProcessor` 保护夜间轻声）与 3 项 Low（`utf-8-sig` BOM、健康长连接重置退避、关窗哨兵/测键解禁/`all_voice` 15s 顺序）。
- **单元测试 & 变异验证**：从 51 项扩充至 **87 项**离线单元测试全部通过；对新增核心守卫执行 **19 项源码级变异验证**，19/19 全部被对应单测精确击杀（`killed=19/19`），恢复后 87/87 全绿。

## [0.16.0] - 2027-01-02

### Added
- **预配战地系列 / 猎杀对决 / 瓦洛兰特三大游戏双语词包 + 自定义术语输入框**：
  - `config.py` 新增 `GAME_TERM_PACKS`（`battlefield` 战地系列、`hunt` 猎杀对决、`valorant` 瓦洛兰特，默认全部勾选，无需切游戏下拉框），共 151 项中/英/日高信号报点与黑话映射（如 `IFV/步战车`、`spawn beacon/重生信标`、`defib/电击器`、`bounty/赏金`、`dark sight/暗视`、`necro/死灵`、`burn body/烧尸`、`Spike/爆能器`、`Operator/冥驹`、`dry peek/干拉`、`fake defuse/假拆`、`eco/经济局`、`save/保枪`、`retake/回防` 等）。
  - 旧配置升级自动默认开启全部 3 个预配词包；手动取消勾选并保存后按用户选择持久化。
  - 新增 `parse_custom_phrases()` / `format_custom_phrases()`，支持英文逗号、中文逗号、顿号、分号、换行分隔并自动去重；`effective_phrases()` 把用户自定义词条排在最前面（最高优先级）。
  - `gemini_live_client.py` 将注入提示词的术语上限从 60 提升至 `MAX_GLOSSARY_PHRASES = 220`，确保全部预配词包与自定义词条完整注入、不被截断。
  - **设置**页新增「游戏术语与自定义词表」卡片：展示 3 个预配词包复选框、实时生效计数、自定义术语输入框以及「应用词表」按钮（如当前正在同传，点击后自动保存并热重启会话立即生效）。

### Verified
- **三游戏黑话 48 kHz 实测**（即使 SAPI 语音把部分谐音读糊，模型仍凭双语词表准确还原）：
  - 战地系列：`步战车 / B点压制 / 医疗兵拉我 / 重生信标` → `"The IFV is suppressing us at B, medic, pick me up, drop a spawn beacon."`
  - 猎杀对决：`房区惊乌鸦 / 独狼开死灵 / 烧尸` → `"Crows at the compound. Watch out for solo necro, ... burn the body."`
  - 瓦洛兰特：`A大架点 / 静步转B小下包 / 别干拉 / 经济局保枪` → `"There's a sniper holding an angle at A main. We're walking to rotate B short to plant. Don't dry peek, it's an eco round, save guns."`
- **200% 高 DPI 界面截图核对**：`设置`页新卡片排版对齐清晰、无重叠裁切。
- **单元测试 & 变异验证**：全部 51 项单元测试通过；3 项新变异验证（颠倒自定义词条优先级 / 破坏中文分隔符解析 / 退回 60 项截断上限）均按预期失败并恢复通过。

## [0.15.0] - 2027-01-02

### Fixed
- **修复听译 WASAPI 回环偶发丢字 bug**：以前 `StreamingLoopbackListener` 在 50 ms 轮询周期内遇到回环短读（不足整帧 1600 字节）时会调用 `buf_16k.clear()` 清掉已收到的半帧真实音频并塞入 50 ms 静音，导致队友说话句中偶发缺字。新增 `LoopbackFrameAssembler` 跨轮询保留半帧音频，仅在真正静音空闲（≥ 90 ms）时对尾帧补零输出，不再丢字。
- **消除重采样分块边界咔哒声（`AudioResampler`）**：旧版逐块零填充 15 阶 FIR + 线性插值会在每 50 ms 边界产生 20 Hz 咔哒畸变。新增有状态 `AudioResampler`，跨块保持 31 阶 Blackman-sinc 抗混叠滤波尾与连续相位；48 kHz → 16 kHz 采用精确 3:1 整数抽取，44.1 kHz → 16 kHz 保持连续分数相位。
- **5.1 / 7.1 环绕声回环下混优化**：丢弃 LFE 低音炮通道（通道 3，爆炸/重低音）并提高左右/中置人声权重，不再把 8 声道平均稀释 1/8。

### Improved
- **85 Hz 二阶 Butterworth 高通滤波 + 自适应底噪 AGC**：
  - 听译回环新增 `HighPassFilter`（85 Hz，仅高通不加 AGC），在进入 Silero VAD 与 Gemini Live 前滤除爆炸/引擎超低频轰鸣。
  - `VoicePreProcessor` 升级为 85 Hz 二阶 Butterworth 高通 + 自适应底噪跟踪（`_noise_est`），词间停顿时不再把风扇/呼吸底噪拉高到 4× 增益。
  - `StreamingVadSegmenter` 在说话过程中始终把轻辅音帧送入 Silero VAD，保持 RNN 状态连续。
- **模型识别与转述保真度优化**：
  - `gemini-live-1` 听译与说译 `generationConfig` 新增 `temperature = 0.2`，减少嘈杂环境下的幻听与日/英原样转述漂移。
  - 扩充 `GAME_PRESETS["通用 (Generic)"]` 战术术语词表（新增中/日/英常见报点词如 `残血`、`架枪`、`封烟`、`拉我`、`突っ込む`、`回復`、`bounty`、`sniper`、`knocked` 等），并加强噪声静默提示词约束。
- **实测验证**（48 kHz 立体声 SAPI 音频经 `AudioResampler` + `VoicePreProcessor` 流入 `PersistentLiveSession`）：
  - 正常中文、轻声（22% 音量）+ 25% 40 Hz 低频轰鸣中文、日文原样转述、英文原样转述 **4/4 一字不差**（`残血/架枪/封烟/拉人` 全命中，日文 `気をつけて` 不再漂移为 `気につけて`）。
  - 新增 4 项单元测试（重采样无边界突变、7.1 去 LFE 保中置、回环短读不丢字、85 Hz 高通与自适应底噪防抽吸）并扩展 Live 配置断言，全部 49 项单元测试通过，4 项变异验证均按预期失败并恢复通过。

## [0.14.0] - 2027-01-02

### Added
- **听译流式字幕**：字幕浮窗不再等整句结束（`turnComplete`）才出字。队友说完后最下面一行先显示原文，译文边收边补（末尾带 `…`，颜色稍暗），整句结束时换成正式字幕。
  - 实测（`gemini-live-1`，SAPI 语音按真实语速推流，听译目标简体中文，每种 3 次取中位数，时间从队友说完算起）：

    | 队友说的 | 原文出现 | 第一段译文出现（新） | 整句字幕出现（旧） |
    |---|---|---|---|
    | 英文长句（约 5 秒） | 386 ms | 524 ms | 4905 ms |
    | 日文句子（约 4 秒） | 177 ms | 289 ms | 4068 ms |

  - 旧做法要等服务端把整句中文语音都生成完才发 `turnComplete`，所以字幕比耳机播报还慢好几秒；现在字幕和耳机播报基本同步。
  - `gemini-live-1` 的原文转写要等说完才下发，所以说话过程中还不会出字。
- 实现：`PersistentLiveListenSession` 新增 `on_partial` 回调；`SubtitleOverlay.set_live_entry()` 只改已有 Label 的文字，不重建浮窗；UI 每 25 ms 只取最新一条流式更新；流式行 10 秒没有更新自动移除。说译方向不变。
- 服务端断句保持固定 400 ms，不在设置里开放。
- 新增 2 个单元测试（流式回调顺序与清行、浮窗原地更新与正式字幕替换），变异验证 4 项（去掉流式回调 / 去掉清行 / 去掉原地更新 / 正式字幕不替换流式行）均使测试失败，恢复后全部 45 项通过。

## [0.13.0] - 2027-01-02

### Changed
- **说完到出译音更快（服务端断句 400 ms）**：`gemini-live-1` 的听译与说译 `setup` 新增 `realtimeInputConfig.automaticActivityDetection.silenceDurationMs = 400`（常量 `LIVE_SERVER_SILENCE_MS`）。实测（SAPI 语音按真实语速推流，「说完 → 首个译音字节」）：
  - 改前（默认服务端断句）：中文约 918 ms，日文约 700 ms。
  - 改后（走程序自己的 `PersistentLiveSession`，本地断句 600 ms 不变，每种 3 次取中位数）：中文 552 ms，日文 213 ms，英文 448 ms。
  - 带 450 ms 句中停顿的中文句子：默认设置与 300/400 ms 一样会切成两段，400 ms 没有让断句更碎；译文质量没有变化。
- **热待机**：连续 100 秒不说话后，空闲连接被关闭的同时立刻静默建好新连接（不再刷「正在连接/已就绪」日志）。以前这之后的第一句话要多等约 2 秒握手 + `setup`；实测空闲后第一句中文 554 ms，与平时一致。空闲连接不发音频，不消耗 token。

### Notes
- 试过手动 VAD（关闭服务端自动断句、由程序发 `activityStart`/`activityEnd`），反而慢约 300 ms，未采用。
- Live Translate 分支（界面已不再调用）不加服务端断句配置。
- 新增 2 个单元测试（服务端断句配置、热待机不等语音直接静默重连），并做了变异验证：去掉对应代码后两项测试均失败，恢复后全部 43 项通过。

## [0.12.0] - 2027-01-02

### Changed
- **Live 模型锁定为 `gemini-live-1`**：设置页移除模型下拉框，改为只读显示 `gemini-live-1（已锁定）`；听译、说译与自检全部固定使用 `gemini-live-1`。
- 移除只在 `gemini-4-live-translate` 下可用的「复刻本人原声」音色选项及相关提示。
- `load_config()` 自动迁移旧配置：`backend` 统一改为 `gemini_live_1`，音色 `replicate` 改为 `Achird`。
- `gemini_live_client.py` 中的 Live Translate 协议适配代码与单元测试保留，但不再从界面调用。

## [0.11.0] - 2027-01-02

### Added
- **回队友自动识别我说的语言（中文 / 日文 / 英语）**：
  - 新增设置项「我说的语言」（`speak_source_mode`），默认 **自动识别：中文翻译 · 日/英原样转述**：说中文时译成「译成」里选的目标语言；说日文或英语时不翻译，逐字原样转述给队友；英语提问只转述、不会被模型“回答”。另保留 **只说中文：全部翻译**（即 v0.9.3 起的中文锁定行为）。
  - 自动模式仍把说话人语种限定在中/日/英三种，避免再被误判成法语、韩语、泰语。
  - `gemini-live-1` 实测 6/6 正确（同一长连接内中日英混说）。`gemini-4-live-translate` 只能输出目标语言：自动模式下打开 `echoTargetLanguage` 让说目标语言时原样转述，但日文仍会被译成目标语言。
  - 日志标签按文字脚本判断语种（假名→JA、汉字→ZH、拉丁字母→EN），显示为 `[说·ZH→EN]` 或 `[说·JA 原样]`；主页「回队友」状态卡同步显示当前模式。

## [0.10.0] - 2027-01-01

### Changed
- **面板改为「主页 / 设置」两个分页**：
  - **主页**只保留打游戏时常用的内容：一键开启 / 仅听译 / 仅说译开关、「听队友」「回队友」两张状态卡（状态灯 + 运行状态 + 当前设备/模型/音色/热键摘要 + 实时电平条）和实时对话记录。
  - **设置**页收纳 Gemini Key/模型、听队友与回队友设备、热键、音色工坊、字幕浮窗与语音测试，并顶部集中放置「保存配置 / 刷新音频设备 / 一键测试 Gemini Live」；窗口较小时可滚轮滚动。
  - 窗口底部新增状态栏，始终显示最新一条日志（在设置页做自检也能看到结果）。
- **高 DPI 清晰显示**：新增 `gamelingo/ui_scale.py`，启动时声明 Windows 系统级 DPI 感知，不再被系统位图拉伸发虚；窗口尺寸、内边距、滑块、电平条、复选框、字幕浮窗与音色工坊均按显示器缩放比例自适应（在 200% 缩放下实测 `winfo_fpixels('1i') = 192`、UI 倍率 2.0）。基础字号由 9pt 提升至 10pt，滑块轨道改为高对比度。
- 字幕浮窗记忆位置现在会被限制在屏幕范围内，避免更换分辨率或缩放后浮窗跑到屏幕外。

## [0.9.4] - 2027-01-01

### Added
- **麦克风语音前端增强（`VoicePreProcessor`：高通去底噪 + 语音软 AGC 自动增益 + 软限幅）**：
  - 在 `StreamingMicListener` 与 `LivePttMicStreamer` 上新增无爆音跨帧直流/低频底噪滤除（O(N) 移动平均高通滤波，消除风扇嗡嗡声与喷麦低频）及语音感知软 AGC（安静底噪不放大、偏轻无线耳机麦人声平滑提升至约 `-17 dBFS` 清晰响度，叠加 `tanh` 软限幅防大喊爆音），显著改善中文前后鼻音与轻声的识别准确率。
- **修复 `gemini-live-1` 极短句 `generationComplete` 提前触发结算的时序问题**：`parse_server_content()` 严格以 `turnComplete` 作为回合结束信号，保证短句音频完整播报完毕后再结算。

## [0.9.3] - 2027-01-01

### Fixed
- **修复回队友说中文时偶发被误识别为法语/泰语/韩语的问题**：
  - 在 `build_outgoing_setup()`（同时覆盖 `gemini-4-live-translate` 与 `gemini-live-1`）中显式锁定说话人源语种为中文普通话（Mandarin Chinese `zh-CN`）并限定战术射击游戏开黑语境，防止短句（「喂喂喂」、「能听见吗」、「玩猎杀对决」）被 70 语盲猜歪成其他语种。
  - 在 `gamelingo/audio.py` 的 `downmix_and_resample_pcm16()` 中加入 15 阶汉明窗 Sinc 抗混叠低通 FIR 滤波（截止 `0.42 × dst_rate`），彻底消除 48 kHz 耳机麦克风降至 16 kHz 时的高频齿音混叠失真。

## [0.9.2] - 2027-01-01

### Fixed
- **彻底修复 `gemini-4-live-translate` 句尾残缺并错位拼接到下一句开头的问题**：
  - `gemini-4-live-translate` 属于持续前瞻同传模型，依赖输入音频时钟推进来冲刷最后 1~2 秒缓冲，旧版在 VAD 停顿 650 ms 后直接停发并送出 `audioStreamEnd` 会导致句尾滞留到下一句开口才吐出。
  - `v0.9.2` 改为句末自动补发 `2.4 s` 静音时钟帧（新语音到达立即打断补帧，无额外延迟；空闲期间依然 0 耗流），并将接收端句末结算窗口放宽至 ~1.25 s（5 帧静音且无新转写），防止句中自然换气被腰斩。
  - 将单句最长持续时长 `max_utterance_s` 默认值从 `8.0 s` 放宽至 `15.0 s`，避免较长中文口语被强行截断。

## [0.9.1] - 2027-01-01

### Fixed
- **深度适配 `gemini-4-live-translate` 持续流式同传与原声复刻**：
  - 修复 `build_incoming_setup("gemini-4-live-translate", voice_name="replicate")` 未省略 `speechConfig` 的隐患（同时拦截 `voice_...` 定制 ID 传入 Live Translate），听队友与回队友两路均可原生启用说话人原声复刻。
  - 在 `PersistentLiveSession` 接收端针对 `gemini-4-live-translate` 持续吐出静音填充帧且不发 `turnComplete` 的协议行为，新增轻量 PCM 静音帧裁剪与 500 ms 句末自动结算：确保译文字幕与实时日志每句即时刷新，且 `EchoGate` 与播放流及时释放不锁死。

## [0.9.0] - 2027-01-01

### Added
- **「音色工坊」：Gemini Voice Design 定制角色声线（预置 *Summer Pockets* 鸣濑白羽风等 4 套模板）+ 2,000+ 真人扩展音色库**：
  - 新增 `gamelingo/voices.py` 与 `gamelingo/voice_studio.py`，接入 `v1beta /voices` 扩展音色库检索、自定义声线创建/删除，以及 `gemini-3.8-flash-lite-tts` / `gemini-3.8-flash-tts` 的 24 kHz 原始 PCM（`audio/l16`）流式 SSE 语音合成。
  - 预置 **鸣濑白羽风（清冷轻柔）**、**空门苍风（慵懒俏皮）**、**久岛鸥风（爽朗元气）**、**䌷文德斯风（软萌轻甜）** 4 套声线模板与 4 套开黑语气预设（`speech_metadata.style`），支持在工坊内一键生成并直接从耳机试听。
  - 主界面默认音色下拉框扩充为自然真人感精选列表（默认 `Achernar`，含 `Leda`、`Vindemiatrix`、`Callirrhoe`、`Sulafat` 等）并开放 **`复刻本人原声`**（配合 `gemini-4-live-translate` 实时复刻说话人原声）。
  - 升级 `build_outgoing_setup()` 提示词为自然真人开黑口语风格，消除客服播报腔与“人机感”。
  - 智能双引擎发声路由：选中定制声线（`voice_...`）或强制 3.8 TTS 引擎时，自动静默 Live 原音频并将译文流式送入 `gemini-3.8-flash-lite-tts` 合成输出至 `CABLE Input`；选中预设音色时保持 `gemini-live-1` 亚秒级直连。

## [0.8.0] - 2026-12-27

### Added
- **双路本地 AI 人声过滤（Silero VAD ONNX · 听译与回队友双通道独立运行）**：
  - 新增 `gamelingo/vad.py` 并内置官方 MIT 协议 `silero_vad.onnx`（2.10 MB），基于 `onnxruntime` CPU 单线程推理（单帧 < 1 ms、低 CPU 占用，无需 PyTorch）。
  - **听队友（游戏回环）** 与 **回队友（真实麦克风）** 各自持有独立 RNN 状态，实时拦截枪声、爆炸、脚步声、机械键盘敲击与风扇底噪，仅在确认真实人声后才推流给 Gemini Live，同时节省输入 Token 额度并防止激烈交火拖慢队友报点。
  - 引入滞回释放阈值（句中保持为起音阈值的 `0.72×`）与 `300 ms` 预缓冲，确保过滤环境音的同时不吞首音节、不断轻辅音。
  - 界面卡片 1 新增 **AI 人声过滤 (Silero · 抗枪声/脚步/键盘)** 一键开关；开启时左右两侧滑块自动切换为 **人声概率阈值（0.20~0.85，默认 0.50）**，蓝色实时条直接显示 AI 人声概率（0~100%），取消勾选时可随时切回传统音量阈值模式。
  - 更新 `requirements.txt`、`scripts/build_exe.ps1` 与 `.github/workflows/build-windows.yml` 自动打包 `onnxruntime` 与 `gamelingo/assets/silero_vad.onnx`。

## [0.7.0] - 2026-12-27

### Fixed
- **彻底修复启动时 PortAudio `pa_front.c:233` C++ 运行时断言崩溃与设备刷新为 0 的问题**：
  - 引入进程级序列化 `_PortAudioManager` 单例并追踪活动流集合，所有 `PyAudio()` 初始化、WASAPI 设备枚举与流开关严格互斥，彻底消除多线程并发调用 `Pa_Initialize()` / `Pa_Terminate()` 导致的竞态崩溃。
  - 将 `StreamingLoopbackListener` 升级为 `get_read_available()` 非阻塞轮询 + 50 ms 静音心跳，兼容 8 声道 WASAPI 回环并修复游戏完全静音时停止挂起与尾句延迟断句的问题。
  - 修复异常空设备列表时 `_collect_config()` 误将本地 `config.local.json` 中已保存的设备名清空覆盖的隐患。

### Changed & Added
- **消除 VB-CABLE “输出选 Input / 输入选 Output”命名歧义并新增实时链路防呆校验**：
  - 界面将 `物理麦克风` / `虚拟麦输出` 改为更直观无歧义的 **`真实麦克风`** 与 **`送入虚拟线`**，并在卡片底部实时显示管道状态（绿色 `✓ 链路正常：送入 CABLE Input ══▶ 游戏内麦选 CABLE Output`；未选 `CABLE Input` 提示黄色警告；误将 `CABLE Output` 选为真实麦克风时标红并自动拦截防回声死循环）。
  - 优化默认设备自动挑选策略（回环与真实麦均优先跳过 VB-CABLE，送入虚拟线优先精准匹配 `CABLE Input` 而非 `CABLE In 16ch` 或 `S/PDIF`）。
  - 更新 [docs/vb-cable-and-audio-routing.md](docs/vb-cable-and-audio-routing.md) 补充虚拟线管道示意图与原理说明。
- **全局热键升级（精准锁定候选 `T` / `Y` / `MOUSE4` / `MOUSE5`）**：
  - 支持 **按键切换开关 (Toggle：按一下开/再按一下关)**、**按键长按开关 (Hold：按住开/松开关)** 与 **自由麦常开 (Open Mic)** 三种模式。
  - 新增 **热键作用范围** 选项：`仅控制回队友语音` 或 `控制全部语音 (听译+回队友)`。
  - 长按模式升级为 `LivePttMicStreamer` 直连持久 WebSocket（亚秒级出声，并内置 100 ms 起音防误触缓冲），且待机状态下按下热键即可直接触发，无需先点开启按钮。
  - 轮询间隔提升至 12 ms 并结合 `0x8000 | 0x0001` 边沿防抖检测，新增 **热键提示音**（高滴=开 / 低滴=关）与非管理员启动提示。

## [0.6.0] - 2026-12-27

### Added
- **新增「自由麦 (说话自动发)」双向持久长连接模式**：
  - 在 **3. 回队友** 新增 **说话模式** 下拉框，默认 **自由麦 (说话自动发)**（保留 `按住说话 (PTT)` 与 `按键开关 (PTT)`）。
  - 新增 `StreamingMicListener` + `PersistentLiveSession(direction="outgoing")` + 独立 `StreamingAudioPlayer`，直接开口说中文即可边说边译、亚秒级把英文语音流式送入 `CABLE Input`。
  - 新增 **自由麦阈值（VAD）** 滑块与 **播报时暂避麦**（防耳机高音量播报中文时串回物理麦克风导致死循环）。
- **修复 PTT 热键未即时生效与侧键排查**：
  - 为 `说话模式` 与 `PTT 热键` 下拉框绑定即时回调，切换热键无需重启或先保存即刻生效；日志实时输出 `[PTT] 热键已触发/录音结束`。
  - 新增 **检测按键** 按钮（4 秒捕捉鼠标侧键/中键/键盘按键并自动绑定任意 `VK_0xNN` 键码），并提示管理员游戏窗口 UIPI 权限影响。

## [0.5.0] - 2026-12-27

### Added
- **听译支持“耳机中文语音播报 + 屏幕中文字幕”双模式并可一键切换**：
  - 默认同时开启耳机中文语音播报与中文字幕浮窗，界面可随时独立开关与实时调节 **播报音量（10%~150%）**。
  - 新增 **中文播报设备** 选择器，自动优先选择与游戏回环物理隔离的耳机通道（如回环为 `INZONE H9 II - Game [Loopback]` 时自动选中 `头戴式耳机 (INZONE H9 II - Chat)`，实现同一副耳机物理零回声）。
  - 新增 **防自反馈门控（`EchoGate`）**：当回环与播报设为同一输出设备时，播报期间及结束后 280 ms 自动屏蔽回环采集，杜绝自己听自己死循环；界面实时提示 `双通道物理隔离 ✓` 或 `同设备 · 防回声门控已启用`。
  - 新增 **测耳机中文播报** 快捷测试按钮。
- **持久 WebSocket 流式长连接（`PersistentLiveListenSession` + `StreamingVadSegmenter` + `StreamingAudioPlayer`）**：
  - 启动听译时预建 `v1beta BidiGenerateContent` WebSocket 长连接，消除每句话重新握手的延迟。
  - VAD 检测到连续语音后边说边推送 16 kHz PCM 音频帧，停顿后立即发送 `audioStreamEnd`，并逐块流式播报返回的 24 kHz 中文语音。
  - 静音 100 秒自动进入零耗流待机并在下次有声时无损秒连；完成 12 轮或收到 `GoAway` 时自动轮换新会话以防止上下文膨胀推高费用。
- **顶部一键总开关（`▶ 一键开启游戏同传`）**：开游戏只需点一下即可同时启动听译与按键说译（仍保留独立 `仅听译` / `仅说译` 按钮）。
- 新增单元测试覆盖流式 VAD 抗单帧点击、双通道隔离判断、防回声门控时序与播报音量增益。

## [0.4.1] - 2026-12-27

### Fixed
- 修复 `models/gemini-live-1` 拒收纯 `TEXT` 响应模态（WebSocket `1007`）的问题：听译模式改为 `responseModalities: ["AUDIO"]` + `outputAudioTranscription: {}`，客户端读取译文字幕并丢弃音频字节，保持字幕静默不盖脚步声。
- 优化 `_friendly_error()` 区分 `Spend cap breached` 与 `Permission denied`，避免消费上限报错误提示“无权限”。

## [0.4.0] - 2026-12-27

### Changed
- **游戏预设精简为仅内置 `通用 (Generic)`**：移除界面中的游戏预设下拉框（`Hunt: Showdown 1896`、`战术射击 FPS`、`合作 / MMO`），统一内置通用术语。
- **修复深色界面对比度与截断**：修复 Windows `clam` 主题下只读 `Combobox` 与 `Spinbox` 白底浅灰字难以辨认的问题，下拉弹出列表改为深色高对比度；将顶部提示文字独立换行完整显示，不再被截断。
- **增强 Gemini `1008 Permission denied` 错误提示**：自检或连接遇到 `1008` / `Permission denied` 时自动脱敏并明确提示需填入允许调用 **Gemini API** 的密钥（不要填仅限 Translation/STT/TTS 三件套的 Key）。
- 新增单元测试验证 `1008` 错误脱敏与提示文案。

## [0.3.0] - 2026-12-27

### Changed
- **精简界面并全面切换至 Gemini Live API（`v1beta BidiGenerateContent` WebSocket）**：
  - 默认接入 **`gemini-live-1`**，保留可选切换 **`gemini-4-live-translate`**；通过 `x-goog-api-key` 请求头传递 Gemini API Key（不出现在 URL 中），报错自动脱敏。
  - **全球 70+ 语言全自动检测**：移除冗余的“亚服 4 语 / 欧服 4 语 / 8 语并行 / 单语选择 / STT 模型”下拉项，队友语音直接交由 Gemini Live 自动检测并翻译成目标语言字幕。
  - 听译模式在 `gemini-live-1` 上使用纯 `TEXT` 响应模态（省音频输出额度且不盖脚步声）；说译模式使用 `AUDIO` 响应模态（默认音色 `Fola`，24 kHz PCM 输出至 VB-CABLE）并过滤 `<=4` 字节前导静音包。
  - 新增 `gamelingo/gemini_live_client.py` 与 `websockets` 依赖。
  - 界面内置 **一键测试 Gemini Live**（验证 WebSocket 握手与实时翻译）。
- 保留 `gamelingo/gcp_client.py` 模块作为历史兼容库。

## [0.2.0] - 2026-12-27

### Added
- 新增 **多语言自动检测**（基于 Google Cloud Speech-to-Text v1 `alternativeLanguageCodes` 与 Translation v2 自动源语言检测）：
  - **默认 `auto:asia`（1+3 单次请求，1× STT 额度）**：主语言 `en-US` + 备选 `ja-JP`、`ko-KR`、`ru-RU`。
  - **可选 `auto:8`（并行 2 路 STT，2× STT 额度）**：同时覆盖英语、日语、韩语、俄语、德语、法语、西班牙语、意大利语 8 种语言，按置信度择优并在单路异常时自动降级保留另一路结果。
  - **可选 `auto:eu`（1+3 单次请求）**：德语、法语、西班牙语、意大利语。
  - 单语下拉框补充 `意大利语 (it-IT)`。
- 字幕浮窗与实时日志新增检测到的语言标签（如 `[听·JA]`、`[听·RU]`、`[听·DE]`、`[听·IT]`）。
- 新增 5 项单元测试覆盖默认 1+3 配置、8 语并行择优、单路容错、意大利语支持与 Translation v2 省略 `source` 自动检测。

## [0.1.0] - 2026-12-27

### Added
- 初始化 **GameLingo** 全游戏通用实时双向语音同传桌面项目（Windows，基于 Python 3.14 + `tkinter` + `PyAudioWPatch` + `numpy` + `requests`）。
- 实现 `gamelingo/gcp_client.py`：
  - 接入 **Google Cloud 三件套** REST 接口：Speech-to-Text v1（`speech:recognize`）、Translation v2（`translate/v2`）、Text-to-Speech v1（`text:synthesize`）。
  - 严格通过 `X-Goog-Api-Key` 请求头传递 API Key（不出现在 URL 中），并对错误详情执行密钥脱敏。
  - 支持 WAV 容器自动解码为原始 PCM16、HTML 实体反转义，以及内置 **一键测试 API 三件套**（Translate → TTS → STT 闭环校验）。
- 实现 `gamelingo/audio.py`：
  - 枚举 WASAPI 回环设备、物理麦克风和播放设备。
  - 内置 `numpy` 立体声混音与重采样（支持 48 kHz ↔ 16 kHz / 24 kHz ↔ 48 kHz）、能量型 VAD 断句器（含 250 ms 预缓冲防吞字）。
  - 实现线程安全的 `LoopbackListener`、`MicPttRecorder`、`AudioPlayer`。
- 实现 `gamelingo/hotkey.py`：基于 Win32 `GetAsyncKeyState` 的零依赖全局 PTT 热键监听（支持 `hold` / `toggle` 模式及鼠标侧键 `MOUSE4`/`MOUSE5`）。
- 实现 `gamelingo/overlay.py`：无边框、置顶、半透明深色字幕浮窗，支持 `WS_EX_LAYERED | WS_EX_TRANSPARENT` 鼠标穿透锁定、拖动定位、自动清屏与原文切换。
- 实现 `gamelingo/app.py` 与 `main.py`：深色控制面板 GUI，内置多游戏术语预设（通用、`Hunt: Showdown 1896`、战术射击 FPS、合作/MMO）、实时电平表、字幕/热键/音色控制及测试播报功能。
- 新增 `scripts/setup_env.ps1`、`scripts/run.ps1`、`scripts/build_exe.ps1`（严格兼容 Windows PowerShell 5.1，虚拟环境与构建缓存全留在项目目录内，不污染 `C:` 盘）。
- 新增 `.github/workflows/build-windows.yml`：GitHub Actions 自动运行单元测试、构建单文件 Windows `GameLingo.exe` 与 SHA-256 校验文件，并在打 `v*` 标签时自动发布 Release。
- 新增 `tests/test_core.py` 单元测试与 `docs/` 完整文档（架构说明、部署指南、VB-CABLE 防回声路由）。
- 配置 `.gitignore` 隔离 `config.local.json`、`.env`、Service Account JSON、虚拟环境与构建产物。
