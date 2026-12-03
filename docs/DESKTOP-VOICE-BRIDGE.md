# 双桌面 App 原生 Voice 桥接

`desktop_voice` 是 Gateway 的音频 provider：把通话端音频送入本机
Codex/ChatGPT 原生 Voice 的虚拟麦克风，再把该 App 的进程音频送回通话端。
它无需模型 API key，不代替通话侧 endpoint；原生 Voice 由用户在 App 内启动。
不支持文本 nudge、系统提示词、speak_text 或 DTMF 工具。

## 最小配置

先连接微信/Phone 的通话侧 endpoint，指定其回放设备为组 0 Sink。
向本机已认证的 Agent API `POST /v1/sessions` 发送：

```json
{
  "request_id": "desktop-voice-1",
  "provider": "desktop_voice",
  "options": {
    "target": "Codex",
    "playback_device": "AudioUse Voice Sink",
    "mute_capture": true
  }
}
```

`options` 必须作为对象传入；`target` 与正整数 `pid` 二选一，
`playback_device` 必填（明确的输出设备名称或索引）。`model` 可省略。
默认旁路 `UplinkAGC`，保持通话 PCM；只有 `options.uplink_agc: true` 才启用 AGC。
默认 `wait_for_answer=False`，会话直接进入 live；若显式设置
`wait_for_answer: true`，需等待通话门控。该字段放在顶层，不在 `options` 内。

Windows 将 `playback_device` 改为 Voice 专用 cable 的 **Input（播放端）**，
删除 `mute_capture` 或置 `false`；`mute_capture: true` 仅用于 macOS CATapMuted，
默认值为 `false`。Windows 默认只捕获所选进程树，
`options.allow_system_loopback` 默认为 `false`，双 App 场景保持此值，避免混入对端。
两端均须通过 App 自身选择器指定虚拟麦；本流程不修改系统默认设备。

## macOS：两组 AudioUse 通道

安装与 UID 表见 [驱动 README](../drivers/macos-virtual-mic/README.md)。
组 0 保留微信/Phone 旧路径，组 1 专供桌面 Voice，无需 BlackHole 或用户创建 Aggregate。

```text
微信/Phone 对端声音 → 通话端进程捕获 → Gateway uplink
  → desktop_voice 播放 → AudioUse Voice Sink → ring[1]
  → AudioUse Voice Mic → Codex/ChatGPT 麦克风

Codex/ChatGPT 回答 → 进程树捕获 + CATapMuted → Gateway downlink
  → 通话端播放 → AudioUse Virtual Sink → ring[0]
  → AudioUse Virtual Mic → 微信/Phone 麦克风
```

HAL 两块 ring 不互读、不互写，四设备的音量/静音/缓冲与运行计数各自独立；
重启 Voice Mic 只丢弃组 1 积压。共享 48 kHz 时钟不共享音频。
这提供驱动内部的零串音路由，不是声学回声消除，也不代表物理 USB 硬件。
App 自身扬声器输出不得指向两条麦克风注入 Sink，避免绕过 Gateway 形成回路。

provider 的 `mute_capture: true` 在捕获 Voice 输出时启用 CATapMuted，
保留捕获 PCM 并抑制外放；后端支持 `mute=True` 的捕获路径可同样使用。
当前通话侧启动 API 尚未暴露 mute，微信/Phone 侧先使用独立耳机/监听输出；
不能据此宣称两端已自动静音。独立试音命令见
[DESKTOP-VOICE-INSPECT.md](DESKTOP-VOICE-INSPECT.md)。

## Windows：两条独立虚拟声卡 / VB-CABLE

准备两个独立 cable（下图以 CABLE 与 CABLE-B 为例，以实际安装名称为准）：

```text
微信对端声音 → 微信进程捕获 → Gateway uplink
  → desktop_voice 播放 → CABLE-B Input → CABLE-B Output → Voice 麦克风
Voice 回答 → Voice 进程树捕获 → Gateway downlink
  → 通话端播放 → CABLE Input → CABLE Output → 微信麦克风
```

VB-CABLE 的 **Input 是播放端，Output 是录音端**。两个 App 自身的扬声器
输出需定向到独立耳机/监听输出，不得送进以上任一麦克风注入 cable。
若要求完全无外放，需额外隔离的静默 render 输出，不应复用这两条注入通道。
不要使用系统混音器静音来代替隔离；Windows 此捕获路径不支持 CATapMuted。

## 当前验证边界

已在 macOS 实机完成以下全链路验证：

- **Python 全量单元测试**：`agent/tests` 86/86 通过（含四设备 `doctor`、`desktop-inspect` 与根进程选择），`gateway/tests` 261/261 通过（含 `desktop_voice` provider 配置、生命周期、默认 AGC 旁路、门控与 `CATapMuted` 捕获）。
- **macOS 双通道组 HAL 驱动**：`./drivers/macos-virtual-mic/build.sh` 通过（`-Wall -Wextra -Werror` 编译、`test_ring`、`test_driver` 双组串音隔离与单组重启、通用二进制签名），安装后 `audio-use doctor` 已识别全部 4 个设备（`AudioUse Virtual Mic/Sink` 与 `AudioUse Voice Mic/Sink`）。
- **Codex / ChatGPT 原生 Voice 捕获与 `CATapMuted` 防外放**：实测 `--target Codex` 普通捕获（`500/497` 非零帧，`-26.56 dBFS`）与 `--mute` 捕获（`499/499` 非零帧，`-25.78 dBFS`），确认捕获期间扬声器外放被静音、结束后立即恢复。
- **虚拟麦接受度与输入反证**：Codex App 内独立麦克风选择器支持选定 `AudioUse Voice Mic`；对物理麦说话 Codex 完全听不到，向 `AudioUse Voice Sink` 注入语音后 Codex 正常听懂并回复。
- **macOS 双 App 全双工双向通话**：实测 **微信 ↔ Codex 原生 Voice** 与 **macOS 电话（`avconferenced`）↔ Codex 原生 Voice** 多轮实时双向对话，双向稳锁 `50.0 fps`（`fail=0`、`flush=0`），零串音零回声。

待验收项：

- Windows 双 VB-CABLE 端到端双向实时桥接通话；
- App 重启与外设热插拔后的长期稳定性验收。
