<div align="center">

# audio-use

**一颗 \$5–\$25 的 ESP32-S3，给任意设备装上硬件级 *Audio Use*。**

将 **ESP32-S3（M5Stack StickS3）** 变成免驱 **USB-C 全双工耳麦（UAC 2.0 + HID）**，或搭配内置的**电脑虚拟声卡桥**，让实时语音大模型（**Gemini Live** / **OpenAI Realtime GA**）跨 **iOS / macOS / Windows / Android** 直接听、说、打断、按 DTMF 过客服菜单并接管真实通话——手机零 App、免越狱、不依赖辅助功能。

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Hardware](https://img.shields.io/badge/Hardware-ESP32--S3%20%2F%20StickS3-blue)
![Verified](https://img.shields.io/badge/Verified-iOS%20%7C%20macOS%20%7C%20Windows-brightgreen)
![AI](https://img.shields.io/badge/Voice%20AI-Gemini%20Live%20%7C%20OpenAI%20Realtime%20GA-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [Windows 指南](docs/SETUP-WINDOWS.md) · [macOS 指南](docs/SETUP-MACOS.md) · [电脑微信/会议接管](docs/DESKTOP-WECHAT.md) · [协议规范](docs/PROTOCOL.md) · [音频调优手册](docs/TUNING.md)

</div>

---

## 实机演示（真机 iPhone 微信语音全双工通话）

<div align="center">

<a href="https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4">
  <img src="docs/assets/demo-iphone-wechat-cover.jpg" width="320" alt="真机 iPhone 微信语音 + M5Stack StickS3 USB-C + Audio Use 网关实机演示">
</a>

<br>

**▶ [点击观看完整实机演示（720p · 91 秒 · 含原声与字幕）](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4)** · [极速加载版（8.3 MB）](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo-web.mp4)

<sub>原生态无越狱 USB-C iPhone + M5Stack StickS3（<code>bridge48k</code>）+ Audio Use 控制台真机实录：全程实时全双工对话、自然插话打断与同步字幕流（头像与隐私位置已打码）。</sub>

</div>

---

## 为什么做 *Audio Use*？

今天大家都在做 **Computer Use**、**Browser Use**、**Phone Use**——核心都是看屏幕、点按钮。但现实里大量高频事务只发生在**实时声音通道**中：蜂窝电话、微信语音、接外卖/快递、客服语音菜单（IVR）和线上会议。

纯软件方案在手机上处处受限（系统音频沙盒隔离、Live Captions 延迟高且强播报、SIP 号码无法接管个人微信/手机号）。

**`audio-use` 选择最朴素也最通用的物理层方案：标准 USB-C 有线耳麦（`AudioUse Headset`，终端 `0x0402`）。**插上 ESP32-S3——或在电脑端挂上虚拟声卡——任何实时语音大模型都能立刻获得一条干净、低延迟、全双工的声音总线。

> **与 Phone Use（`esp32-iphone-agent`）的关系**：`audio-use` 是完全独立的**耳朵 + 嘴巴（声音层）**基础设施，与点屏幕的 Phone Use 彻底解耦。既可单独用来接打电话和开会，也可作为积木被上层 Agent 组合调用。

---

## 系统架构

一套极简 Python 网关，两种可互换音频端点（硬件 USB-C 耳麦 & 软件桌面虚拟声卡），原生对接双家 Live API：

```text
[手机 / 电脑 (USB 音频宿主)]          (iOS · macOS · Windows · Android)
        │  ▲  USB-C: Synchronous UAC 2.0 (16k / 48k 单声道) + HID 线控
        ▼  │
[端点 1: M5Stack StickS3 (ESP32-S3, ESP-IDF v5.4)]
        │  ▲  Wi-Fi: UDP 8766 (20ms 16kHz PCM16) + WS 8765 (控制 / flush / HID)
        ▼  │
[Audio Use Python 网关 (gateway/)]  ◄── [端点 2: desktop_audio_bridge.py (BlackHole / VB-Cable)]
  ├── 模型引擎 : Gemini Live (gemini-3.8-live) | OpenAI Realtime GA (gpt-realtime-2.1)
  ├── 音频核心 : 16↔24k 连续重采样 · 抗抖动下行稳流 · 回声门控 · DTMF 音频合成
  ├── 通话门控 : 可选外呼彩铃过滤与对方开口自动解除静音（支持手动空格键覆盖）
  └── Web 控台 : 切模型/音色/语言 · 实时字幕 · 机主文字提词 · 双声道实时监听
```

底层 UDP 协议帧、650 ms 抖动缓冲、外呼 Answer Gate 阈值与回声抑制细节均沉淀在 [docs/TUNING.md](docs/TUNING.md) 和 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

---

## 实机验证进度

严格区分**已真机跑通的实测结果**与**待验证项**：

| 平台 / 目标 | 状态 | 实测证据 / 备注 |
|---|---|---|
| **iOS USB-C iPhone + StickS3 (`bridge48k`)** | ✅ 已实测通关 | 端到端跑通**蜂窝电话 & 微信语音**（Gemini Live 与 OpenAI Realtime GA，UDP 8766）。实录连续全双工通话：**165 秒，0 断线，0 `tx_fail`，0 削波**。 |
| **macOS CoreAudio + StickS3** | ✅ 已实测通关 | 免驱识别；2 s `tone440` 实录 **64000/64000 B（440 Hz，peak 8000）**；全双工 400 ms 回环 **0 丢帧**。 |
| **Windows 11 + StickS3** | ✅ 已实测通关 | 免驱识别播放 + 录音 + `HID-compliant headset`（错误码 `0`）；2 s `tone440` 实录 **64000/64000 B**。 |
| **电脑端零硬件虚拟声卡桥** | ✅ 已实现 | `gateway/desktop_audio_bridge.py` 支持 BlackHole / VB-Cable / VoiceMeeter 接电脑微信与会议。 |
| **USB HID 自动挂断** | ⚠️ 部分完成 | 已实现 Consumer Play/Pause（`0xCD`）+ Telephony Drop（`0x26`）；国行微信无 CallKit，iOS 蜂窝 HID 挂断仍在核验。 |
| **Android USB-C / Lightning iPhone** | ⏳ 待真机实测 | Android 路由待实测；Lightning 机型需 OTG/相机转接头。 |

---

## 快速上手

### 1. 启动网关（零硬件先测双家 Live API）

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use/gateway
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env        # 填入 GEMINI_API_KEY 和/或 OPENAI_API_KEY
python server.py
```

浏览器打开 `http://127.0.0.1:8765`，选 **Gemini Live** 或 **OpenAI Realtime**，点 **浏览器麦克风试聊** 即可先验语音与打断。接入硬件板子时，请放行局域网入站 **TCP 8765 + UDP 8766**。

### 2. 给 StickS3 刷入 CI 预编译固件（无需本地装 ESP-IDF）

从 [GitHub Actions](https://github.com/chenshaorong0118/audio-use/actions) 下载固件包（iPhone 通话推荐 **`audio-use-sticks3-bridge48k`**；离线测试选 `tone440` / `loopback48k`）。长按 StickS3 侧键约 2 秒（绿灯闪进下载模式）后刷入：

```bash
# 首次刷机（0x0 全量合并镜像）：
python -m pip install esptool
python -m esptool --chip esp32s3 --port <串口> write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin

# 后续仅升级 App（保留 NVS 里的 Wi-Fi 与网关地址）：
python -m esptool --chip esp32s3 --port <串口> write_flash 0x10000 esp32_uac_call_poc.bin
```

### 3. SoftAP 网页配网（无需重新编译）

连接板子发出的 **`AudioUse-Setup`** 热点并打开 **`http://192.168.4.1`**，填写 Wi-Fi 与 `ws://<网关局域网IP>:8765/ws/device`，保存入 NVS 重启即自动连回网关。

---

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md) | Windows 启动网关、防火墙放行、StickS3 刷机 |
| [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md) | macOS 启动网关、CoreAudio 排障、StickS3 刷机 |
| [docs/DESKTOP-WECHAT.md](docs/DESKTOP-WECHAT.md) | 电脑版微信语音 / 腾讯会议 / Zoom 接入（物理板子 & 虚拟声卡双方案） |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | UDP 8766 / WebSocket 8765 协议帧格式与四平台验收矩阵 |
| [docs/TUNING.md](docs/TUNING.md) | 48kHz DSP、650ms 下行稳流、彩铃门控、回声抑制与 WAV 诊断开关 |

---

## 隐私与合规提示

- 本地通话 WAV 录音（`AUDIO_DEBUG_WAV`）**默认关闭（`0`）**，仅排障时在 `.env` 显式设为 `1`（保存在已忽略的 `gateway/logs/`）。
- `GATEWAY_TOKEN` 仅校验 `/ws/device` WebSocket，不加密 UDP 或网页控制台，请在可信局域网内运行。
- 请遵守当地通话录音与 AI 语音告知法规，仅在双方知情同意的通话中使用与测试。
