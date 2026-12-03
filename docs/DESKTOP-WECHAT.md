# 桌面音频路由

Audio Use 的桌面路径由两部分组成：**抓取通话应用的声音**，再**将 AI 语音送进应用麦克风**。这两条音频通路应彼此分开。

默认使用 macOS / Windows 原生进程抓音。USB 耳麦与旧版 Windows 音频桥保留为可选路径，共享同一网关和语音引擎。macOS 微信 4.2 / Phone 的测试配置已真机通过；Windows 原生通话仍待验收。[平台证据](PROJECT-STATUS.md)

## macOS：Process Tap + AudioUse Virtual Audio

先按 [macOS 指南](SETUP-MACOS.md)安装并启动网关，再在通话应用中选择：

| 音频方向 | 路由 |
|---|---|
| 对方 → AI | catap 抓取指定进程 |
| AI → 对方 | **AudioUse Virtual Sink → AudioUse Virtual Mic → 应用麦克风** |
| 应用扬声器 | 保持原来的输出设备 |

无需更改系统默认扬声器/麦克风或创建 Multi-Output。只将 AI 声音送入 Sink，驱动不承担声学回声消除。

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
```

将 PID 换成发现的目标，保存 endpoint_id。Phone / 接力电话用 phone preset 查找 **avconferenced**，应用内选择 Virtual Mic，Microphone Mode 使用 **Standard**。驱动、权限和安装后的检查见[平台指南](SETUP-MACOS.md)。

## Windows：WASAPI + VB-CABLE

先按 [Windows 指南](SETUP-WINDOWS.md)安装平台依赖与 VB-CABLE，再选择：

| 音频方向 | 路由 |
|---|---|
| 对方 → AI | WASAPI Application Loopback 抓取指定进程树 |
| AI → 对方 | **CABLE Input → CABLE Output → 应用麦克风** |
| 应用扬声器 | 保持原来的输出设备 |

```powershell
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

核对 capture_mode=process。不要将对方声音送进 CABLE Input；无需修改系统默认设备。采集失败返回 process_capture_unavailable，不会静默回退全系统录音。

## 会话控制

端点启动后，用返回的 ID 绑定会话。通话已接通时可运行：

```sh
audio-use start --endpoint ENDPOINT_ID --provider openai --no-wait-for-answer --json
```

字幕、Whisper Nudge、stop 与 desktop-stop 的完整示例见[桌面快速开始](QUICKSTART-DESKTOP-AGENT.md)。微信拨号、接听、挂断由用户手动操作；停止 AI 不会挂断应用通话，桌面端点也不提供硬件 hook。

## 可选：USB 耳麦端点

已配网的 StickS3 可作为 USB 耳麦插入通话主机。将应用扬声器和麦克风都设为 **AudioUse Headset**（Windows 显示名可能带“耳机”前缀或历史 AudioUse Audio 名称），在网关中选择其实际端点，确认路由后启动会话。

此路径不安装桌面虚拟声卡，也不更改系统默认设备。五种固件、下载、刷写与配网见 [USB / 移动端点指南](SETUP-USB-ENDPOINT.md)。已验证的 USB 枚举/测试音与 iPhone 通话结果各有适用范围，不能据此推定所有桌面应用已通过。

<details>
<summary><strong>兼容已有 Windows 双通道音频桥</strong></summary>

已有 VoiceMeeter 双通道环境可继续使用 `gateway/desktop_audio_bridge.py`。原生 WASAPI 路线不需要此桥。

| 位置 | 示例设备 |
|---|---|
| 应用扬声器 | VoiceMeeter Input |
| 桥接采集 | VoiceMeeter Output |
| 桥接 AI 播放 | VoiceMeeter Aux Input |
| 应用麦克风 | VoiceMeeter Aux Output |

在仓库根目录已激活的环境中执行：

```powershell
pip install sounddevice numpy
python gateway/desktop_audio_bridge.py --list
python gateway/desktop_audio_bridge.py --in "VoiceMeeter Output" --out "VoiceMeeter Aux Input" --url ws://127.0.0.1:8765/ws/device
```

保持两个方向隔离。旧 UI 可能将 desktop-virtual-audio 显示为“StickS3 在线”；这只是兼容显示名。以实际 endpoint_id 与能力发现为准，不推定存在物理板子、hardware_hook 或播放完成回执。

</details>
