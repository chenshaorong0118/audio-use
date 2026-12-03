<div align="center">

# audio-use

**面向 AI Agent 的跨平台实时音频运行时：原生桌面进程抓音、虚拟麦克风注入、实时语音引擎，以及统一 CLI/MCP 控制面。**

[![CI](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Agent](https://img.shields.io/badge/Agent-CLI%20%7C%20MCP%20%7C%20Skill-purple)
![Voice Engines](https://img.shields.io/badge/Voice-Gemini%20Live%20%7C%20OpenAI%20Realtime-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [快速开始](docs/QUICKSTART-DESKTOP-AGENT.md) · [MCP 接入](docs/MCP-SETUP.md) · [项目状态](docs/PROJECT-STATUS.md)

</div>

---

## Audio Use 是什么？

**给 Agent 接上一条实时声音通道。** Audio Use 是面向 AI Agent 的 Audio Runtime 与 Agent Control Plane，让应用能够持续听取声音、生成语音，并参与实时对话。

它将 **Browser Use / Computer Use** 的基础层思路带到音频领域：抓取指定应用的声音，把 AI 语音送入应用麦克风，再通过统一接口管理会话。默认从 macOS 或 Windows 原生桌面音频开始；移动平台需要兼容桥时，再接入可选 USB 音频端点。

| 能力层 | Agent 可以做什么 |
|---|---|
| **Audio Runtime** | 实时采集、播放、路由、处理与会话管理 |
| **Agent Control Plane** | 通过 CLI、MCP、HTTP/SSE 和 Skill 使用同一套流程 |
| **原生桌面端点** | 抓取 macOS / Windows 指定进程的音频 |
| **虚拟音频** | 将 AI 语音送入应用的麦克风输入 |
| **语音引擎** | 接入 Gemini Live 和 OpenAI Realtime |
| **移动兼容** | 使用可选 USB 耳麦桥；已测试的 iPhone 路径见下文 |

## 为什么需要 Audio Use？

屏幕给了 Agent 操作界面的入口，实时声音通道则让它能够参与对话：桌面语音通话、线上会议，或需要语音回复和按键音的 IVR 菜单。

Audio Use 由本地网关持续维护这条通道。Agent 可以读取字幕，用 **Whisper Nudge** 在通话中途改口，发送带内 DTMF，或结束自己的参与。CLI/MCP 客户端切换或断开时，网关中的会话继续运行。

纯音频任务可以单独使用 Audio Use；同时需要界面操作时，再与 Computer Use、Browser Use 或 Phone Use 组合。

---

## 架构

```text
                      External Agent
                            │
                     CLI / MCP / Skill
                            │
        Local Agent Control Plane · 127.0.0.1:8767
                            │
    ┌──────────────────────────────────────────────┐
    │              Audio Use Gateway               │
    │                                              │
    │ SessionRegistry · UtteranceAssembler         │
    │ CommandQueue · ProviderRegistry              │
    │ Audio DSP · Pacer · Echo Guard               │
    └──┬───────────────────────────────────────────┘
       └─ Endpoint Manager
          ├─ macOS Process Capture (catap)
          ├─ macOS Virtual Mic / Sink
          ├─ Windows WASAPI Application Loopback
          ├─ Windows Virtual Microphone (VB-CABLE)
          ├─ USB Audio Class Endpoint
          │  └─ ESP32-S3 / StickS3 (optional)
          │     LAN: TCP/WS 8765 + UDP 8766
          └─ Linux / Android native endpoints (planned)
```

网关负责音频流、模型连接与会话状态。CLI/MCP 客户端通过 **127.0.0.1:8767 的鉴权 HTTP/SSE 控制面**发出指令。原生桌面端点直接在本机接入；可选硬件路径沿用现有局域网传输。**8765** 监听器同时服务网页控制台与旧版桌面桥。

[v0.5 产品架构](docs/ARCHITECTURE-v0.5.md) · [Agent API](docs/AGENT-API.md) · [传输协议](docs/PROTOCOL.md)

## 桌面快速开始

### 1. 安装

**macOS**

```bash
curl -fsSL https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.sh | bash
```

**Windows 11 · PowerShell**

```powershell
irm https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.ps1 | iex
```

已经克隆仓库时，在根目录运行 `bash install.sh` 或 `.\install.ps1`。安装器创建 Python 3.12 环境，并注册检测到的项目客户端。macOS 在具备 Xcode command line tools 时可构建/安装 AudioUse 虚拟声卡；安装需要 sudo 并重启 CoreAudio，请先结束通话。Windows 需单独安装 [VB-CABLE](https://vb-audio.com/Cable/)。

激活根目录环境（macOS：`source .venv/bin/activate`；PowerShell：`.\.venv\Scripts\Activate.ps1`），然后启动：

```sh
audio-use gateway
```

打开 **<http://127.0.0.1:8765>**，配置并测试 OpenAI 或 Gemini Key；也可填写兼容的自定义服务器 URL。

### 2. 选择音频路由

| 平台 | 抓取对方声音 | AI 语音播放到 | 应用麦克风选择 |
|---|---|---|---|
| **macOS 14.2+** | `catap` Process Tap | AudioUse Virtual Sink | AudioUse Virtual Mic |
| **Windows 11 build 20348+** | WASAPI Application Loopback | CABLE Input | CABLE Output |

应用扬声器保持正常输出，**无需修改系统默认扬声器或麦克风**。macOS 按提示为终端/宿主授予音频捕获权限；Windows 进程抓音失败会明确报错，不会静默改为全系统录音。

### 3. 接入端点

在另一个已激活环境的终端执行：

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
```

将查到的 PID 填入对应平台的命令：

```sh
# macOS
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
# Windows
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

保存返回的 `endpoint_id`。[桌面操作指南](docs/QUICKSTART-DESKTOP-AGENT.md)包含会话启动、字幕读取和端点释放的完整流程。微信拨号/接听/挂断由用户手动操作；停止 AI 参与不会挂断通话。

[macOS 安装](docs/SETUP-MACOS.md) · [Windows 安装](docs/SETUP-WINDOWS.md) · [桌面音频路由](docs/DESKTOP-WECHAT.md)

## Agent 接入

可以直接使用 CLI，也可以让 Claude Code、Codex 或 Cursor 通过 MCP 调用 Audio Use。[SKILL.md](SKILL.md) 提供从自检到清理的完整作业流程。

```sh
# 预览项目配置，再实际注册
audio-use install-agent --client codex --scope project --dry-run
audio-use install-agent --client codex --scope project

# 也可只生成配置片段，手动接入
audio-use mcp-config --client codex
```

MCP 客户端通常自行启动 `audio-use-mcp --transport stdio`。服务提供 **13 个工具**，原 `audio-use mcp` 入口继续兼容。项目配置显式使用上面的 `--scope project`；独立安装命令默认 user 范围。其他客户端与传输方式见 [MCP 指南](docs/MCP-SETUP.md)。

测试通话接通后，CLI 会话示例如下。将端点/会话占位符替换为实际返回的 ID：

```sh
audio-use start --endpoint ENDPOINT_ID --provider openai --no-wait-for-answer --json
audio-use watch SESSION_ID --format ndjson
audio-use nudge --session SESSION_ID --timing now --text "Ask for the order number." --json
audio-use stop --session SESSION_ID --json
audio-use desktop-stop --endpoint ENDPOINT_ID --json
```

`watch` 在独立终端运行。Nudge 可以打断当前回复并调整后续方向；结合字幕和实际听到的声音确认效果。API 回执描述网关动作，不代表远端确认。

## 语音引擎

目前可运行的适配器是 **Gemini Live** 和 **OpenAI Realtime**。查看已配置引擎与选项：

```sh
audio-use providers --json
```

在本地控制台配置 Key、测试连接，再为会话选择引擎。TTS Pipeline、Web ChatGPT、Web Gemini 仍是**规划中的 Registry 项**，尚不可运行。控制台另有可用的浏览器麦克风试聊功能。

[引擎契约与扩展指南](docs/PROVIDER-INTERFACE.md)

## 平台支持矩阵

| 平台 | 音频路径 | 验证状态 |
|---|---|---|
| **macOS 14.2+** | Process Tap + AudioUse Virtual Mic/Sink | ✅ 测试配置中的微信 4.2 / Phone 已真机验证 |
| **Windows 11 build 20348+** | WASAPI 进程抓音 + VB-CABLE | 🧪 已实现、CI/单测通过；真实通话待测 |
| **Linux** | 网关 + CLI/MCP + USB 端点传输 | 已实现；USB 真实通话待验证；原生抓音规划中 |
| **iOS USB-C** | 可选 StickS3 USB 耳麦桥 | ✅ 已测试 iPhone 的蜂窝 / 微信路径通过 |
| **Android USB-C** | 通用 UAC 耳麦端点 | 端点已实现；设备/ROM 路由待验证 |

真机结果仅覆盖已测试配置。实现完成或 CI 通过，不代表真实通话兼容性已验证。[项目状态](docs/PROJECT-STATUS.md)记录具体证据和待验收项。

## 移动兼容

**StickS3 是可选的 USB 音频端点。** 当 iOS 普通第三方应用无法自由接入其他应用的通话音频时，它提供了一条可用的耳麦兼容路径。网关仍在主机上运行；原生桌面会话无需这块板子。

### 真机 iPhone 微信通话 · 91 秒

<div align="center">

<a href="https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4">
  <img src="docs/assets/demo-iphone-wechat-cover.jpg" width="320" alt="真机 iPhone 微信语音 + M5Stack StickS3 USB-C + Audio Use 网关实机演示">
</a>

<br>

**▶ [点击观看完整实机演示（720p · 91 秒 · 含原声与字幕）](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4)** · [极速加载版（8.3 MB）](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo-web.mp4)

<sub>原生态无越狱 USB-C iPhone + M5Stack StickS3（<code>bridge48k</code>）+ Audio Use 控制台真机实录：全程实时全双工对话、自然插话打断与同步字幕流（头像与隐私位置已打码）。</sub>

</div>

### 既有硬件实测

| 测试路径 | 已记录结果 |
|---|---|
| **USB-C iPhone + bridge48k** | Gemini Live / OpenAI Realtime 蜂窝与微信通话；一次 **165 秒**全双工运行：**0 断线、0 tx_fail、0 削波** |
| **macOS + StickS3** | 免驱枚举；**2 秒 tone440：64000/64000 B、440 Hz、peak 8000**；400 ms 全双工回环：**peak 9999/10000、660 Hz、0 dropouts** |
| **Windows 11 + StickS3** | 播放/录音与 HID 枚举：**ErrorCode 0**；**2 秒 tone440：64000/64000 B** |

165 秒记录来自单次运行，不代表每种组合都做过同样测试，也不证明 UDP 零丢包。USB 测试音结果不验证 Windows 原生通话。Android/Lightning 路由、iOS 蜂窝/大陆微信 HID 挂断仍待真机验证；Consumer Play/Pause（`0xCD`）和 Telephony Drop（`0x26`）已实现，不等于效果已确立。

**[USB / 移动端点指南 →](docs/SETUP-USB-ENDPOINT.md)** 包含 [CI 固件下载](https://github.com/chenshaorong0118/audio-use/actions)、五种变体（`bridge48k`、`bridge`、`tone440`、`loopback`、`loopback48k`）、首次/仅应用刷写与 SoftAP 配网。硬件帧格式及 DSP 细节保留在[协议](docs/PROTOCOL.md)和[调优指南](docs/TUNING.md)中。

## 安全与隐私

- **本地控制。** Agent HTTP/SSE 使用 loopback 监听、独立 Bearer Token 和严格 Host/Origin 校验。Agent/MCP 保持本地监听，凭据不要写入命令。
- **指定进程采集。** Windows 不会静默回退全系统录音。全系统回环需显式选择，正常流程保持关闭。
- **默认不录音。** `AUDIO_DEBUG_WAV=0`。JSONL 遥测独立控制；`AUDIO_USE_DISABLE_LOGS=1` 禁用 JSONL 和 WAV 文件创建。
- **硬件使用可信局域网。** `GATEWAY_TOKEN` 仅保护 `/ws/device`，不保护 UDP 或控制台。在参与者知情同意的通话中使用。

## 开发与贡献

[项目状态](docs/PROJECT-STATUS.md)包含详细配置、验证命令与待完成工作。包版本仍为 **0.4.0**；v0.5 是产品架构版本。扩展支持范围前，应逐项验证新增端点和应用组合。

<details>
<summary><strong>文档导航</strong></summary>

| 指南 | 内容 |
|---|---|
| [v0.5 产品架构](docs/ARCHITECTURE-v0.5.md) · [v0.3 工程基线](docs/ARCHITECTURE-v0.3.md) | 产品方向与保留的运行时约束 |
| [项目状态](docs/PROJECT-STATUS.md) | 平台证据、环境配置与工程交接 |
| [桌面快速开始](docs/QUICKSTART-DESKTOP-AGENT.md) | 桌面音频完整流程 |
| [macOS](docs/SETUP-MACOS.md) · [Windows](docs/SETUP-WINDOWS.md) · [桌面路由](docs/DESKTOP-WECHAT.md) | 安装、权限与音频选择 |
| [Agent API](docs/AGENT-API.md) · [MCP 接入](docs/MCP-SETUP.md) · [Skill](SKILL.md) | 控制接口与 Agent 流程 |
| [语音引擎契约](docs/PROVIDER-INTERFACE.md) | 当前适配器与规划中的扩展契约 |
| [USB / 移动端点](docs/SETUP-USB-ENDPOINT.md) | 固件、配网与硬件检查 |
| [协议](docs/PROTOCOL.md) · [音频调优](docs/TUNING.md) | 传输帧格式、DSP 与诊断 |

</details>
