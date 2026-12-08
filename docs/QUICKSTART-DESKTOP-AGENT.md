# 桌面快速开始

用 Audio Use 接入一场桌面通话：**抓取对方声音 → 让 AI 参与对话 → 查看字幕和中途提词 → 停止并释放音频**。macOS 与 Windows 都以原生进程抓音为默认，无需 USB 板子。

macOS 微信 4.2 / Phone 在测试配置已真机通过；Windows 原生实现与 CI 通过，真实通话仍待验收。其他应用组合按需验证。[平台状态](PROJECT-STATUS.md)

## 1. 安装并启动

已有仓库时，在根目录运行对应安装器：

| 平台 | 安装 | 激活环境 |
|---|---|---|
| macOS 14.2+ | `bash install.sh` | `source .venv/bin/activate` |
| Windows 11 build 20348+ | `.\install.ps1` | `.\.venv\Scripts\Activate.ps1` |

首次安装见 [README](../README.zh-CN.md#桌面快速开始)。安装器创建 Python 3.12 环境并注册检测到的项目客户端；手动安装分别见 [macOS](SETUP-MACOS.md) / [Windows](SETUP-WINDOWS.md)。

```sh
audio-use gateway
```

打开 **<http://127.0.0.1:8765>** 配置并测试至少一家 OpenAI / Gemini Key，可选填写自定义兼容服务器 URL。已有 .env 不必重新复制，环境变量优先于文件配置。

网关同时运行控制台/设备接口与本地 Agent HTTP/SSE；CLI/MCP 使用默认 `127.0.0.1:8767`。仅本机桌面使用可加 `gateway --host 127.0.0.1`；USB 硬件接入另见 [USB 指南](https://github.com/audio-use/audio-use-esp32)。

## 2. 配好音频路由

| 平台 | 抓取声音 | AI 播放到 | 通话应用麦克风 |
|---|---|---|---|
| **macOS** | catap Process Tap | **AudioUse Virtual Sink** | **AudioUse Virtual Mic** |
| **Windows** | WASAPI Application Loopback | **CABLE Input** | **CABLE Output** |

通话应用的扬声器保持正常输出。只将 AI 声音送入 Sink / CABLE Input，不把对方声音回送；无需更改系统默认设备。

- **macOS：**安装器可构建 AudioUse HAL 驱动，需要 Xcode command line tools 和 sudo。安装会重启 CoreAudio，请先结束通话，完成后重开应用。按系统提示授权运行网关的终端/宿主捕获音频。
- **Windows：**单独安装 [VB-CABLE](https://vb-audio.com/Cable/)，按提示重启，再在应用内选择麦克风。记住路由为 **AI → CABLE Input → CABLE Output → 应用**。

## 3. 找到并接入进程

另开一个已激活环境的终端。以下单行命令可在 Bash 或 PowerShell 执行，PID / ENDPOINT_ID / SESSION_ID 均需替换为实际发现或返回的值。

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
```

会议应用可用 `--preset meeting`；Phone / 接力电话可用 `--preset phone`。核对目标进程后启动对应端点：

```sh
# macOS
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
# Windows
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

保存返回的 `endpoint_id`。Windows 确认 `capture_mode: process`；进程采集失败会返回 `process_capture_unavailable`，不会静默回退全系统录音。正常流程不启用 `--allow-system-loopback`。

<details>
<summary><strong>macOS Phone / iPhone 接力电话</strong></summary>

使用 phone preset 查找 **avconferenced**。在应用麦克风菜单中选择 **AudioUse Virtual Mic**（可用时为 FaceTime → Video → Microphone），仅改系统声音输入不足以改变应用选麦。通话时将菜单栏 Microphone Mode 设为 **Standard**，避免 Voice Isolation 抑制 AI 语音。

</details>

## 4. 启动对话、看字幕、发提词

手动拨通或接听测试通话，确认应用选麦，再启动 AI：

```sh
audio-use start --endpoint ENDPOINT_ID --provider openai --no-wait-for-answer --prompt "请简短礼貌地回复测试联系人，每次不超过两句话。" --json
```

通话已接通时使用 `--no-wait-for-answer`；仍在响铃时去掉它，保留接听门控。保存返回的 `session_id` 和 `next_cursor`。

在独立终端持续查看字幕，或增量读取一页：

```sh
audio-use watch SESSION_ID --format ndjson
audio-use read --session SESSION_ID --after-seq 0 --json
```

中途用 **Whisper Nudge** 打断并调整对话方向：

```sh
audio-use nudge --session SESSION_ID --timing now --text "请改口说：时间改为明天下午三点，确认对方是否方便。" --json
```

结合回执、字幕和实际听到的声音确认结果。accepted 表示网关接收了指令，flush_sent 表示已发送清空请求，都不代表远端效果已确认。[回执语义](AGENT-API.md)

## 5. 停止并清理

```sh
audio-use stop --session SESSION_ID --json
audio-use desktop-stop --endpoint ENDPOINT_ID --json
```

**停止 AI 不会挂断应用通话。** 微信拨号、接听与挂断由用户手动操作；桌面端点没有 hardware_hook，audio_call_control 不能替它完成这些操作。

## 交给 Agent 使用

保持网关独立运行，先预览项目注册，再应用：

```sh
audio-use install-agent --client codex --scope project --dry-run
audio-use install-agent --client codex --scope project
```

可将 client 改为 claude / grok；auto 只注册检测到的客户端。安装脚本显式使用 project，而独立 install-agent 默认 user 范围，因此示例保留 `--scope project`。已有客户端配置变更前会创建 .bak。

[SKILL.md](../SKILL.md) 是作业流程源文件；安装器会将其复制到对应客户端目录。手动配置可运行 `audio-use mcp-config --client codex`，stdio 服务通常由客户端启动：`audio-use-mcp --transport stdio`。原 `audio-use mcp --transport stdio` 继续兼容。

MCP 提供 **15 个工具**，涵盖体检、端点/引擎发现、桌面系统麦借用与 Codex Voice 控制、会话、字幕、Nudge、DTMF 与停止。状态和字幕统一由 audio_read 获取。完整工具表、配置路径与传输方式见 [MCP 指南](MCP-SETUP.md)。

> “先检查 Audio Use 是否就绪。我手动在微信给测试联系人拨号，你帮我确认明天下午三点开会，中途把字幕汇报给我，结束后停掉 AI 并释放音频，提醒我手动挂断。”

## 常见问题

| 现象 | 处理 |
|---|---|
| Windows 进程采集不可用 | 核对 build、comtypes 与最新 PID，重新发现目标；不要自动改为全系统录音 |
| macOS silence_warning | 核对实际运行宿主的音频捕获权限，授权后重启宿主 |
| 对方听不到 AI / 有回声 | 检查路由表与应用实际选麦，安装驱动后重开应用 |
| 401 Unauthorized | 检查 AGENT_API_TOKEN 是否冲突；优先共用默认状态文件，勿把 Token 放进命令 |
| 要接入 StickS3 | 用 devices 核对实际 endpoint_id，再选择它；刷机/配网见 [USB 指南](https://github.com/audio-use/audio-use-esp32) |

本地 WAV 默认关闭，仅在参与者知情同意的诊断中开启。TTS / Web Voice Bridge 的 Registry 项仍为 planned，不能用于启动会话。
