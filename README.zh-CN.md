# Audio Use

**面向 AI Agent 的跨平台实时音频运行时：原生桌面进程抓音、虚拟麦克风注入、实时语音引擎，以及统一 CLI/MCP 控制面。**

Audio Use 是跨平台的 **Audio Runtime 与 Agent Control Plane**，为 Computer Use、Browser Use 补齐音频执行层。

默认从 macOS 或 Windows 原生桌面端点开始，通过 CLI、MCP 或 Skill 抓取指定应用音频、注入 AI 语音、管理会话并读取实时事件。可选 USB Audio Class 端点为 iOS 等平台提供兼容路径。

[![CI](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Agent](https://img.shields.io/badge/Agent-CLI%20%7C%20MCP%20%7C%20Skill-purple)

[English](README.md) · [简体中文](README.zh-CN.md) · [桌面快速开始](docs/QUICKSTART-DESKTOP-AGENT.md) · [v0.5 架构](docs/ARCHITECTURE-v0.5.md) · [MCP 接入](docs/MCP-SETUP.md)

## 1. Audio Use 是什么？

常驻本地网关负责实时音频、路由、DSP、语音引擎连接和会话状态。无状态 CLI/MCP 客户端通过鉴权的 loopback HTTP/SSE API 控制它；Agent 客户端断开不会停止正在运行的音频会话。

能力优先级：

1. **Audio Runtime**：采集、处理、播放、打断与会话生命周期。
2. **Agent Control Plane**：CLI / MCP / HTTP / SSE / Skill。
3. **Desktop Native Endpoints**：macOS 进程 Tap 与 Windows 应用回环。
4. **Virtual Audio**：虚拟麦克风/Sink 路由与应用音频注入。
5. **Voice Engine Providers**：Gemini Live 与 OpenAI Realtime。
6. **Mobile Compatibility**：Android USB 路由（待验证）、USB Audio 与可选 StickS3。

## 2. 为什么需要 Audio Use？

能够看屏幕、点按钮的 Agent，也需要音频层来参与实时对话、会议和 IVR 语音菜单。Audio Use 将音频运行时与 Agent、应用、模型及端点分开，同一套控制流程可用于不同音频路径。

原生桌面进程抓音无需重路由全部系统播放。iOS 普通第三方应用无法自由访问其他应用的通话音频，可选 USB 耳麦桥提供了目前已测试的兼容路径。

Audio Use 独立于屏幕自动化。任务同时需要音频与 UI 操作时，可与 Computer Use、Browser Use 或 Phone Use 组合。

## 3. 架构

```text
External Agent
    ↓
CLI / MCP / Skill
    ↓
Local Agent Control Plane (127.0.0.1:8767, HTTP / SSE)
    ↓
Audio Use Gateway
├── SessionRegistry
├── UtteranceAssembler
├── CommandQueue
├── ProviderRegistry → Gemini Live / OpenAI Realtime
├── Audio DSP / Pacer / Echo Guard
└── Endpoint Manager (endpoint lifecycle and routing)
    ├── macOS Process Capture (catap Process Tap)
    ├── macOS Virtual Mic / Sink
    ├── Windows WASAPI Application Loopback
    ├── Windows Virtual Microphone (VB-CABLE)
    ├── USB Audio Class Endpoint (optional ESP32-S3 / StickS3)
    │   └── LAN Hardware Transport: TCP/WS 8765 + UDP 8766
    └── Future Linux / Android Native Endpoints (planned)
```

“Endpoint Manager”表示网关承担的端点生命周期与路由职责，不是新增独立服务。Linux/Android 原生端点属于未来工作；Android USB 耳麦路由另需真机验证。原生桌面端点直接接入网关，不需要局域网硬件传输。

鉴权控制面保持在 **127.0.0.1:8767**。现有 **8765** 监听器也服务人类控制台与旧版 WebSocket 桥接。详见 [v0.5 产品架构](docs/ARCHITECTURE-v0.5.md)、[Agent API](docs/AGENT-API.md) 与[协议](docs/PROTOCOL.md)；[v0.3](docs/ARCHITECTURE-v0.3.md) 保留为历史工程基线。

## 4. 桌面快速开始（macOS / Windows）

### 安装与配置

已有仓库时，**macOS** 运行 `bash install.sh`，**Windows PowerShell** 运行 `.\install.ps1`。也可以：

```bash
# macOS
curl -fsSL https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.sh | bash
```

```powershell
# Windows 11
irm https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.ps1 | iex
```

安装脚本创建 Python 3.12 环境并注册检测到的项目级客户端；在 Agent 中打开该仓库。macOS 驱动安装需要 Xcode command line tools 和管理员确认，并会重启 CoreAudio：先结束通话，安装后重开通话应用。Windows 的 VB-CABLE 单独安装。安装成功不能证明音频路由或真实通话已验证。

激活仓库虚拟环境（macOS：`source .venv/bin/activate`；PowerShell：`.\.venv\Scripts\Activate.ps1`），然后：

```sh
audio-use gateway
```

打开 <http://127.0.0.1:8765> 配置并测试 OpenAI 或 Gemini Key，可选填写自定义服务器 URL。现有环境变量优先于本地配置文件。手动安装和已有模块化 extras 见 [macOS](docs/SETUP-MACOS.md) / [Windows](docs/SETUP-WINDOWS.md) 指南。Linux 仅运行网关时见[项目状态](docs/PROJECT-STATUS.md)；Linux 尚无原生进程抓音后端。

### macOS 14.2+：Process Tap + AudioUse Virtual Mic / Sink

使用 `catap` Process Tap 抓取指定进程，按提示为运行终端/宿主授予 macOS 音频捕获权限。AI 播放到 **AudioUse Virtual Sink**，在微信 / Phone / 会议应用内选择 **AudioUse Virtual Mic** 作为麦克风。应用扬声器保持正常输出，**无需修改系统默认扬声器或麦克风**。

手动安装驱动时，在仓库根目录执行：

```bash
(cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh)
```

Universal arm64+x86_64 HAL 驱动连接仅输出的 Sink 与仅输入的 Mic；驱动本身不做声学回声消除。接受虚拟设备的应用仍可使用 BlackHole；已测试的微信 4.x / Phone 路由使用 AudioUse Virtual Mic。权限与 Phone/接力电话细节见 [macOS 指南](docs/SETUP-MACOS.md)。

### Windows：WASAPI Application Loopback + VB-CABLE

要求 Windows 11，build **20348+**。安装 [VB-CABLE](https://vb-audio.com/Cable/)，按提示重启后重新打开通话应用。Microsoft WASAPI Application Loopback 抓取指定进程树；AI 播放到 **CABLE Input**（播放设备），应用麦克风选择 **CABLE Output**（录音设备）。不要把对方声音送进 CABLE Input。

进程抓音失败返回 `process_capture_unavailable`，**绝不静默回退到全系统录音**。正常使用保持 `--allow-system-loopback` 关闭。Windows 原生桌面真实通话仍待验证。

在另一个已激活环境的终端、仓库根目录执行：

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
# macOS:
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
# Windows（改用这一条）:
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

将 PID 替换为发现的进程号，保留返回的端点 ID。[完整桌面指南](docs/QUICKSTART-DESKTOP-AGENT.md) 包含会话启动、字幕、Nudge、停止与端点释放。在微信中手动拨号/接听/挂断；停止 AI 参与不会挂断应用通话。

## 5. Agent 接入（CLI / MCP / Skill）

保持网关运行，显式注册项目级客户端，或生成配置片段：

```sh
audio-use install-agent --client codex --scope project --dry-run
audio-use install-agent --client codex --scope project
audio-use mcp-config --client codex
audio-use-mcp --transport stdio
```

MCP 客户端通常自行启动最后一条命令。服务提供 **13 个工具**，通过本地 Agent API 转发控制；PCM 留在网关内。原 `audio-use mcp` 入口继续兼容。`install-agent` 写入配置并复制 Skill，`mcp-config` 只打印配置。独立安装命令默认 **user 范围**，因此示例显式指定 project。用户级注册先用 `audio-use install-agent --client auto --scope user --dry-run` 预览，再实际应用。

[SKILL.md](SKILL.md) 提供 Agent 作业流程；[MCP 指南](docs/MCP-SETUP.md) 覆盖 Claude Code、Codex、Cursor 与 Antigravity；[Agent API](docs/AGENT-API.md) 定义会话、游标与命令回执。

## 6. 语音引擎

**Gemini Live** 与 **OpenAI Realtime** 有可运行适配器。启动前发现可用性、凭据配置与引擎选项：

```sh
audio-use providers --json
```

本地控制台可配置/测试 Key 和可选兼容服务器 URL。发现结果不代表特定服务器已连接成功。**TTS Pipeline、Web ChatGPT、Web Gemini 是规划中的 Registry 项，尚不可运行。** 浏览器麦克风试聊是独立的现有控制台功能。详见[引擎契约](docs/PROVIDER-INTERFACE.md)。

## 7. 平台支持矩阵

| 平台 | 能力 | 状态 / 证据边界 |
|---|---|---|
| macOS 14.2+ | 原生进程抓音 + AudioUse 虚拟音频 | **已在测试配置真机验证**：已报告微信 4.2 / Phone 通话；其他主机/应用版本仍待验证 |
| Windows 11 build 20348+ | WASAPI 进程抓音 + VB-CABLE | **已实现；CI/单测通过；真实通话待测** |
| Linux | 网关 + CLI/MCP + USB 端点传输 | **已实现；USB 真实通话待验证**；原生进程抓音为**规划中** |
| iOS USB-C | 可选 StickS3 USB 耳麦桥 | **测试 iPhone 路径已真机验证**：蜂窝与微信通话 |
| Android USB-C | USB Audio Class 耳麦路由 | **通用 USB 端点已实现；设备/ROM 待验证**；无原生 Android 后端 |

“真机验证”“CI/单测验证”“已实现但未真机验证”“规划中”属于不同证据等级。编译或 USB 测试音通过不代表原生通话音频通过。具体待验收项见[项目状态](docs/PROJECT-STATUS.md)。

## 8. 移动兼容（Android / iOS / StickS3）

ESP32-S3 / StickS3 是**可选 USB Audio Class 端点**，主要承担已测试的 iOS 兼容桥角色，仍需网关主机。Android 路由、Lightning 转接及 HID 接听/挂断需要各自的设备证据。

### 已测试的 iPhone 演示

<div align="center">

<a href="https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4">
  <img src="docs/assets/demo-iphone-wechat-cover.jpg" width="320" alt="真机 iPhone 微信语音 + M5Stack StickS3 USB-C + Audio Use 网关实机演示">
</a>

<br>

**▶ [点击观看完整实机演示（720p · 91 秒 · 含原声与字幕）](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4)** · [极速加载版（8.3 MB）](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo-web.mp4)

<sub>原生态无越狱 USB-C iPhone + M5Stack StickS3（<code>bridge48k</code>）+ Audio Use 控制台真机实录：全程实时全双工对话、自然插话打断与同步字幕流（头像与隐私位置已打码）。</sub>

</div>

### 既有 USB 证据与安装

- USB-C iPhone + `bridge48k`：已报告 Gemini Live 与 OpenAI Realtime 的蜂窝/微信通话通过；一次 **165 秒**全双工运行记录为 **0 断线、0 tx_fail、0 削波**。这不代表 UDP 零丢包，也不代表每种组合均测试 165 秒。
- macOS + StickS3：免驱枚举，**2 秒 tone440：64000/64000 B、440 Hz、peak 8000**；400 ms 全双工回环：**peak 9999/10000、660 Hz、0 dropouts**。
- Windows 11 + StickS3：播放/录音与 HID 枚举 **ErrorCode 0**；**2 秒 tone440：64000/64000 B**。这些结果不验证 Windows 原生应用抓音路径。
- Consumer Play/Pause（`0xCD`）及 Telephony Drop（`0x26`）已实现；iOS 蜂窝/大陆微信挂断效果尚未确立。

[下载成功的 CI 固件](https://github.com/chenshaorong0118/audio-use/actions)：测试 iPhone 路径使用 `bridge48k`；`bridge`、`tone440`、`loopback`、`loopback48k` 继续保留。[USB / 移动端点指南](docs/SETUP-USB-ENDPOINT.md) 包含首次/仅应用刷写、SoftAP 配网、网络端口、主机检查与源码构建；[协议](docs/PROTOCOL.md)和[调优](docs/TUNING.md)保留硬件技术细节。

## 9. 安全与隐私

- Agent HTTP/SSE 仅监听 **127.0.0.1:8767**，使用仓库外保存的独立 Bearer Token 和严格 Host/Origin 检查。凭据不要进入命令或字幕。
- 进程抓音不得静默降级为全系统录音；Windows 全系统抓音需要显式选择。
- 本地 WAV 录音**默认关闭**（`AUDIO_DEBUG_WAV=0`），仅在知情同意的诊断中启用。JSONL 遥测独立控制；`AUDIO_USE_DISABLE_LOGS=1` 禁用 JSONL/WAV 文件创建。
- `GATEWAY_TOKEN` 仅保护 `/ws/device`，不保护 UDP 或控制台。硬件传输使用可信局域网；Agent/MCP 监听保持 loopback。
- 在参与者知情同意的通话中使用与测试。命令回执不证明远端通话状态、DTMF 被识别或手机执行了动作。

## 10. 开发与贡献

产品架构为 v0.5，包版本仍为 **0.4.0**。[项目状态](docs/PROJECT-STATUS.md) 包含开发检查、准确的环境要求、证据与路线图。固件源码、五种 CI 变体、现有协议与测试继续保留。扩展兼容性声明前，逐项验证新增端点/应用组合。

| 文档 | 用途 |
|---|---|
| [v0.5 产品架构](docs/ARCHITECTURE-v0.5.md) | 当前运行时优先的产品定位与端点策略 |
| [项目状态](docs/PROJECT-STATUS.md) | 包版本、平台证据、配置与待验证项 |
| [桌面快速开始](docs/QUICKSTART-DESKTOP-AGENT.md) | macOS / Windows 抓音、注入与会话完整流程 |
| [macOS 安装](docs/SETUP-MACOS.md) · [Windows 安装](docs/SETUP-WINDOWS.md) | 平台安装、权限与排障 |
| [桌面音频路由](docs/DESKTOP-WECHAT.md) | 原生路由、可选 USB 声卡与旧版桥接 |
| [Agent API](docs/AGENT-API.md) · [MCP 接入](docs/MCP-SETUP.md) · [Skill](SKILL.md) | HTTP/SSE、CLI、13 个 MCP 工具与 Agent 流程 |
| [语音引擎契约](docs/PROVIDER-INTERFACE.md) | 可运行引擎与规划中的扩展契约 |
| [USB / 移动端点指南](docs/SETUP-USB-ENDPOINT.md) | 固件下载、刷写、SoftAP 与主机检查 |
| [协议](docs/PROTOCOL.md) · [音频调优](docs/TUNING.md) | 现有硬件帧格式、DSP 与诊断 |
| [v0.3 工程架构](docs/ARCHITECTURE-v0.3.md) | 历史工程基线与兼容性约束 |
