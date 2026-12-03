<div align="center">

# audio-use

**面向 AI Agent 的全平台 *Audio Use* 底座 —— 桌面原生单进程抓音 + \$5–\$25 ESP32-S3 硬件通话声卡。**

为 Claude Code、Codex、Cursor 及各类 Computer Use / Phone Use 装上低延迟全双工**音频运行时与本地控制面**（`audio-use` CLI、薄 MCP Server、`doctor --json` 与 `SKILL.md`）。电脑端支持 **macOS `catap` / Windows 11 官方 Application Loopback 单进程隔离抓音**（零硬件接管桌面微信/会议）；手机端直插 **ESP32-S3（M5Stack StickS3）USB-C 耳麦（UAC 2.0 + HID）** 打通真实 **iOS / Android** 通话——手机零 App、免越狱、不依赖辅助功能。

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Agent](https://img.shields.io/badge/Agent-CLI%20%7C%20MCP%20%7C%20SKILL.md-purple)
![Hardware](https://img.shields.io/badge/Hardware-ESP32--S3%20%2F%20StickS3-blue)
![Verified](https://img.shields.io/badge/Verified-iOS%20%7C%20macOS%20%7C%20Windows-brightgreen)
![AI](https://img.shields.io/badge/Voice%20AI-Gemini%20Live%20%7C%20OpenAI%20Realtime%20GA-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [桌面通话实测指南](docs/QUICKSTART-DESKTOP-AGENT.md) · [Agent API](docs/AGENT-API.md) · [SKILL.md](SKILL.md) · [Windows 指南](docs/SETUP-WINDOWS.md) · [macOS 指南](docs/SETUP-MACOS.md) · [协议规范](docs/PROTOCOL.md) · [调优手册](docs/TUNING.md)

</div>

---

## 一键安装

- **macOS / Linux** `curl -fsSL https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.sh | bash`
- **Windows 11 PowerShell** `irm https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.ps1 | iex`

已克隆仓库时，在根目录运行 `bash install.sh` 或 `.\install.ps1`。安装脚本创建 Python 3.12 环境，并为检测到的客户端注册项目配置。在 Agent 中打开该仓库即可加载。需要用户级注册时，激活 `.venv` 后先运行 `audio-use install-agent --client auto --scope user --dry-run` 预览，确认后去掉 `--dry-run`。

1. 激活 `.venv` 后运行 `audio-use gateway`，也可以直接使用安装脚本输出的完整可执行文件路径。
2. 打开 <http://127.0.0.1:8765>，配置并测试 OpenAI 或 Gemini Key，可选填自定义服务器 URL，随后在 Agent 中使用 Audio Use。

客户端、配置范围和传输方式见 [MCP 配置指南](docs/MCP-SETUP.md)。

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

**v0.4.0：**[Visual Console v2](http://127.0.0.1:8765/) 提供桌面音频接管、实时字幕与遥测；**Unified Voice Engine Registry** 统一已实现的 Gemini / OpenAI 引擎，并预留 TTS 与 Web Voice Bridge 插件入口（尚不可运行）。独立 **`audio-use-mcp`** 提供 **13 个工具**，`audio-use mcp-config --client ...` 生成 Codex、Claude、Cursor、Antigravity 配置；`audio_dial_prepare` 支持安全拨号准备，微信拨号/接听/挂断始终由用户手动操作。跨平台交接与待验收项见 [项目进度](docs/PROJECT-STATUS.md)。

单进程 **音频运行时 + 物理隔离的本地控制面**（详见 [docs/ARCHITECTURE-v0.3.md](docs/ARCHITECTURE-v0.3.md)）：所有实时 PCM 与模型连接驻留常驻 `gateway/`，无状态 CLI/MCP 仅调 `127.0.0.1:8767`（Agent 断连绝不中断通话）：

```text
[上层 AI Agent：Claude Code · Codex · Cursor · Computer Use]
        │  SKILL.md · `audio-use` CLI (--json) · 薄 MCP Server (stdio / HTTP)
        ▼  127.0.0.1:8767 (/v1/* HTTP + SSE，独立 AGENT_API_TOKEN 鉴权)
┌─────────────────────────────────────────────────────────────────────────┐
│  Audio Use Gateway (gateway/，单进程同 asyncio 事件循环共享内存)        │
│  ├── 控制面   : SessionRegistry · CommandQueue · UtteranceAssembler     │
│  ├── 模型引擎 : Gemini Live (gemini-3.8-live) | OpenAI Realtime GA      │
│  ├── 音频核心 : 16↔24k 重采样 · stream_epoch 即时打断 · 独占 DTMF       │
│  └── LAN/UI   : 0.0.0.0:8765 (/ws/device, /ws/ui) + UDP 8766            │
└───────────────▲───────────────────────────────────────▲─────────────────┘
                │                                       │
   [桌面原生单进程抓音（零硬件）]             [硬件端点：StickS3 USB-C 耳麦]
   · macOS 14.2+ 单进程抓音 (`catap`)         · 免驱 UAC 2.0 + HID (0x0402)
   · Win11 20348+ 官方 Application Loopback   · iOS / Android / 电脑真实通话
   · 兼容旧 `desktop_audio_bridge.py`         · UDP 8766 (650ms 稳流缓冲)
```

更多细节参见 [docs/AGENT-API.md](docs/AGENT-API.md)、[docs/ARCHITECTURE-v0.3.md](docs/ARCHITECTURE-v0.3.md)、[docs/TUNING.md](docs/TUNING.md) 与 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

---

## 实机与 CI 验证进度

严格区分**已真机实测结果**与**已过 CI 自动化测试、待实机听感验收项**：

| 平台 / 模块 | 状态 | 实测证据 / 备注 |
|---|---|---|
| **iOS USB-C iPhone + StickS3 (`bridge48k`)** | ✅ 真机实测通关 | 端到端跑通**蜂窝电话 & 微信语音**（Gemini Live 与 OpenAI Realtime GA，UDP 8766）。实录连续全双工通话：**165 秒，0 断线，0 `tx_fail`，0 削波**。 |
| **macOS CoreAudio + StickS3** | ✅ 真机实测通关 | 免驱识别；2 s `tone440` 实录 **64000/64000 B（440 Hz，peak 8000）**；全双工 400 ms 回环 **0 丢帧**。 |
| **Windows 11 + StickS3** | ✅ 真机实测通关 | 免驱识别播放 + 录音 + `HID-compliant headset`（错误码 `0`）；2 s `tone440` 实录 **64000/64000 B**。 |
| **Agent 控制面（v0.4.0）** | ✅ 单元测试通过 | 本地 `127.0.0.1:8767` HTTP + SSE、`stream_epoch` Nudge 打断、CLI/doctor、13 工具 MCP 服务、客户端配置生成与安全拨号准备。当前验证结果与环境限制见 [项目进度](docs/PROJECT-STATUS.md)。 |
| **macOS 原生桌面 + AudioUse Virtual Audio** | ✅ 真机实测通关 | 零硬件、零回声微信 4.2 / Phone 通话：macOS 14.2+ 单进程抓音（`catap`）+ **AudioUse Virtual Sink → Virtual Mic**。免配 Multi-Output，不改默认扬声器/麦克风；其他 App / 版本组合仍需验证。 |
| **Windows 11 原生单进程抓音（M3）** | 🧪 CI 通过（待实机通话验收） | Build 20348+，官方 Application Loopback COM / WASAPI + VB-CABLE，绝不静默回退全系统录音。模拟单测全绿，待实机微信/会议听感验收。 |
| **USB HID 自动挂断** | ⚠️ 部分完成 | 已实现 Consumer Play/Pause（`0xCD`）+ Telephony Drop（`0x26`）；国行微信无 CallKit，iOS 蜂窝 HID 挂断仍在核验。 |
| **Android USB-C / Lightning iPhone** | ⏳ 待真机实测 | Android 路由待实测；Lightning 机型需 OTG/相机转接头。 |

---

## 快速上手

### 1. 桌面通话（零硬件 · 手动拨号 + Audio Use）

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1

# macOS 14.2+（需 Python 3.11+）：
pip install -e ".[macos]"
# Windows 11（build >= 20348）：
# pip install -e ".[windows]"

cp gateway/.env.example gateway/.env   # 填入 OPENAI_API_KEY 和/或 GEMINI_API_KEY
python gateway/server.py
```

模块化 extras 仍可用：macOS `pip install -e ".[gateway,mcp,desktop,macos-capture]"`；Windows `pip install -e ".[gateway,mcp,desktop,windows-capture]"`；Linux 网关/StickS3 `pip install -e ".[gateway,mcp]"`。PowerShell 复制配置使用 `Copy-Item gateway/.env.example gateway/.env`。

macOS 已验证的零硬件、零回声方案使用 [AudioUse 虚拟声卡](drivers/macos-virtual-mic/)，需 Xcode command line tools，在仓库根目录执行：

```bash
cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh
```

构建生成 universal **arm64+x86_64 CoreAudio HAL** 插件 **AudioUseVirtualAudio.driver**，通过无锁环形缓冲连接两台独立的 USB transport 设备：**AudioUse Virtual Mic**（仅输入，1ch / 48 kHz）与 **AudioUse Virtual Sink**（仅输出，2ch / 48 kHz）。先结束通话；安装通过兼容 SIP 的 `sudo killall coreaudiod` 重启音频服务，完成后重新打开通话 App。

微信 4.x / Phone / 会议 App 内麦克风选 **AudioUse Virtual Mic**，AI 播放到 **AudioUse Virtual Sink**。微信 4.x 与 macOS 接力 Phone 会过滤 BlackHole 2ch（Transport: Virtual）等虚拟/双向设备及 Aggregate Device（Transport: Unknown），静默回退内建麦克风而产生回声；AudioUse Virtual Mic 可通过其原生选麦过滤。对方声音走单进程抓音，仅 AI 声音送入 Sink，消除声学回声路径，不改 Mac 默认扬声器/麦克风；驱动本身不做声学回声消除。**BlackHole 2ch** 保留为接受虚拟设备的 App 的旧版/替代方案。Windows 继续使用 **VB-CABLE + WASAPI**：播放到 **CABLE Input**，App 麦克风选 **CABLE Output**。

另开终端，在仓库根目录执行自检与音频控制（或按 [MCP 配置指南](docs/MCP-SETUP.md) 接入客户端）：

```bash
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid <PID> --playback-device "AudioUse Virtual Sink" --json  # macOS
audio-use mcp-config --client codex   # 也支持 claude、cursor、antigravity
audio-use-mcp --transport stdio
```

doctor 在 `desktop.virtual_devices` 中以 `driver: "audiouse"`、`input` / `output` 方向识别设备对，并给出对应 `routing_hint`；无路由时仍可能建议 BlackHole。MCP 的 `audio_desktop_start` 传 `playback_device="AudioUse Virtual Sink"`，全部 13 个工具与客户端配置见 [MCP-SETUP.md](docs/MCP-SETUP.md)；原 `audio-use mcp` 命令继续兼容。

**桌面通话边界：**`audio_dial_prepare`（CLI：`audio-use dial`）默认仅预览；微信即使指定 `launch=True` 也只返回人工步骤。Audio Use 通过 CLI/MCP 负责实时抓音、AI 语音注入、实时字幕及中途 **Whisper Nudge**。有反自动化风控的 App（尤其微信）应由用户手动点击拨号/接听/挂断，不要自动化点击微信 UI。桌面端点不支持硬件 hook，停止 AI 会话不会挂断 App 通话。

完整一步步操作请看 **[桌面通话实测指南](docs/QUICKSTART-DESKTOP-AGENT.md)** 与 **[SKILL.md](SKILL.md)**。也可以直接打开 `http://127.0.0.1:8765` 使用网页控制台与浏览器麦克风试聊。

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
| [docs/PROJECT-STATUS.md](docs/PROJECT-STATUS.md) | v0.4.0 工程进度、平台验收矩阵、安装配置与后续交接 |
| [docs/MCP-SETUP.md](docs/MCP-SETUP.md) | 13 个 MCP 工具、Codex / Claude / Cursor / Antigravity 一键配置与安全拨号 |
| [docs/PROVIDER-INTERFACE.md](docs/PROVIDER-INTERFACE.md) | 统一语音引擎注册、LiveProvider 契约与 TTS / Web Voice Bridge 扩展 |
| [docs/QUICKSTART-DESKTOP-AGENT.md](docs/QUICKSTART-DESKTOP-AGENT.md) | **桌面通话实测指南**（macOS / Win11 手动拨号 + CLI/MCP 音频控制） |
| [docs/AGENT-API.md](docs/AGENT-API.md) | 本地 `127.0.0.1:8767` `/v1/*` HTTP + SSE 接口、`audio-use` CLI 与 MCP 配置 |
| [SKILL.md](SKILL.md) | 给 Claude Code / Codex / Cursor 使用的规范 Skill 源文件 |
| [docs/ARCHITECTURE-v0.3.md](docs/ARCHITECTURE-v0.3.md) | Audio Use v0.3 工程架构基线、硬约束与里程碑 |
| [docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md) | Windows 启动网关、防火墙放行、StickS3 刷机 |
| [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md) | macOS Virtual Mic/Sink、网关、CoreAudio 排障、StickS3 刷机 |
| [docs/DESKTOP-WECHAT.md](docs/DESKTOP-WECHAT.md) | 原生桌面抓音 + Virtual Mic/Sink、物理 StickS3 与旧版桥接 |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | UDP 8766 / WebSocket 8765 协议帧格式与四平台验收矩阵 |
| [docs/TUNING.md](docs/TUNING.md) | 48kHz DSP、650ms 下行稳流、彩铃门控、回声抑制与 WAV 诊断开关 |

---

## 隐私与合规提示

- 本地 Agent 控制面严格仅监听 `127.0.0.1:8767`，采用独立随机 Bearer Token（落盘在仓库外用户目录）与严格 `Host`/`Origin` 校验。
- Windows 11 单进程抓音失败时直接报 `process_capture_unavailable`，**绝不静默回退为全系统录音**（全系统回环仅允许显式传 `--allow-system-loopback` 开启）。
- 本地通话 WAV 录音（`AUDIO_DEBUG_WAV`）**默认关闭（`0`）**，仅排障时在 `.env` 显式设为 `1`（保存在已忽略的 `gateway/logs/`）。
- `GATEWAY_TOKEN` 仅校验 `/ws/device` WebSocket，不加密 UDP 或网页控制台，请在可信局域网内运行。
- 请遵守当地通话录音与 AI 语音告知法规，仅在双方知情同意的通话中使用与测试。
