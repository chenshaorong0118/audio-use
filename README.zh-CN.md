<div align="center">

# esp32-live-call-agent（CallStick）

**一颗 \$5–\$25 的 ESP32-S3，给任意设备装上硬件级 *Audio Use*。**

将 **ESP32-S3（M5Stack StickS3 / XIAO ESP32S3）** 变成一副免驱 **USB-C 全双工耳麦（UAC 2.0 + HID 线控）**，让实时语音大模型（**Gemini Live API** / **OpenAI Realtime API**）直接跨 **iOS / Android / macOS / Windows** 完成听、说、打断、按 DTMF 语音菜单与挂断——手机零 App、免越狱、不依赖辅助功能。

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/esp32-live-call-agent/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/esp32-live-call-agent/actions/workflows/build.yml)
![Target](https://img.shields.io/badge/Hardware-ESP32--S3%20%2F%20StickS3-blue)
![Protocol](https://img.shields.io/badge/USB-UAC%202.0%20Sync%20%2B%20HID%20Telephony-green)
![AI](https://img.shields.io/badge/Voice%20AI-Gemini%20Live%20%7C%20OpenAI%20Realtime-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [Windows 指南](docs/SETUP-WINDOWS.md) · [macOS 指南](docs/SETUP-MACOS.md) · [电脑微信/会议接管](docs/DESKTOP-WECHAT.md) · [协议与测试矩阵](docs/PROTOCOL.md)

</div>

---

## 为什么做 *Audio Use*？

今天大家都在谈 **Computer Use**、**Browser Use**、**Phone Use**——核心都是看屏幕、点按钮。  
但现实世界里大量高频事务只发生在**实时声音通道**里：接快递/外卖电话、打客服过语音菜单、医院/餐厅预约、微信语音和线上会议。

纯软件路线在这里处处碰壁：
- 手机系统严格沙盒隔离通话音频，第三方 App 无法直接读取或注入蜂窝电话、微信、FaceTime 的实时语音；
- 用 Live Captions + Live Speech 曲线拼接，每轮要等 5–10 秒，口音易错，强制播报转写提示，且 FaceTime 直接禁捕；
- 走传统 SIP 语音网关要另买号码，根本接管不了你自己的微信、FaceTime 或个人手机号。

**我们的思路极其朴素：插一根标准 USB-C 有线耳麦。**  
对 iOS、Android、macOS、Windows 来说，它就是一副最普通的免驱耳麦（`0x0402`）带线控挂断键（`HID Telephony 0x0B`）。而在 USB-C 插头背后，ESP32-S3 把 20 ms 双向语音流经 Wi-Fi 交给轻量网关，无缝对接 Gemini Live 或 OpenAI Realtime。

> **务实说明**：这是一个正在实测推进的硬核开源原型，不是画大饼的 PPT。下方[实机验证进度表](#实机验证进度)如实区分了“已真机验证”与“待逐台实测”的内容。

---

## 为什么是 *Audio Use*（而不只是麦克风桥接器）

| 能力原语 | 当前实现方式 |
|---|---|
| **四平台统一免驱音频** | 自定义 TinyUSB **UAC 2.0 Synchronous** 描述符（16 kHz / 16-bit 单声道，`0x0402` Headset 终端），**彻底移除 Explicit Feedback 端点**，避开 Windows（16.16）与 Apple（10.14）反馈格式分裂，一份固件通吃 Win / Mac / iOS / Android。 |
| **真·实时打断（Barge-in）** | 对方插话时网关瞬间下发 `{"type":"flush"}`，ESP32-S3 立刻清空本地播放环形缓冲，避免 AI 继续抢话。 |
| **通过声音执行动作（`press_dtmf`）** | 内置标准 ITU-T Q.23 双音多频音频合成器；遇到客服“转人工请按 0”，AI 直接调用 `press_dtmf("0")` 把按键音灌入电话上行，**完全不用碰手机屏幕**。 |
| **硬件线控挂断（`hang_up`）** | 标准 USB **HID Telephony（`Usage Page 0x0B`）** 提供 Hook Switch（`0x20`）和 Phone Mute（`0x2F`），支持 AI 对话结束自动挂断或网页一键静音。 |
| **双 Live 模型无缝切换** | 轻量 Python FastAPI 网关内置 **Gemini Live API**（`gemini-3.8-live`）与 **OpenAI Realtime API**（`gpt-realtime-2.1` / `2.1-mini`）适配器，自动完成 16k↔24k 连续重采样、实时双边字幕和通话中“机主文字提词”。 |
| **同时支持零硬件电脑端模式** | 接管电脑版微信语音 / 腾讯会议 / Zoom 时，既可以直接插 StickS3 免装驱动，也可以用 `gateway/desktop_audio_bridge.py` + 虚拟声卡（VB-Cable / VoiceMeeter / BlackHole）零硬件运行。 |

---

## 系统架构

```text
[iOS / Android / macOS / Windows]   (免驱插上即用 · 电话 / 微信 / FaceTime / 腾讯会议 / Zoom)
        │  ▲  USB-C: Synchronous UAC 2.0 Headset (0x0402, 16kHz Mono) + HID Telephony (0x0B)
        ▼  │
[ESP32-S3 固件 (M5Stack StickS3 · 纯 ESP-IDF v5.4)]
        │  ▲  Wi-Fi STA <-> WebSocket (20ms PCM16 二进制帧 + flush / hook JSON)
        ▼  │
[CallStick Python 网关 (Windows / macOS / Linux)]
  ├── Web 控制台（切模型 / 改通话任务 / 实时字幕 / 文字提词 / DTMF / 浏览器试聊）
  ├── GeminiLiveProvider     (16k 入 / 24k 出, sessionResumption, interrupted, 工具调用)
  ├── OpenAIRealtimeProvider (24k 入 / 24k 出, semantic_vad, 打断清空, 工具调用)
  └── 可选 desktop_audio_bridge.py（电脑端虚拟声卡零硬件直连微信/会议）
```

---

## 实机验证进度

严格区分**已实测事实**与**待真机验收项**：

| 验证项 | 状态 | 实测证据 / 备注 |
|---|---|---|
| **ESP-IDF v5.4 云端 CI 编译**（`bridge`/`loopback`/`tone440`） | ✅ 已验证 | GitHub Actions 4/4 全绿，每次推送自动产出可直接刷写的合并 `.bin` |
| **网关 DSP（16k↔24k 重采样与 DTMF 合成）** | ✅ 已验证 | `gateway/tests/test_audio_dsp.py` CI 单元测试通过 |
| **Windows 11 + M5Stack StickS3 免驱枚举** | ✅ 已验证 | 自动识别为 `耳机 (CallStick Audio)` 播放+录音双端点及 `HID-compliant headset`，`ConfigManagerErrorCode = 0`（零黄标） |
| **Windows 11 + StickS3 真实录音（`tone440`）** | ✅ 已验证 | WinMM 实录 2 秒：`64000 / 64000 bytes` 零丢包，`peak = 7961`（理论 8000），`active_ratio = 38.8%`（理论 40%） |
| **macOS**（免驱识别 + FaceTime / 微信回环） | ⏳ 待真机实测 | 同份 Synchronous UAC 2.0 固件，步骤见 [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md) |
| **iOS USB-C**（语音备忘录 / 蜂窝电话 / 微信 / FaceTime） | ⏳ 待真机实测 | 需逐项核对双向路由与息屏稳定性 |
| **Android USB-C**（录音机 / 蜂窝电话 / 微信） | ⏳ 待真机实测 | 验收矩阵见 [docs/PROTOCOL.md](docs/PROTOCOL.md) |
| **端到端 AI 通话**（`bridge` + Gemini/OpenAI Live） | ⏳ 待真机实测 | 浏览器试聊模式现已可用，下一步接 StickS3 实战 |

---

## 10 分钟快速上手

### 1. 零硬件先跑通网关与双 Live API

```bash
git clone https://github.com/chenshaorong0118/esp32-live-call-agent.git
cd esp32-live-call-agent/gateway
python -m venv .venv
# Windows: .\.venv\Scripts\Activate.ps1   |   macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填入 GEMINI_API_KEY 和/或 OPENAI_API_KEY
python server.py
```

浏览器打开 `http://127.0.0.1:8765`，选 **Gemini Live** 或 **OpenAI Realtime**，点 **启动 AI 通话会话** → **浏览器麦克风试聊**，不碰硬件就能先把双家 Live API、插话打断、文字提词和 DTMF 调通。

### 2. 给 M5Stack StickS3 刷入现成固件（无需本地装 ESP-IDF）

从 [GitHub Actions](https://github.com/chenshaorong0118/esp32-live-call-agent/actions) 下载 `callstick-sticks3-tone440-merged.bin` 或 `callstick-sticks3-loopback-merged.bin`，长按 StickS3 侧面 PWR/Reset 键约 2 秒（绿灯闪进入下载模式），从 `0x0` 一键刷入：

```bash
esptool.py --chip esp32s3 --port <串口> write_flash 0x0 callstick-sticks3-tone440-merged.bin
```

详细文档：
- **Windows 端完整手册**：[docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md)
- **macOS 端完整手册**：[docs/SETUP-MACOS.md](docs/SETUP-MACOS.md)
- **电脑端接管微信语音 / 腾讯会议 / Zoom**：[docs/DESKTOP-WECHAT.md](docs/DESKTOP-WECHAT.md)
- **通信协议与四平台测试矩阵**：[docs/PROTOCOL.md](docs/PROTOCOL.md)

---

## 路线图

- [x] StickS3 四平台 Synchronous UAC 2.0（`0x0402`）+ HID Telephony（`0x0B`）固件
- [x] 统一 Python 网关（Gemini Live + OpenAI Realtime + DTMF + Web 控制台）
- [x] Windows 11 真机免驱枚举与 16 kHz 零丢包录音验证
- [x] 电脑端零硬件虚拟声卡桥接（`desktop_audio_bridge.py`）
- [ ] 完成 iOS（蜂窝/微信/FaceTime）、Android、macOS 真机双向路由矩阵实测
- [ ] 软 AP 网页配网（NVS 保存家里 Wi-Fi + 手机热点，免重编换网）
- [ ] 可选 IMA-ADPCM / Opus 压缩适配弱网手机热点
- [ ] StickS3 屏幕实时状态显示 + 实体键一键静音/真人接管

---

## 合规提示

请遵守所在地区的通话录音与 AI 语音告知法规，仅在双方知情同意的通话中使用与测试。
