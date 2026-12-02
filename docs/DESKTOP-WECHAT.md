# 电脑端接管微信语音 / 腾讯会议 / Zoom 指南（Windows & macOS）

在 Windows 或 macOS 上用 AI 接管**电脑版微信语音、腾讯会议、Zoom、Discord、Teams**，可选原生单进程抓音、物理 StickS3 或旧版虚拟声卡桥——共享同一套 Audio Use 网关、Web 控制台与 Gemini Live / OpenAI Realtime 引擎。

**桌面通话边界：**Audio Use 通过 CLI/MCP 负责实时抓音、AI 语音注入、实时字幕与中途 **Whisper Nudge**。有反自动化风控的 App（尤其微信）请由用户手动点击拨号/接听/挂断，不要自动化点击微信 UI。原生桌面端点的 `hardware_hook: false`，`audio_call_control` 不提供 App 拨号/接听/挂断；`audio-use stop` 只结束 AI 参与。

---

## 方式一：原生单进程抓音 + AudioUse Virtual Audio（macOS 零硬件首选）

已验证的 macOS 零硬件、零回声方案使用 [drivers/macos-virtual-mic/](../drivers/macos-virtual-mic/)。在 macOS 14.2+、Python 3.11+ 的仓库根目录安装依赖，再构建声卡（需 Xcode command line tools）：

```bash
pip install -e ".[gateway,mcp,desktop,macos-capture]"
cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh
```

构建生成 universal **arm64+x86_64 CoreAudio HAL** 插件 `AudioUseVirtualAudio.driver`，通过无锁环形缓冲桥接两台独立设备：

| 设备 | 格式 / Transport | 选择位置 |
|---|---|---|
| **AudioUse Virtual Mic** | 仅输入，1ch / 48 kHz，USB | 微信 4.x / Phone / 会议 App 内的麦克风。 |
| **AudioUse Virtual Sink** | 仅输出，2ch / 48 kHz，USB | `desktop-start --playback-device` / `audio_desktop_start` 的 `playback_device`。 |

安装通过兼容 SIP 的 `sudo killall coreaudiod` 重启音频服务；先结束通话，安装后重新打开通话 App。回到仓库根目录，配置并启动网关（见 [快速指南](QUICKSTART-DESKTOP-AGENT.md)），然后：

```bash
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid <PID> --playback-device "AudioUse Virtual Sink" --json
```

doctor 在 `desktop.virtual_devices` 中以 `driver: "audiouse"` 和 `direction: "input"` / `"output"` 标识 Mic / Sink，两者齐全时显示对应 `routing_hint`。在 App 内明确选 **AudioUse Virtual Mic**，手动拨号/接听后，将返回的 `endpoint_id` 交给 `audio-use start --endpoint <ENDPOINT_ID> --provider openai --no-wait-for-answer --json`。

**选麦过滤与回声：**微信 4.x 与 macOS 接力 Phone 会从麦克风列表过滤 BlackHole 2ch（Transport: Virtual）等虚拟/双向设备及 Aggregate Device（Transport: Unknown），静默回退内建麦克风而产生回声。AudioUse Virtual Mic 可通过原生 App 选麦过滤，不改 Mac 默认扬声器/麦克风。App 扬声器保持正常输出，对方声音走 `catap` 单进程抓音，仅 AI 声音送入 Sink，即可消除声学回声路径；驱动本身不做声学回声消除。

Phone / iPhone 接力电话用 `--preset phone` 选择 **`avconferenced`**，在 App 的麦克风菜单选 **AudioUse Virtual Mic**（可用时在 FaceTime → Video → Microphone），并将通话中的 Microphone Mode 设为 **Standard**。

Windows 11 的原生 **Application Loopback / WASAPI + VB-CABLE** 流程见 [快速指南](QUICKSTART-DESKTOP-AGENT.md)：网关播放到 **CABLE Input**，App 麦克风选 **CABLE Output**。

---

## 方式二：物理 StickS3 免装驱动直插（零虚拟声卡）

适合已经刷好 `bridge` 固件的 **M5Stack StickS3**（已实测 Windows 11 免驱识别为 `耳机 (AudioUse Audio)` + `HID-compliant headset`，错误码 `0`）。

1. 启动网关：`python server.py`（打开 `http://127.0.0.1:8765` 并点击 **启动 AI 通话会话**）；
2. 将 StickS3 插入电脑 USB-C 口，确认 Web 控制台显示 **StickS3: 在线** + **USB 音频: 已挂载**；
3. 在通话软件中切换音频设备：
   - **电脑版微信** → 左下角菜单 → 设置 → 通用/音视频（或直接在微信语音通话界面切换）：
     - 扬声器选 **`耳机 (AudioUse Audio)`**（macOS 为 **`AudioUse Headset`**）
     - 麦克风选 **`耳机 (AudioUse Audio)`**（macOS 为 **`AudioUse Headset`**）
   - **腾讯会议 / Zoom / Teams / Discord**：同样将扬声器与麦克风均选为 `AudioUse` 即可。
4. 拨通或接听语音通话后，AI 自动接管对话；你在浏览器里实时看双边字幕、随时文字提词或发 DTMF。

> **优点**：完全不改系统默认声卡（你电脑放音乐、看视频仍走自己的耳机/音箱，只有微信/会议走 StickS3），且无需安装任何虚拟声卡驱动。

---

## 方式三：旧版纯软件虚拟声卡桥（接受虚拟设备的 App）

不使用原生单进程抓音时，也可以通过 `gateway/desktop_audio_bridge.py` 把两条独立虚拟音频通路直连网关，不经过 Wi-Fi。以下 BlackHole 接法仅适用于接受虚拟设备的 App，不适用于微信 4.x / macOS Phone；这些 App 请用方式一。

### 1. 安装免费双通道虚拟声卡（用于隔离“微信输出”与“微信输入”，防止回声自激）

- **Windows（推荐 VB-Cable + VB-Cable A/B 或 VoiceMeeter）**：
  - 安装 [VB-Audio Virtual Cable](https://vb-audio.com/Cable/)（若只有一个免费 VB-Cable，可用 VB-Cable + 系统闲置音频口，或安装免费的 **VoiceMeeter** 获得 2 条独立虚拟通路 `VoiceMeeter Input/Output` + `VoiceMeeter Aux Input/Output`）。
- **macOS（旧版/替代：开源 BlackHole）**：
  ```bash
  brew install blackhole-2ch blackhole-16ch
  ```
  （`BlackHole 2ch` 专传对方声音给 AI，`BlackHole 16ch` 专传 AI 声音给 App 麦克风，隔离两条通路；须确认 App 接受虚拟麦克风。）

### 2. 安装可选桌面音频依赖并查看设备名

```bash
# 在 gateway 虚拟环境中执行
pip install sounddevice numpy
python desktop_audio_bridge.py --list
```

### 3. 配置微信 / 会议软件与启动桥接

以 **macOS（BlackHole 2ch + BlackHole 16ch，App 接受虚拟设备时）** 为例：
- 通话 App 设置：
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
