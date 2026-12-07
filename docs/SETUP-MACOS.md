# macOS 安装指南

用 **catap Process Tap** 抓取指定应用的声音，再通过 **AudioUse Virtual Sink → Virtual Mic** 把 AI 语音送回通话。应用扬声器保持正常输出，无需改动系统默认音频设备。

已测试配置中的微信 4.2 / Phone 通话通过；其他主机与应用版本仍需验证。[完整平台状态](PROJECT-STATUS.md)

## 安装与启动

需要 macOS **14.2+**、Xcode command line tools。安装器使用 Python **3.12**；手动安装时，catap 要求 Python **3.11+**。

已有仓库时，在根目录运行：

```bash
bash install.sh
source .venv/bin/activate
audio-use gateway
```

首次安装也可使用 [README 的一行命令](../README.zh-CN.md#桌面快速开始)。安装器会注册检测到的项目客户端，并在具备构建工具时尝试安装虚拟声卡。驱动安装需要 sudo，会重启 CoreAudio，请先结束通话，完成后重新打开通话应用。

打开 **<http://127.0.0.1:8765>**，配置并测试 OpenAI 或 Gemini Key，可选填写自定义兼容服务器 URL。已有 `gateway/.env` 无需重新复制；进程环境变量优先于文件配置。

<details>
<summary><strong>手动安装与可选参数</strong></summary>

在仓库根目录使用同一套虚拟环境：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[macos]"
(cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh)
audio-use gateway
```

模块化 `.[gateway,mcp,desktop,macos-capture]` 仍可使用。安装器的 `--skip-driver` 跳过驱动安装，`--skip-agent` 跳过客户端注册。也可从根目录运行 `python gateway/server.py`。仅本机使用时，`audio-use gateway --host 127.0.0.1` 可将控制台监听限制在本机。

</details>

## 音频路由

| 位置 | 选择 |
|---|---|
| 微信 / Phone / 会议应用的麦克风 | **AudioUse Virtual Mic** |
| Audio Use 的 AI 播放设备 | **AudioUse Virtual Sink** |
| 通话应用的扬声器 | 保持原来的耳机或音箱 |
| 对方声音 | 由 catap 抓取指定进程 |

AudioUse 虚拟声卡是 universal arm64+x86_64 CoreAudio HAL 插件，安装在 `/Library/Audio/Plug-Ins/HAL/`。Sink 为 2ch / 48 kHz 输出，Mic 为 1ch / 48 kHz 输入；两者通过环形缓冲连接。只将 AI 语音送入 Sink，可隔离回声路径；驱动本身不做声学回声消除。无需 Multi-Output。

当前为本地 ad-hoc 签名构建，签名/公证分发尚待完成。[驱动说明](../drivers/macos-virtual-mic/README.md)

## 接入桌面端点

在另一个已激活环境的终端运行：

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
```

将 PID 替换为发现结果，保存返回的 `endpoint_id`。会话启动、字幕、Nudge 和释放端点见[桌面快速开始](QUICKSTART-DESKTOP-AGENT.md)；客户端注册见 [MCP 指南](MCP-SETUP.md)。

Doctor 会在 `desktop.virtual_devices` 中以 `driver: "audiouse"`、input/output 方向标识设备对。设备存在后，仍需在通话应用内明确选中 Virtual Mic。

## 权限与 Phone / 接力电话

- 按系统提示，为运行网关的终端/宿主授予音频捕获权限。系统设置中的名称随 macOS 版本不同，通常位于“隐私与安全性”的音频/屏幕录制项目；请求麦克风权限时也需授权。
- Phone / iPhone 接力电话使用 `--preset phone` 查找 **avconferenced**。
- 在应用麦克风菜单选择 **AudioUse Virtual Mic**；可用时，入口为 FaceTime → Video → Microphone。只修改系统声音输入不足以改变应用选麦。
- 通话时把 Microphone Mode 设为 **Standard**，避免 Voice Isolation 抑制虚拟麦中的 AI 语音。

微信拨号、接听和挂断由用户手动操作。`audio-use stop` 只结束 AI 会话；通话结束后再用 `desktop-stop` 释放端点。

## 排障与诊断

| 现象 | 检查 |
|---|---|
| 连续全零帧 / silence_warning | 核对实际运行宿主的 TCC 权限，授权后重启宿主 |
| 对方听不到 AI | 应用麦克风选 Virtual Mic，网关播放选 Virtual Sink；安装后重开应用 |
| 回声 | 对方声音不要送入 Sink；应用扬声器保持正常输出 |
| Phone 中 AI 语音被压低或静音 | 核对 Microphone Mode 是否为 Standard |

WAV 默认关闭。仅排障时设置 `AUDIO_DEBUG_WAV=1`；`AUDIO_USE_DISABLE_LOGS=1` 禁用 JSONL/WAV 文件创建。从 `gateway/` 分析日志：

```bash
python analyze_call.py
# 指定文件：python analyze_call.py logs/CALL_FILE.jsonl
```

`/api/metrics` 提供实时指标。`tx_fail=0` 不等于 UDP 零丢包；录音与日志在参与者知情同意下于本地管理。

## 可选 USB / iPhone 路径

固件下载、刷写、SoftAP 配网与 ESP-IDF 构建由独立的 [audio-use-esp32 仓库](https://github.com/audio-use/audio-use-esp32)维护。原生桌面流程不需要刷机或配置板子。

既有 USB 证据继续保留：Mac 免驱枚举；2 秒 tone440 **64000/64000 B、peak 8000、440 Hz**；400 ms 全双工回环 **peak 9999/10000、660 Hz、0 dropouts**。已测试 iPhone 路径的 **165 秒、0 断连、0 tx_fail、0 削波**记录与适用范围也在该指南中。
