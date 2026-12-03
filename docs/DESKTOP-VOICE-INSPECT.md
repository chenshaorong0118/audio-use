# Desktop Native Voice 真机诊断与试音指南

本文档用于在不启动 Gateway、不修改系统默认音频设备的前提下，使用 `audio-use desktop-inspect` 验证 Windows / macOS 上 Codex 或 ChatGPT 桌面原生 Voice 的：

1. 外层 Electron 进程树与发声子进程归属；
2. 实际音频会话绑定的输出设备（Render Endpoint / CoreAudio Device）；
3. 进程级捕获的真实 PCM 电平（`rms` / `dbfs` / `audio_state`）；
4. 虚拟麦克风真实输入与防外放可行性。

---

## 一、环境准备

### Windows（需要 Windows 11 或 Windows 10 Build ≥ 20348）

1. 按 `Win+R` 输入 `winver` 确认系统版本号。
2. 安装虚拟声卡 [VB-CABLE](https://vb-audio.com/Cable/)（管理员运行 `VBCABLE_Setup_x64.exe`），安装后重启 Codex / ChatGPT 桌面版。
3. 在仓库根目录安装最小依赖：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[windows-capture]"
```

### macOS（需要 macOS 14.2+ 与 Python 3.11+）

1. 确保已安装自研虚拟音频驱动（`AudioUse Virtual Mic/Sink` 与 `AudioUse Voice Mic/Sink` 两组），详见 `drivers/macos-virtual-mic/README.md`。双桌面 App 路由见 [DESKTOP-VOICE-BRIDGE.md](DESKTOP-VOICE-BRIDGE.md)。
2. 在仓库根目录安装最小依赖：

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[macos-capture]"
```

---

## 二、真机试音四步验收

### 测试 1：进程树捕获与实际输出设备反查

1. 打开 Codex（或 ChatGPT）桌面版，开启原生 Voice，让 AI 持续说一段话（例如：“请用中文慢慢从 1 数到 20”）。
2. 在 AI 正在开口说话时执行：

```powershell
# Windows
.\.venv\Scripts\audio-use.exe desktop-inspect --target Codex --seconds 10
# 若测试独立 ChatGPT 桌面版：
.\.venv\Scripts\audio-use.exe desktop-inspect --target ChatGPT --seconds 10
```

```sh
# macOS
.venv/bin/audio-use desktop-inspect --target Codex --seconds 10
```

> 说明：Windows 的 `OpenAI.Codex` MSIX 包外层进程名为 `ChatGPT.exe`，macOS 的 Codex 外层也在 `ChatGPT.app`（`bundle_id: com.openai.codex`）。`--target Codex` 已自动识别并选中外层 Electron 树根，无需手动查找子进程 PID。若需仅看进程树与音频会话、不启动捕获，可加 `--no-capture`；如需紧凑 NDJSON 输出，可加 `--json`。

**验收要点**：
- `audio_sessions` 中出现目标进程树内的音频会话与对应输出设备；
- 有声期间 `levels` / `summary` 的 `audio_state` 为 `"active_audio"`，`rms` 非零，`dbfs` 高于静音底噪（通常仍为负值；无声时应为 `"all_zero"`）；
- 命令结束或按 `Ctrl+C` 后系统音频恢复正常。

---

### 测试 2：虚拟麦克风真实输入反证（防止静默回退到物理麦）

1. 打开 Codex / ChatGPT 的语音设置，确认是否存在独立**麦克风选择器**和**扬声器选择器**（建议截图）。
2. 将麦克风选择为：
   - Windows：`CABLE Output (VB-Audio Virtual Cable)`
   - macOS：双 App 场景选 `AudioUse Voice Mic`，微信/Phone 保留 `AudioUse Virtual Mic`；单组旧路径仍可单独测试。
   *(若 App 内没有独立麦克风选择器，记录为当前验收阻塞，不修改系统默认输入。)*
3. **反证 A（未回退物理麦）**：开启 Voice，直接对着电脑物理麦克风说话，确认 AI **完全听不到**。
4. **反证 B（虚拟麦真有输入）**：
   - Windows：在「设置 → 系统 → 声音 → 音量合成器」中把浏览器/播放器输出临时改为 `CABLE Input (VB-Audio Virtual Cable)`，播放一段清晰人声，确认 Voice 听懂并回复；
   - macOS：用支持独立输出选择的播放器，往配对的 `AudioUse Voice Sink` 播放清晰人声，确认 Voice 听懂并回复（测试旧组时用 `AudioUse Virtual Sink`）。
   *(测完将浏览器/播放器输出改回默认扬声器。)*

---

### 测试 3：防外放验证

- **Windows**：在 App 扬声器设置或 Windows 音量合成器中，将 Codex / ChatGPT 输出定向到独立的隔离输出设备，**不要点击静音按钮**。该输出不得同时连接任一 App 的麦克风；可用耳机验收无扬声器外放。运行 `desktop-inspect --target Codex --seconds 10`，确认捕获仍为 `active_audio`。
- **macOS**：已接入 `catap` 的 `CATapMuted`（`mute=True`）。让 Voice 持续数数，运行：

  ```sh
  .venv/bin/audio-use desktop-inspect --target Codex --seconds 10 --mute
  # 独立 ChatGPT：
  .venv/bin/audio-use desktop-inspect --target ChatGPT --seconds 10 --mute
  ```

  验收 `mute_capture: true`、`active_audio` 与非零 PCM，同时物理扬声器无外放；结束或 `Ctrl+C` 后确认输出恢复。静音只作用于捕获期间选中的进程输出，不修改系统默认设备，也不靠系统混音器静音。若 `catap` 不支持 `mute=True`，命令会报错，不静默降级。`--mute` 为 macOS 专用；不要与 `--no-capture` 合用来验收静音。该防外放链路已在 macOS 实机配合 Codex 原生 Voice 验证通过。

---

### 测试 4：重启与热插拔稳定性

1. 完全退出并重启 Codex / ChatGPT，确认虚拟麦克风选择是否保留，还是会被重置回默认麦或报错（如 `No microphones found`）。
2. 若有 USB 耳机/扩展坞，拔插一次确认语音设置列表是否异常。

---

## 三、结果回传模板

```text
1. 平台与版本：Win11 Build ____ / macOS ____；测试 App：Codex / ChatGPT（版本 ____）
2. 测试 1（抓音）：是否 active_audio，峰值 rms / dbfs，audio_sessions 输出设备（附完整输出文本）
3. 测试 2（虚拟麦）：是否有独立麦/扬声器选择器（附截图）；对物理麦说话 AI 是否听不到；向虚拟 Sink 放人声 AI 是否回复
4. 测试 3（防外放）：电脑是否无外放且仍能抓到 active_audio（附完整输出文本）
5. 测试 4（稳定性）：重启 App / 热插拔后麦克风设置是否保留
```
