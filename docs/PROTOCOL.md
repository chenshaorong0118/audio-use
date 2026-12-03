# 音频/控制协议与实机验证矩阵

## 1. 通道与音频方向

硬件实时音频使用**无连接 UDP 8766**；HTTP 控制台和 WebSocket 控制使用 **TCP 8765**。网关 UDP 监听端口实际为 `GATEWAY_PORT + 1`，固件从已配置的 WebSocket URL 解析主机与端口，再使用同一主机、端口加一发送 UDP。当前硬件 UDP 使用 IPv4。

这次迁移移除了音频通路的 TCP 队头阻塞（HoL）及旧通路中观测到的断连；UDP 本身不保证送达、不重传，也不保证顺序，不能据此宣称任何网络下零丢包或零断连。

本文方向均相对于网关：

- **Uplink / caller**：手机/电脑的 USB Speaker OUT → ESP32 → 网关 → AI（对方声音）。
- **Downlink / AI**：AI / DTMF → 网关 → ESP32 → USB Mic IN → 手机/电脑（注入通话的声音）。

USB 可以为 16 或 48 kHz；**内部和网络音频始终为 16 kHz、PCM16 signed little-endian、单声道**。每个标准音频帧 20 ms = 320 样本 = **640 B**。

## 2. UDP 数据报

实现：`main/udp_audio.{h,c}`、`gateway/server.py`（`struct.Struct("<2sBBI")`）。标准音频报文 **648 B**，其中头部 8 B：

| 偏移 | 长度 | 字段 | 格式 |
|---|---|---|---|
| 0 | 2 B | magic | ASCII `AU`（`0x41 0x55`） |
| 2 | 1 B | type | `0x01` uplink；`0x02` downlink；`0x03` hello |
| 3 | 1 B | flags | `0x01` = flush；普通音频为 `0x00` |
| 4 | 4 B | seq_le | 无符号 32 位小端序号 |
| 8 | 640 B（音频） | PCM16 | 320 个小端有符号 16 位样本 |

- 固件 Wi-Fi 就绪即发送 **hello（`0x03`，仅 8 B 头）**，之后约每 2 秒重发；网关记住来源 IP/UDP 端口并向该地址回送音频，无 UDP 握手。
- uplink/downlink 音频发送各自递增序号。hello 复用固件当前发送序号。网关发出的 UDP flush 也递增下行序号。
- 网关通过来源 IP 匹配已注册的 WebSocket 端点；无匹配时使用 `sticks3`。UDP 头没有设备 ID 或 token，不能据此保证同一来源 IP 后多个设备的独立识别。
- 序号用于基础缺口计数，**不是**重传、排序或可靠交付协议。
- 打断时，网关清空待发队列，向设备发送 **`type=0x02, flags=0x01` 的 8 B 无音频 UDP 报文**，约 **5 ms** 后重复发送一次，同时通过 WebSocket 发送 JSON flush；新音频等待第二个 UDP flush 发出后再发送。固件收到 UDP flush 标志后清空播放缓冲并重置接收序号跟踪，再处理可能携带的音频。
- 网关采用基于事件循环单调时钟的 **20 ms 下行节拍器**，在 ESP32 **256 KB PSRAM 环形缓冲**中维持估算约 **650 ms 目标提前量**，启动及停顿后以 **3 ms 间隔**补帧。尾部不足 640 B 的音频在 **60 ms 无新音频**后补零成帧发出。无需修改固件；固件桥接预缓冲默认仍为 140 ms，目标提前量不构成固定端到端延迟保证。

网关仅接收已连接设备 WebSocket 同源 IP 的合法 HELLO/640 B 上行报文，断开设备后移除 UDP 映射；这不是 UDP 身份认证。

示例：uplink，flags=0，seq=1，随后为 640 B PCM16：

```text
41 55 01 00 01 00 00 00 [640 bytes PCM16 LE]
```

## 3. WebSocket JSON 控制

设备连接：`ws://<gateway-host>:8765/ws/device`。可选 `?id=<endpoint-id>`（默认 `sticks3`）；配置 `GATEWAY_TOKEN` 后需附加 `token=<token>`。当前 token 仅校验该设备 WebSocket，**不认证 UDP、Web 控制台或配网页面**；应在可信局域网使用，不能作为公网访问保护。

### 网关 → 设备：打断清空

```json
{"type":"flush"}
```

清空设备播放队列并重置预缓冲；不宣称所有主机/网络条件下都能在固定毫秒数内停止声音。

### 网关 → 设备：HID 命令

```json
{"type":"hook","action":"hangup"}
```

支持 `answer`、`hangup`、`center`、`drop`、`pulse`、`mute`。固件异步执行，避免阻塞 WebSocket 接收任务。`answer` / `center` 发送 Consumer Play/Pause；`hangup` 依次尝试 Consumer Play/Pause **`0xCD`** 和 Telephony Drop **`0x26`**；另有 Hook Switch `0x20` 与 Phone Mute `0x2F`。

**已实现命令不等于主机已挂断**：大陆版微信缺少 CallKit，自动挂断未验证；iOS 蜂窝电话 HID 挂断仍在验证中。网关的工具返回/发送状态也不能作为远端通话结束的证明。

### 设备 → 网关：约每 2 秒状态心跳

以下仅为字段格式示例，不是实测数据；IP 和 RSSI 为示例值。

```json
{
  "type":"status",
  "board":"sticks3",
  "usb_mounted":true,
  "spk_active":true,
  "mic_active":true,
  "spk_rms":1820,
  "underruns":0,
  "uac_rate":48000,
  "ip":"192.0.2.2",
  "rssi":-54
}
```

### UI → 网关：接听门控（`/ws/ui`）

`start` 在原有会话参数上增加以下可选字段（示例为默认值）：

```json
{"cmd":"start","provider":"gemini","model":"gemini-3.8-live","wait_for_answer":true,"ai_speak_first":false,"gate_mode":"auto_smart"}
```

- `wait_for_answer`：默认 `true`，预连接提供方并进入 `armed`，阻止铃声音频进入 AI，也阻止 AI 下行；Mac 实时监听仍可听到对方及铃声。设 `false` 则直接进入 `live`。
- `gate_mode`：默认 `auto_smart`，过滤微信/蜂窝呼出铃声，至少 **400 ms 变化语音证据**后自动开麦，并先送入最多 **700 ms 连续音频预卷**，保留首句“喂？”。铃声停止也可触发，但需近期环境音证据；纯数字静音或断包不算接听。`manual` 仅手动开麦；`auto_mic` 适合来电，在活动端点心跳 `mic_active` 从 `false` 变为 `true` 时开麦，不适合靠呼出时的 USB 麦克风状态判断接听。音频检测是启发式判断，不是电话接通信令。
- `ai_speak_first`：默认 `false`；设 `true` 则手动、硬件开麦或铃声停止触发 `live` 时给 AI 发送主动开场提词；`auto_speech` 不发提词，避免打断首句。
- `{"cmd":"call_answered"}`：手动将 `armed` 切为 `live`，对应空格键 / 一键 📞 已接听、AI 开麦，可覆盖自动检测；此命令仅打开 AI 门控，不发送 HID 接听。
- `{"cmd":"arm_call"}`：保留 AI 会话，取消当前回复、清空音频及检测历史，回到 `armed` 等待下一通。

硬件 `mic_active=false` 阻止自动开麦；先观察到活动后，`mic_active=false` 且 `spk_active=false` 的完整心跳持续 4 秒，网关自动 `arm_call`。部分心跳不能证明连续空闲。待机时 1008/不活动断连保留 `armed`，发送 `{"type":"provider_sleep","sleeping":true}` 及“待机休眠中，接通后自动重连”；接听时先完成提供方重连再释放音频。其他意外断连结束会话。

### 网关 → UI：门控状态

```json
{"type":"call_state","state":"live","trigger":"auto_speech"}
```

`state` 为 `idle`（无会话）、`armed`（等待接听、AI 静音）或 `live`（AI 双向音频已开启）；可选 `trigger` 为 `manual`、`mic_active`、`auto_speech` 或 `auto_ring_stop`。初始 `init` 消息也包含 `call_state`、`gate_mode` 与 `provider_sleeping`，供重连同步；状态代表网关门控，不证明远端电话已接通。

## 4. 电脑虚拟声卡 WebSocket 音频回退

`gateway/desktop_audio_bridge.py` 使用同一 `/ws/device` 端点，并保留二进制音频格式：

| 首字节 | 方向 | 后续载荷 |
|---|---|---|
| `0x01` | 电脑桥接 → 网关 | 20 ms、16 kHz PCM16 LE mono（640 B） |
| `0x02` | 网关 → 电脑桥接 | 20 ms、16 kHz PCM16 LE mono（640 B） |

此格式为 **641 B WebSocket 二进制消息**，不是 648 B UDP 报文。硬件当前发送 UDP 音频，WebSocket 承担状态、flush、HID hook；电脑桥接继续使用 WebSocket 音频。浏览器 `/ws/ui` 提供控制台、字幕、端点选择和实时 Mac 双通道监听。下行监听音频由每客户端独立的 **40 帧有界队列**异步发送；入队非阻塞，满时丢弃最旧帧，避免慢浏览器反压 UDP 下行节拍器。

## 5. 固件变体与配网

CI（`.github/workflows/build.yml`，ESP-IDF v5.4）配置五种构建：

| 变体 | USB 采样率 | 行为 |
|---|---|---|
| `bridge` | 16 kHz | Wi-Fi UDP 音频 + WebSocket 控制。 |
| `bridge48k` | 48 kHz | 同上，推荐 iOS VoIP / 微信；相位连续 3:1 DSP 接内部 16 kHz。 |
| `loopback` | 16 kHz | 离线全双工数字回环，默认 400 ms 延迟。 |
| `loopback48k` | 48 kHz | 离线回环，使用相同 48↔16 kHz DSP。 |
| `tone440` | 16 kHz | 离线 440 Hz 间歇测试音与 Speaker 电平监控。 |

48 kHz DSP 在 USB 回调之间保留相位：下采样为三样本均值抽取，上采样为三倍线性插值；网络数据格式不变。UAC 2.0 为同步端点、16 位单声道、`0x0402` Headset，无显式反馈端点。

桥接模式未设置 Wi-Fi 时启动 **`AudioUse-Setup`** SoftAP。手动访问 **`http://192.168.4.1`**，填写 Wi-Fi、网关 WebSocket URL 与可选 token，保存 NVS 后重启；STA 重复连接失败也会开启 AP。联网成功后关闭 AP、回到 STA，配网页面仍位于 **`http://<esp32-ip>/`**。这不是自动弹出页面或 DNS 劫持的保证。

`sdkconfig.defaults` 中 **`CONFIG_HTTPD_MAX_REQ_HDR_LEN=2048`** 支持现代浏览器请求头。首次安装使用 `0x0` 合并镜像；同分区布局的后续升级只刷 **`0x10000` 应用分区**（`esp32_uac_call_poc.bin`），不整片擦除，即可保留 NVS Wi-Fi 设置、网关 URL 与 token。

## 6. 网关处理与诊断

- Gemini Live 默认 `gemini-3.8-live`（16 kHz 入 / 24 kHz 出）；OpenAI Realtime **GA** 默认 `gpt-realtime-2.1`、`marin`（24 kHz 双向），由网关流式重采样。
- OpenAI 使用medium eagerness `semantic_vad`，插话时显式 `response.cancel` 并 flush。
- 提供方连接及设置确认总计最多等待 15 秒，失败或取消会清理 socket；下行队列最多 30 秒，溢出丢弃新增音频。非法 JSON、非对象消息、错误类型及未知命令不会终止控制连接。
- 接听检测使用原始音频；`UplinkAGC` 对确认后的上行做噪声门及有限增益。AI 播放期间及发送后 700 ms 内冻结增益，并衰减原始 RMS 低于 550 的回声，较大语音原样通过；控制台提供模型/音色下拉、中文/英文语言锁定或自动语言、多端点切换、实时 Mac 双通道监听、文字提词及 DTMF。
- 结构化 JSONL 遥测、可选双路 16 kHz WAV 位于 `gateway/logs/`，`/api/metrics` 提供当前指标。**WAV 默认关闭**（`AUDIO_DEBUG_WAV=0`），仅排障时显式设置 `AUDIO_DEBUG_WAV=1` 启用，JSONL 仍写入。`AUDIO_USE_DISABLE_LOGS=1` 同时禁用 JSONL/WAV，供测试使用。退出时停止提供方、关闭 UDP、取消后台任务并完成 WAV 文件头。
- 在 `gateway/` 执行 `python analyze_call.py` 分析最新日志；也可指定 `python analyze_call.py logs/<call-file>.jsonl`。分析包括断连、发送失败、节拍队列、WAV 峰值/削波等；不能将 `tx_fail=0` 当作 UDP 零丢包证明。

## 7. 已完成的真实硬件验证

以下记录与未来验收步骤分开；CI 构建不代替真机测试。

| 平台 / 组合 | 已验证事实 |
|---|---|
| **Windows 11 + StickS3** | 免驱枚举；2 秒 `tone440` 录音 **64000/64000 B**。 |
| **macOS CoreAudio + StickS3** | 免驱枚举；2 秒 `tone440` 录音 **64000/64000 B、peak=8000、440 Hz**；全双工 **400 ms 回环：peak=9999/10000、660 Hz、0 dropouts**。 |
| **iOS USB-C iPhone + StickS3 `bridge48k`** | **蜂窝电话、微信语音**均已通过 **UDP 8766** 接通 **Gemini Live 与 OpenAI Realtime GA**；连续全双工通话记录 **165 秒、0 断连、0 `tx_fail`、0 削波**。该时长结果不代表每种组合都分别做过同样时长测试。 |
| **网关接听门控 / 下行节拍器** | 已在真实通话验证微信/蜂窝呼出铃声过滤、对方语音或铃声停止后 AI 自动开麦，响铃期间 Mac 监听可听；约 **650 ms** 目标提前量在已测通话中承受 **300–550 ms Mac Wi-Fi 停顿，无欠载卡顿**。无需固件改动；不是所有音频与网络条件下的保证。 |
| **Android USB-C** | **待真机验证**。 |

HID 自动挂断已实现 Consumer Play/Pause `0xCD` + Telephony Drop `0x26`，但大陆微信无 CallKit，iOS 蜂窝 HID 挂断仍待确认。Lightning iPhone 需 OTG/Camera Adapter，普通 USB-C 转 Lightning 充电线不能替代；未宣称 Lightning 通话已测。macOS 本地录放/回环结果也不等于 FaceTime 或全部桌面通话软件已测。

后续验收应按设备与软件分别记录：Android 枚举/录放/真实通话；iOS 蜂窝 HID 挂断；更多通话软件、锁屏与更长连续通话。所有测试均应在参与者知情同意下进行。
