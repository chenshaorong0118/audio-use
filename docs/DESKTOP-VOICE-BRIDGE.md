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

相关单元测试已通过：Agent 全套 85 项（含四设备 doctor），
`desktop_voice` provider 17 项（配置、生命周期、默认 AGC 旁路与门控）。
Gateway 全套运行 261 项，有 7 项失败；还原到 HEAD 的原版 `doctor.py`
在内存中重跑，同样复现这 7 项：1 项缺依赖测试未屏蔽 Windows `comtypes`，
以及 nudge/pacer 的 6 项毫秒级时序断言。因此不宣称完整测试套件全绿。
C 接口测试新增双信号隔离、
单组重启与独立增益/静音断言。本批次在 Windows 未运行 macOS
`clang` / `build.sh`；在 Mac 仓库根目录执行：

```sh
./drivers/macos-virtual-mic/build.sh
# 编译与 C 测试通过，结束现有音频会话后再安装：
./drivers/macos-virtual-mic/install.sh
.venv/bin/python -m agent.cli doctor
```

Mac 实机编译、安装后的设备枚举/App 接受度、CATapMuted 外放抑制，
以及 Windows/macOS 双端真机双向通话、重启/热插拔后的零回声，均待验收。
