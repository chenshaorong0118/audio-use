# CallStick — 跨四平台免驱 USB-C AI 通话声卡（M5Stack StickS3 / ESP32-S3）

将一颗 **M5Stack StickS3（ESP32-S3）** 模拟为免驱 **USB-C 全双工 UAC 2.0 同步耳麦（Headset `0x0402`）+ USB HID 线控（`0x0B` 接听/挂断/静音）**，直插 **iOS / Android / macOS / Windows**，无需安装手机 App 或开启辅助功能，即可用 **Google Gemini Live API** 或 **OpenAI Realtime API** 实时接管蜂窝电话、微信语音、FaceTime、腾讯会议、Zoom 等任意通话。

## 核心特点

- **四平台统一免驱**：采用 **UAC 2.0 Synchronous（无 Explicit Feedback 端点）** + `0x0402` Headset 终端类型，彻底绕开 Windows `usbaudio2.sys`（16.16）与 Apple（10.14）显式反馈格式冲突，**一份固件通吃 Windows / macOS / iOS / Android**。
- **双 Live API 无缝切换**：内置轻量 Python 网关（`gateway/`），支持 **Gemini Live API**（`gemini-3.8-live`）与 **OpenAI Realtime API**（`gpt-realtime-2.1-mini` / `2.1`），自动完成 16 kHz ↔ 24 kHz 连续重采样、打断清空队列（Barge-in）、实时双边字幕和通话中文字提词。
- **语音过客服菜单 + 自动挂断**：支持 AI 通过 Tool Calling 调用 `press_dtmf`（数字合成标准双音多频按键音注入上行 Mic，自动走完 IVR 语音菜单）和 `hang_up`（触发 USB HID Telephony Hook Switch 挂断）。
- **零硬件先调通 API**：Web 控制台自带**浏览器麦克风试聊模式**，在 Windows 或 macOS 上还没刷板子就能先验证两家 Live API 与提示词。
- **多平台云端自动编译**：GitHub Actions CI 自动编译并打包 3 套 StickS3 可直接刷写的单文件固件（`bridge` / `loopback` / `tone440`），Win/Mac 本地零 ESP-IDF 环境也能直接刷机测试。

## 系统架构

```text
[iOS / Android / macOS / Windows]  (免驱插上即用，支持任意电话/会议软件)
        │  ▲  USB-C: Synchronous UAC 2.0 Headset (16kHz Mono) + HID Telephony (0x0B)
        ▼  │
[M5Stack StickS3 (ESP32-S3 · 纯 ESP-IDF)]
        │  ▲  Wi-Fi STA <-> WebSocket (20ms 16kHz PCM16 二进制帧 + flush/hook JSON)
        ▼  │
[CallStick Python 网关 (可运行在 Windows / macOS / Linux VPS)]
  ├── Web 控制台 (选模型 / 改提示词 / 实时字幕 / 文字提词 / DTMF / 浏览器试聊)
  ├── GeminiLiveProvider   (16k in / 24k out, sessionResumption, interrupted)
  └── OpenAIRealtimeProvider (24k in/out, semantic_vad, barge-in flush)
```

## 仓库目录

| 路径 | 说明 |
|---|---|
| `main/` | StickS3 / ESP32-S3 纯 ESP-IDF 固件（自定义四平台 USB 描述符、HID Telephony、Wi-Fi WebSocket 桥） |
| `gateway/` | 跨平台 Python FastAPI 中继网关、双 Live API 适配器、DSP 重采样/DTMF 与单文件 Web 控制台 |
| `docs/SETUP-WINDOWS.md` | **Windows 端完整干活指南**（跑网关、刷 StickS3、设备管理器排雷） |
| `docs/SETUP-MACOS.md` | **macOS 端完整干活指南**（跑网关、刷 StickS3、`log stream` 抓 CoreAudio 日志、接 iPhone 测试） |
| `docs/DESKTOP-WECHAT.md` | **电脑端接管微信语音 / 腾讯会议 / Zoom 指南**（支持 StickS3 直插与纯软件虚拟声卡零硬件模式） |
| `docs/PROTOCOL.md` | 通信协议规范、四平台真机验收矩阵与常见坑排查 |
| `.github/workflows/build.yml` | 自动跑网关单测 + ESP-IDF v5.4 云端编译 StickS3 三套合并固件 |

## 真机验证进度

- **Windows 11 + M5Stack StickS3（已实机验证通过 ✓）**：免驱识别为 `耳机 (CallStick Audio)`（播放 + 录音双端点，`0x0402` Headset）与 `HID-compliant headset`（`ConfigManagerErrorCode = 0`，零黄标）；2 秒 16 kHz 录音实测 `64000 / 64000 bytes` 零丢包、`peak = 7961`（理论 8000）、`active_ratio = 38.8%`（理论 40%）。
- **macOS / iOS / Android**：待逐台实机验收（同一份 Synchronous UAC 2.0 固件）。

## 推荐上手顺序（只需 10 分钟）

1. **先不碰硬件，3 分钟跑通网关与双 Live API**：
   - Windows 看 [docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md)，macOS 看 [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md)。
   - 复制 `gateway/.env.example` 为 `gateway/.env`，填入 `GEMINI_API_KEY` / `OPENAI_API_KEY`，启动网关后打开 `http://localhost:8765`，点**“浏览器麦克风试聊”**确认两家 Live API 语音对话与打断正常。
2. **用 CI 现成固件测四平台 USB 声卡**：
   - 从 GitHub Actions 下载 `callstick-sticks3-loopback-merged.bin` 和 `callstick-sticks3-tone440-merged.bin`，用 `esptool` 刷入 StickS3。
   - 依次插上 Windows、macOS、iPhone、Android，按 [docs/PROTOCOL.md](docs/PROTOCOL.md) 里的 4 平台验收矩阵核对免驱识别与通话路由。
3. **编译/刷入 `bridge` 固件联调真实 AI 通话**：
   - 填入 Wi-Fi 名称/密码与网关局域网 IP（`ws://<你的Win或Mac局域网IP>:8765/ws/device`），编译刷入 `bridge` 模式，把 StickS3 插到手机或电脑上，直接发起双方知情测试通话！
