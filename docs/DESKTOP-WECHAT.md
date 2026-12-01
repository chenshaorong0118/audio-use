# 电脑端接管微信语音 / 腾讯会议 / Zoom 指南（Windows & macOS）

在 Windows 或 macOS 上用 AI 接管**电脑版微信语音、腾讯会议、Zoom、Discord、Teams**，提供两种开箱即用的接法——共享同一套 CallStick 网关、Web 控制台与 Gemini Live / OpenAI Realtime 引擎。

---

## 方式一：物理 StickS3 免装驱动直插（最简单，零虚拟声卡）

适合已经刷好 `bridge` 固件的 **M5Stack StickS3**（已实测 Windows 11 免驱识别为 `耳机 (CallStick Audio)` + `HID-compliant headset`，错误码 `0`）。

1. 启动网关：`python server.py`（打开 `http://127.0.0.1:8765` 并点击 **启动 AI 通话会话**）；
2. 将 StickS3 插入电脑 USB-C 口，确认 Web 控制台显示 **StickS3: 在线** + **USB 音频: 已挂载**；
3. 在通话软件中切换音频设备：
   - **电脑版微信** → 左下角菜单 → 设置 → 通用/音视频（或直接在微信语音通话界面切换）：
     - 扬声器选 **`耳机 (CallStick Audio)`**（macOS 为 **`CallStick AI Headset`**）
     - 麦克风选 **`耳机 (CallStick Audio)`**（macOS 为 **`CallStick AI Headset`**）
   - **腾讯会议 / Zoom / Teams / Discord**：同样将扬声器与麦克风均选为 `CallStick` 即可。
4. 拨通或接听语音通话后，AI 自动接管对话；你在浏览器里实时看双边字幕、随时文字提词或发 DTMF。

> **优点**：完全不改系统默认声卡（你电脑放音乐、看视频仍走自己的耳机/音箱，只有微信/会议走 StickS3），且无需安装任何虚拟声卡驱动。

---

## 方式二：纯软件零硬件模式（不插板子，用电脑虚拟声卡直连网关）

如果手边没带 StickS3，也可以在电脑上直接通过 `gateway/desktop_audio_bridge.py` 把虚拟声卡直连到 CallStick 网关（延迟更低，不经过 Wi-Fi）。

### 1. 安装免费双通道虚拟声卡（用于隔离“微信输出”与“微信输入”，防止回声自激）

- **Windows（推荐 VB-Cable + VB-Cable A/B 或 VoiceMeeter）**：
  - 安装 [VB-Audio Virtual Cable](https://vb-audio.com/Cable/)（若只有一个免费 VB-Cable，可用 VB-Cable + 系统闲置音频口，或安装免费的 **VoiceMeeter** 获得 2 条独立虚拟通路 `VoiceMeeter Input/Output` + `VoiceMeeter Aux Input/Output`）。
- **macOS（推荐开源 BlackHole）**：
  ```bash
  brew install blackhole-2ch blackhole-16ch
  ```
  （`BlackHole 2ch` 专传微信对方声音给 AI，`BlackHole 16ch` 专传 AI 声音给微信麦克风，彻底隔离零回声！）

### 2. 安装可选桌面音频依赖并查看设备名

```bash
# 在 gateway 虚拟环境中执行
pip install sounddevice numpy
python desktop_audio_bridge.py --list
```

### 3. 配置微信 / 会议软件与启动桥接

以 **macOS（BlackHole 2ch + BlackHole 16ch）** 为例：
- 微信 / 腾讯会议设置：
  - **扬声器（对方声音出去）** → `BlackHole 2ch`
  - **麦克风（AI 声音进去）** → `BlackHole 16ch`
- 启动桌面音频桥接：
  ```bash
  python desktop_audio_bridge.py --in "BlackHole 2ch" --out "BlackHole 16ch" --url ws://127.0.0.1:8765/ws/device
  ```

以 **Windows（VoiceMeeter 双通道）** 为例：
- 微信 / 腾讯会议设置：
  - **扬声器** → `VoiceMeeter Input`
  - **麦克风** → `VoiceMeeter Aux Output`
- 启动桌面音频桥接：
  ```powershell
  python desktop_audio_bridge.py --in "VoiceMeeter Output" --out "VoiceMeeter Aux Input" --url ws://127.0.0.1:8765/ws/device
  ```

启动后，Web 控制台顶部会显示 **`StickS3: 在线`**（`desktop-virtual-audio`），其余所有功能（切换 Gemini Live / OpenAI Realtime、实时字幕、文字提词、DTMF）与硬件 StickS3 完全一致！
