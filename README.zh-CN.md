<div align="center">

# audio-use

**用 ESP32-S3 将 USB 耳麦音频接入实时语音 AI。**

M5Stack StickS3 作为免驱 **UAC 2.0 全双工耳麦 + HID** 插入手机或电脑，经 Wi-Fi 将通话音频交给 Python 网关，对接 **Gemini Live** 或 **OpenAI Realtime GA**。已测设备与剩余限制见下方矩阵。

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)

[English](README.md) · [简体中文](README.zh-CN.md) · [Windows 指南](docs/SETUP-WINDOWS.md) · [macOS 指南](docs/SETUP-MACOS.md) · [电脑微信/会议](docs/DESKTOP-WECHAT.md) · [协议与测试矩阵](docs/PROTOCOL.md)

</div>

## 工作方式

主机将板子识别为普通 USB 耳麦（`AudioUse Headset`，终端类型 `0x0402`），通过系统 USB 音频能力路由通话，无需手机 App 或越狱。兼容性取决于具体设备和通话软件；Android 尚未真机验证。

```text
手机 / 电脑（USB 音频主机）
        ⇅ USB-C：同步 UAC 2.0，PCM16 单声道，16 或 48 kHz + HID
M5Stack StickS3（ESP32-S3，ESP-IDF v5.4）
        ⇅ Wi-Fi：UDP 8766 — 20 ms、16 kHz PCM16 音频
        ⇅ WebSocket 8765 /ws/device — JSON 状态、flush、HID hook
Python 网关（macOS / Windows / Linux）
        ├── Gemini Live：gemini-3.8-live（16 kHz 入 / 24 kHz 出）
        ├── OpenAI Realtime GA：gpt-realtime-2.1（24 kHz 双向）
        ├── Web 控制台：模型/音色、语言、端点切换、监听
        └── 可选电脑虚拟声卡桥接：WebSocket 音频回退通路
```

硬件音频已从 TCP 通路迁移到**无连接 UDP**，消除 TCP 队头阻塞（HoL）及旧音频通路中观测到的断连。每帧 **648 B**：8 B 头（`AU` + type + flags + `seq_le`，32 位小端序号）加 **640 B PCM16**（16 kHz 下 320 样本，即 20 ms）。UDP 不重传丢包，也不保证送达。WebSocket 保留 JSON 控制，并为电脑虚拟声卡桥接提供音频回退格式。详见[协议](docs/PROTOCOL.md)。

## 网关能力

- **双实时提供方**：Gemini Live（`gemini-3.8-live`）和 OpenAI Realtime **GA**（`gpt-realtime-2.1`，默认音色 `marin`）。OpenAI 使用medium eagerness 的 `semantic_vad`，插话时显式发 `response.cancel`；打断会清空网关音频队列并向设备发 flush。
- **智能接听门控（无需修改固件）**：默认 `auto_smart` 过滤微信/蜂窝呼出铃声，检测到对方语音（至少 **400 ms 变化语音证据**，保留最多 **700 ms 连续音频预卷**，避免首句“喂？”被截断）或铃声停止后自动给 AI 开麦；等待期间 Mac 实时监听仍能听到铃声。另支持 `manual`（空格键 / 一键 📞 已接听、AI 开麦）、来电用 `auto_mic`、可选 `ai_speak_first` 开场提词，以及通话间通过 `arm_call` 重新等待接听。硬件麦克风关闭时禁止自动开麦；纯数字静音或断包不算接听。待机遇到 1008/不活动断连后进入休眠，接通时自动重连；观察到硬件活动后，明确的麦克风及扬声器均空闲心跳持续 4 秒会自动重新静音待机。语音触发接听时不注入主动开场提词。
- **音频处理**：16↔24 kHz 流式重采样、带噪声门与增益上限的 `UplinkAGC`，以及在 ESP32 **256 KB PSRAM 环形缓冲**中维持约 **650 ms 目标提前量**的 **20 ms 下行节拍器**，补帧间隔 **3 ms**。尾部不足一帧的音频在空闲 **60 ms** 后补零发出；插话时重复发送 UDP flush。网关下行队列最多保留 30 秒，溢出时丢弃新增音频。AI 播放期间及发送后 700 ms 内，回声保护冻结 AGC 增益，衰减原始 RMS 低于 550 的上行，较大语音原样通过。
- **Web 控制台**：模型/音色下拉选择、中文/英文语言锁定或自动语言、实时双边字幕、机主文字提词、浏览器麦克风试聊、多硬件/电脑桥接端点切换。
- **Mac 实时双通道通话监听**：在浏览器监听对方与 AI 两路音频；下行 `/ws/ui` 音频使用每客户端独立、有界、非阻塞队列，慢浏览器不会拖住 UDP 节拍器。建议戴耳机避免声学回授。
- **通话动作**：DTMF 合成（`press_dtmf`）与 HID 通话命令（`hang_up`）。命令已实现，但主机/软件能否真正挂断需逐项实测。
- **诊断**：结构化 JSONL 遥测、`/api/metrics`，以及 `gateway/analyze_call.py` 本地双路 WAV 分析。输出位于已忽略的 `gateway/logs/`；WAV 录制默认开启（`AUDIO_DEBUG_WAV=1`），设 `AUDIO_DEBUG_WAV=0` 可关闭。
- **零硬件电脑模式**：`gateway/desktop_audio_bridge.py` 通过 BlackHole / VB-Cable / VoiceMeeter 对接同一网关，见[电脑端指南](docs/DESKTOP-WECHAT.md)。

## 实机验证矩阵

以下是已报告的真实硬件结果，不代表全部系统、软件与 HID 操作均通过。165 秒是一次实测连续通话记录，不是所有网络条件下的保证。

| 平台 / 项目 | 已验证结果 / 剩余工作 |
|---|---|
| **Windows 11 + StickS3** | 免驱枚举；2 秒 `tone440` 录音 **64000/64000 B**。 |
| **macOS CoreAudio + StickS3** | 免驱枚举；2 秒 `tone440` 录音 **64000/64000 B、peak=8000、440 Hz**；全双工 **400 ms 回环：peak=9999/10000、660 Hz、0 dropouts**。这是本地音频测试，不代表所有 Mac 通话软件都已验证。 |
| **iOS USB-C iPhone + StickS3 `bridge48k`** | 已验证经 **UDP 8766**，使用 **Gemini Live 与 OpenAI Realtime GA** 完成端到端**蜂窝电话及微信语音**。连续全双工通话记录：**165 秒、0 断连、0 `tx_fail`、0 削波**。 |
| **网关接听门控 / 下行节拍器** | 已在真实通话验证铃声过滤与 AI 自动开麦；约 650 ms 缓冲在已测通话中承受 **300–550 ms Mac Wi-Fi 停顿，无欠载卡顿**。这是观测结果，不保证所有音频与网络条件均适用。 |
| **HID 自动挂断** | 已实现 Consumer Play/Pause **`0xCD`** + Telephony Drop **`0x26`**。大陆版微信缺少 CallKit，自动挂断未验证；**iOS 蜂窝电话 HID 挂断仍在验证中**。 |
| **Lightning iPhone** | 需要 **OTG/Camera Adapter（相机转接器）**，普通 USB-C 转 Lightning 充电线不能替代；此处不宣称 Lightning 通话已验证。 |
| **Android USB-C** | **仍待真机验证**，包括 USB 音频路由及通话控制。 |

CI 配置包含网关测试与下方五种固件构建；工作流配置本身不证明某次 GitHub Actions 已通过。硬件实测与 CI 检查分开记录。

## 固件变体

所有变体均为同步 UAC 2.0、PCM16 单声道 + HID，不设显式反馈端点。CI 使用 ESP-IDF v5.4，Artifact 名称为 `audio-use-sticks3-<variant>`。

| 变体 | USB 采样率 | 用途 |
|---|---|---|
| `bridge` | 16 kHz | Wi-Fi 网关桥接，内部原生 16 kHz。 |
| **`bridge48k`** | **48 kHz** | **推荐 iOS VoIP / 微信使用**。USB 48 kHz 与内部 16 kHz 之间进行相位连续 3:1 DSP（三样本均值抽取、线性插值）；网络音频始终为 16 kHz。 |
| `loopback` | 16 kHz | 离线 400 ms 全双工数字回环。 |
| `loopback48k` | 48 kHz | 离线回环，使用同一套 48↔16 kHz DSP。 |
| `tone440` | 16 kHz | 离线 440 Hz 间歇麦克风测试音及扬声器电平监控。 |

## 快速上手

### 1. 启动网关

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use/gateway
python3 -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env      # Windows PowerShell: Copy-Item .env.example .env
# 编辑 .env：填 GEMINI_API_KEY 和/或 OPENAI_API_KEY
python server.py
```

打开 `http://127.0.0.1:8765`，选择提供方、模型、音色、语言及端点，启动会话。可先用浏览器麦克风试聊验证 API。硬件模式需在网关局域网接口放行 **TCP 8765 和 UDP 8766**。UDP 端口由 `GATEWAY_PORT + 1` 决定，没有单独的端口环境变量。

### 2. 下载并刷写固件

从成功的 [GitHub Actions](https://github.com/chenshaorong0118/audio-use/actions) 构建下载并解压 Artifact。iPhone 通话选 `bridge48k`；离线 USB 测试选 `tone440` / `loopback`。长按 StickS3 侧面 PWR/Reset 键约 2 秒，绿灯闪烁后选择出现的串口。

首次安装：合并镜像刷到 **`0x0`**。

```bash
python -m pip install esptool
python -m esptool --chip esp32s3 --port <串口> write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin
```

后续同一分区布局的应用升级：仅将 Artifact 中的 **`esp32_uac_call_poc.bin` 刷到 `0x10000`**，保留 NVS 中的 Wi-Fi、网关 URL 与 token，不执行整片擦除。合并镜像用于首次安装，不作为保留 NVS 的升级步骤。

```bash
python -m esptool --chip esp32s3 --port <串口> write_flash 0x10000 esp32_uac_call_poc.bin
```

### 3. 网页配网，无需重编译

`bridge` / `bridge48k` 首次启动时连接 **`AudioUse-Setup`**，手动打开 **`http://192.168.4.1`**，填写 Wi-Fi、`ws://<网关局域网IP>:8765/ws/device` 及可选 token，保存到 NVS 后重启。STA 多次连接失败也会开启配网 AP；成功联网后切回 STA，仍可访问 **`http://<esp32-ip>/`** 修改设置。

`sdkconfig.defaults` 已设 **`CONFIG_HTTPD_MAX_REQ_HDR_LEN=2048`**，容纳现代 Safari/Chrome 请求头。无需将个人 Wi-Fi 凭据编入固件。

`GATEWAY_TOKEN` 仅检查 `/ws/device` WebSocket；**不认证 UDP 音频或 Web 控制台**。当前网关及配网页面应在可信局域网使用。

## 后续验证

- Android USB-C 枚举、双向音频路由及真实通话。
- iOS 蜂窝电话 HID 挂断，以及各通话软件的 HID 行为；大陆版微信无 CallKit 集成。
- 更多设备、通话软件与超出当前测量时长的网络稳定性测试。

## 使用与数据

遵守当地通话录音及 AI 告知要求，仅在参与者知情同意的通话中使用和测试。本地遥测可能包含字幕及录音。不要提交 `.env`、个人 Wi-Fi 设置、日志、WAV 或本地启动/测试脚本。
