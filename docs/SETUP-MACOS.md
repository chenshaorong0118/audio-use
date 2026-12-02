# macOS 安装、刷机与通话诊断

本指南覆盖 Mac 网关、零硬件桌面通话、StickS3 刷机/网页配网，以及接 iPhone 通话。桌面已验证 **AudioUse Virtual Mic / Sink 零回声路由（微信 4.x / macOS Phone）**；StickS3 已验证 **CoreAudio 免驱枚举、2 秒 tone440 录音（64000/64000 B、peak=8000、440 Hz）及 400 ms 全双工回环（peak=9999/10000、660 Hz、0 dropouts）**；不代表所有 Mac 通话软件或 Mac 型号均已验证。

## 0. 零硬件桌面通话（推荐 AudioUse Virtual Audio）

macOS 14.2+ / Python 3.11+ 在已激活的虚拟环境、仓库根目录安装 `pip install -e ".[macos]"`（原模块化 `.[gateway,mcp,desktop,macos-capture]` 仍可用）。完整环境配置与平台交接见 [PROJECT-STATUS.md](PROJECT-STATUS.md)，客户端接入见 [MCP-SETUP.md](MCP-SETUP.md)。虚拟声卡需 Xcode command line tools：

```bash
cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh
```

该命令构建 universal **arm64+x86_64 CoreAudio HAL** 插件 `AudioUseVirtualAudio.driver`，安装至 `/Library/Audio/Plug-Ins/HAL/`。插件通过无锁环形缓冲连接两台独立的 **USB transport** 设备：

| 设备 | 格式 | 用途 |
|---|---|---|
| **AudioUse Virtual Mic** | 仅输入，1ch / 48 kHz | 在微信 4.x / Phone / 会议 App 内选择为麦克风。 |
| **AudioUse Virtual Sink** | 仅输出，2ch / 48 kHz | CLI `--playback-device "AudioUse Virtual Sink"`；MCP `audio_desktop_start` 的 `playback_device`。 |

安装会通过兼容 SIP 的 **`sudo killall coreaudiod`** 重启音频服务；先结束通话，完成后重新打开通话 App。回到仓库根目录，按 [快速指南](QUICKSTART-DESKTOP-AGENT.md) 配置 API key 并运行 `python gateway/server.py`，再在另一个已激活同一虚拟环境的终端运行：

```bash
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid <PID> --playback-device "AudioUse Virtual Sink" --json
```

doctor 的 `desktop.virtual_devices` 会以 `driver: "audiouse"`、`direction: "input"` / `"output"` 标识 Mic / Sink；两者齐全时给出对应 `routing_hint`。无路由时 doctor 仍可能建议 BlackHole。**BlackHole 2ch**（`brew install --cask blackhole-2ch`）只作为接受虚拟设备的 App 的旧版/替代方案。

微信 4.x 与 macOS 接力 Phone 会过滤 BlackHole 2ch（Transport: Virtual）等虚拟/双向设备及 Aggregate Device（Transport: Unknown），静默退回内建麦克风而产生回声。**AudioUse Virtual Mic** 可通过其原生选麦过滤：App 内显式选它，扬声器保持正常输出，对方声音走 `catap` 单进程抓音，仅 AI 声音送入 Sink。这样不改 Mac 默认扬声器/麦克风，无需 Multi-Output，并消除声学回声路径；驱动本身不做声学回声消除。

Phone / iPhone 接力电话用 `--preset phone` 查找 **`avconferenced`**；App 内选 **AudioUse Virtual Mic**（可用时在 FaceTime → Video → Microphone），通话时将橙色 Microphone Mode 设为 **Standard**，避免 Voice Isolation 抑制 AI 语音。

Audio Use 通过 CLI/MCP 负责实时抓音、AI 语音注入、实时字幕及通话中途 **Whisper Nudge**。有反自动化风控的 App（尤其微信）应由用户手动点击拨号/接听/挂断，不要自动化点击微信 UI；停止 AI 会话不会挂断 App 通话。完整步骤见 [桌面通话指南](QUICKSTART-DESKTOP-AGENT.md)，驱动细节见 [drivers/macos-virtual-mic/](../drivers/macos-virtual-mic/)。

## 1. 安装并启动网关

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use/gateway
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
open -e .env
```

填写至少一个 API key。示例配置与网关默认一致：Gemini Live `gemini-3.8-live` / `Puck`；OpenAI Realtime **GA** `gpt-realtime-2.1` / `marin`。OpenAI 使用medium eagerness 的 `semantic_vad`，插话时发送 `response.cancel`。控制台可通过模型/音色下拉修改会话设置，并选择中文/英文语言锁定或自动语言。

```bash
python -m unittest discover -s tests -v
python server.py
```

打开 **`http://127.0.0.1:8765`**，选择提供方、模型、音色、语言和音频端点，启动会话。可先点浏览器麦克风试聊检查 API、字幕及插话。

Mac 网关与板子应在可互通的局域网，查看网关 Wi-Fi IP：

```bash
ipconfig getifaddr en0
```

实际网卡不一定是 `en0`，也可查看系统设置中的网络详情。允许 Python 接收传入网络连接，并确认防火墙/路由器放行 **TCP 8765（HTTP/WebSocket）和 UDP 8766（硬件音频）**。UDP 使用 `GATEWAY_PORT + 1`；修改端口时，固件配网页面的 WebSocket URL 也需同步修改。不要给板子填写 `127.0.0.1`。

`GATEWAY_TOKEN` 只认证 `/ws/device`，不保护 UDP 或控制台。当前网关与配网页面应在可信局域网运行。

## 2. 选择 CI 固件

从成功的 [GitHub Actions 构建](https://github.com/chenshaorong0118/audio-use/actions) 下载并解压 `audio-use-sticks3-<variant>`：

| 变体 | USB | 用途 |
|---|---|---|
| `bridge` | 16 kHz | Wi-Fi 网关，内部原生 16 kHz。 |
| **`bridge48k`** | **48 kHz** | **推荐 iOS VoIP / 微信**；相位连续 3:1 DSP 接内部 16 kHz。 |
| `loopback` | 16 kHz | 离线 400 ms 数字回环。 |
| `loopback48k` | 48 kHz | 离线回环，包含 48↔16 kHz DSP。 |
| `tone440` | 16 kHz | 离线 440 Hz 间歇麦克风音与扬声器电平监控。 |

所有变体为同步 UAC 2.0、16 位单声道 + HID，无显式反馈端点；CI 使用 ESP-IDF v5.4。48 kHz 模式在 USB 回调之间保留 DSP 相位，三样本均值抽取与线性插值转换；**Wi-Fi 音频仍是 20 ms、16 kHz PCM16**。

## 3. 刷写 StickS3

在 gateway 虚拟环境中安装 esptool：

```bash
python -m pip install esptool
```

用数据线连接 Mac，长按 StickS3 侧面 PWR/Reset 约 2 秒，绿灯闪烁后松开，查看下载模式串口：

```bash
ls /dev/cu.usbmodem*
```

UAC 运行时 USB 被声卡占用，不会出现普通串口。下列命令替换实际串口和固件路径；首次安装使用合并镜像 **`0x0`**：

```bash
python -m esptool --chip esp32s3 --port /dev/cu.usbmodemXXXX write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin
```

刷完拔线，必要时双击侧面 PWR 彻底断电，再重新连接。

**后续升级并保留 Wi-Fi：**同一分区布局下，仅刷 Artifact 中的应用镜像 **`esp32_uac_call_poc.bin` 到 `0x10000`**，不执行整片擦除，即保留 NVS Wi-Fi、网关 URL 和 token。不要把合并镜像当成应用镜像刷到 `0x10000`。

```bash
python -m esptool --chip esp32s3 --port /dev/cu.usbmodemXXXX write_flash 0x10000 esp32_uac_call_poc.bin
```

## 4. SoftAP + NVS 网页配网

`bridge` / `bridge48k` 没有 Wi-Fi 设置时：

1. 在 Mac 或手机连接 **`AudioUse-Setup`**。
2. 手动打开 **`http://192.168.4.1`**；不依赖系统自动弹出配网页面。
3. 填入 Wi-Fi SSID/密码、**`ws://<Mac局域网IP>:8765/ws/device`** 及可选网关 token。
4. 保存到 NVS 后自动重启；让 Mac 回到与板子互通的网络，在控制台确认端点状态。

STA 多次联网失败会开启配网 AP；联网成功后关闭 AP 以减少 AP/STA 信道争用。STA 模式仍可在 **`http://<esp32-ip>/`** 修改设置，IP 可从控制台设备心跳或路由器查看。

`sdkconfig.defaults` 已设 **`CONFIG_HTTPD_MAX_REQ_HDR_LEN=2048`**，适配现代 Safari/Chrome 请求头。个人 Wi-Fi 设置无需编入固件；不要提交 NVS 导出或含个人凭据的构建产物。

## 5. 在 Mac 检查 USB 音频

```bash
system_profiler SPUSBDataType
```

在系统设置 → 声音、音频 MIDI 设置中确认 **`AudioUse Headset`** 输入/输出。`tone440` 下可用 QuickTime 新建音频录制并选择该输入，检查间歇 440 Hz 音。回环测试刷 `loopback` / `loopback48k`，将播放和录音都路由至板子，检查延迟后的回录；使用耳机避免声学回授。

已报告的 CoreAudio 结果：

| 检查 | 实测 |
|---|---|
| 免驱枚举 | 已通过。 |
| 2 秒 `tone440` 录音 | **64000/64000 B，peak=8000，440 Hz**。 |
| 400 ms 全双工 loopback | **peak=9999/10000，660 Hz，0 dropouts**。 |

QuickTime 录音适合人工听检；上述定量 PCM 结果不能仅从 QuickTime 文件大小推导。枚举失败时可在插拔时观察系统日志：

```bash
log stream --predicate 'subsystem == "com.apple.driver.AppleUSBAudio" OR process == "coreaudiod"' --info
```

## 6. 接 iPhone 实时通话

将已配网的 **`bridge48k`** StickS3 接到 USB-C iPhone，在 Mac 控制台选择硬件端点与提供方并启动会话，按通话界面确认音频路由。硬件音频经 **UDP 8766**，每包 8 B `AU`/type/flags/seq_le 头 + 640 B PCM16；WebSocket 8765 只承担硬件 JSON 状态、flush、HID hook 控制。UDP 避免旧 TCP 音频通路的 HoL 阻塞，但不保证包送达。电脑虚拟声卡桥接仍使用 WebSocket 音频回退格式。

**已验证：**USB-C iPhone + StickS3 `bridge48k`，Gemini Live 与 OpenAI Realtime GA，蜂窝电话及微信语音端到端通话；连续全双工通话记录 **165 秒、0 断连、0 `tx_fail`、0 削波**。该记录不代表每种组合都分别跑过 165 秒，也不是所有网络的稳定性保证。

**HID 限制：**自动挂断已实现 Consumer Play/Pause **`0xCD`** + Telephony Drop **`0x26`**，但大陆版微信缺少 CallKit，自动挂断未验证；**iOS 蜂窝电话 HID 挂断仍在验证中**。Lightning iPhone 需 **OTG/Camera Adapter**，普通 USB-C 转 Lightning 充电线不能替代；Lightning 通话及 Android USB-C 真机结果尚未验证。

## 7. 监听、遥测与本地分析

控制台支持实时 Mac 双通道监听（对方 / AI），可在同一页面切换硬件或电脑桥接端点。网关提供 `UplinkAGC`、语言锁定，以及基于单调时钟的 20 ms 下行节拍器（初始短暂预填抖动缓冲）。

结构化 JSONL 与可选双路 16 kHz WAV 输出至已忽略的 `gateway/logs/`。**WAV 默认关闭**；仅排障时在 `.env` 设置 `AUDIO_DEBUG_WAV=1` 后重启启用，JSONL 遥测仍保留。`AUDIO_USE_DISABLE_LOGS=1` 同时禁用 JSONL 和 WAV 文件。仅在参与者知情同意下录制，并在本地管理可能含通话内容的文件。

从 `gateway/` 分析：

```bash
python analyze_call.py
# 或指定日志文件：python analyze_call.py logs/<call-file>.jsonl
```

`/api/metrics` 提供当前指标；分析器汇总断连、`tx_fail`、节拍队列和 WAV 峰值/削波。`tx_fail=0` 不等于证明 UDP 零丢包。实现与完整验收矩阵见 [PROTOCOL.md](PROTOCOL.md)；零硬件 Mac 虚拟声卡接法见 [DESKTOP-WECHAT.md](DESKTOP-WECHAT.md)。

## 8. 可选：本地 ESP-IDF 构建

预编译桥接固件可通过网页配网，通常不需要本地编译。修改固件时使用 ESP-IDF v5.4，在仓库根目录执行：

```bash
source ~/esp/esp-idf/export.sh
cd /path/to/audio-use
idf.py set-target esp32s3
idf.py menuconfig
idf.py build
```

菜单当前名为 `CallStick UAC AI Bridge (StickS3)`；保留 Wi-Fi 凭据为空并使用门户配网。构建 `bridge48k` 时使用 `CONFIG_UAC_SAMPLE_RATE=48000`；具体模式覆盖见 `.github/workflows/build.yml`。本地 `build/esp32_uac_call_poc.bin` 也可按上面的 `0x10000` 应用升级步骤刷入。

不要提交 `sdkconfig`、`.env`、日志/WAV 或本地启动/测试脚本。仓库 CI 配置五种固件构建与网关测试；构建通过不代替真实硬件验证。
