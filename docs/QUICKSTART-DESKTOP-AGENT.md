# 桌面通话实测指南（手动拨号 + Audio Use）

本指南面向已经跑通或准备实测 **macOS / Windows 11 桌面微信语音、腾讯会议、Zoom** 的场景：
- **用户** 在有反自动化风控的桌面 App（尤其微信）中手动点击“拨号 / 接听 / 挂断”，不要自动化点击微信 UI；
- **Audio Use（本地常驻 `gateway` + `audio-use` CLI / MCP）** 负责单进程隔离抓音、低延迟虚拟麦注入、实时字幕流与通话中途 **Whisper Nudge** 即时打断改口。

> **隐私与安全原则**
> - 本地 Agent 控制面仅监听 `127.0.0.1:8767`，使用独立随机生成的 Bearer Token（自动保存在仓库外用户目录，不打印到日志）。
> - Windows 11 进程抓音失败时直接返回 `process_capture_unavailable`，**绝不静默回退为全系统录音**。
> - 本地 WAV 调试录音（`AUDIO_DEBUG_WAV`）默认关闭（`0`）。
> - 仅在双方知情同意的通话中使用与测试。

---

## 一、快速启动（macOS / Windows 11 通用 4 步）

### 第 1 步：拉取最新代码并安装环境

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
# 若之前已克隆过（例如家里 Mac 的 ~/audio-use）：
# git pull origin main   # 或 git pull public main
```

创建虚拟环境并按平台安装依赖（**macOS 原生进程抓音 `catap` 需 Python 3.11+；基础 CLI/网关支持 Python 3.10+**）：

- **macOS 14.2+（推荐，免配 Multi-Output）**：
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  pip install -e ".[gateway,mcp,desktop,macos-capture]"
  ```
- **Windows 11（build ≥ 20348，官方 Application Loopback）**：
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  pip install -e ".[gateway,mcp,desktop,windows-capture]"
  ```

### 第 2 步：配置模型 API Key 并启动常驻网关

```bash
cp gateway/.env.example gateway/.env
# 编辑 gateway/.env，填入 OPENAI_API_KEY 和/或 GEMINI_API_KEY（至少填一个）
python gateway/server.py
```

启动后单进程同时监听：
- `0.0.0.0:8765` + `UDP 8766`：人类 Web 控制台（`http://127.0.0.1:8765`）与局域网 StickS3 硬件端点；
- `127.0.0.1:8767`：本地 Agent 控制面（`/v1/*` HTTP + SSE，供 CLI 与 MCP 调用）。

### 第 3 步：运行一句话体检（`doctor --json`）

另开一个终端（激活 `.venv`）运行：

```bash
audio-use doctor --json
```

重点看输出里的 `next_actions`：
- `kind: "agent_executable"`：可直接由你或 Coding Agent 执行的安装命令；未检测到音频路由时，doctor 仍可能建议 BlackHole，微信 4.x / Phone 请优先安装下述 AudioUse 驱动；
- `kind: "human_required"`：必须你手动点一次的步骤（虚拟声卡安装弹窗、macOS 系统音频捕获 TCC 授权、在微信/会议软件里选一次虚拟麦克风）。

安装后，`desktop.virtual_devices` 应列出 `driver: "audiouse"` 的两台设备：Mic 的 `direction: "input"` 与 Sink 的 `direction: "output"`；两者齐全时，`desktop.routing_hint` 会提示 Sink → Mic 路由。体检不验证 App 内实际选麦结果。

### 第 4 步：安装虚拟麦克风（仅需一次，用于把 AI 声音送进通话软件）

- **macOS（已验证零硬件、零回声方案）**：使用仓库内 [AudioUse 虚拟声卡](../drivers/macos-virtual-mic/)（需 Xcode command line tools），从仓库根目录执行：
  ```bash
  cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh
  ```
  - 构建 universal **arm64+x86_64 CoreAudio HAL** 插件 `AudioUseVirtualAudio.driver`，通过无锁环形缓冲连接两台独立设备：**AudioUse Virtual Mic**（仅输入，1ch / 48 kHz，Transport: USB）与 **AudioUse Virtual Sink**（仅输出，2ch / 48 kHz，Transport: USB）。
  - 安装会通过兼容 SIP 的 `sudo killall coreaudiod` 重启音频服务；先结束通话，安装后重新打开通话 App，并在终端回到仓库根目录。
  - 微信 4.x 与 macOS 接力 Phone 会从麦克风列表过滤 BlackHole 2ch（Transport: Virtual）等虚拟/双向设备及 Aggregate Device（Transport: Unknown），静默回退内建麦克风而产生回声。**AudioUse Virtual Mic** 可通过这些原生 App 的选麦过滤。
  - App 内麦克风选 **AudioUse Virtual Mic**，AI 播放选 **AudioUse Virtual Sink**；对方声音由 `catap` 单进程抓取，App 扬声器保持正常输出，不改 Mac 默认扬声器/麦克风，也无需 Multi-Output。只将 AI 声音送入 Sink，即可消除声学回声路径；驱动本身不做声学回声消除。
  - **BlackHole 2ch** 仍可用于接受虚拟设备的 App（旧版/替代方案）：`brew install --cask blackhole-2ch`，AI 播放与 App 麦克风均选它。
- **Windows 11**：安装 **VB-CABLE**（官方下载安装并按提示重启）。
  - **务必牢记方向口诀（绝不能选反）**：
    - 网关播放目标（`--playback-device`）填 **`CABLE Input`**（播放设备）；
    - 微信 / 会议软件的 **麦克风** 选 **`CABLE Output`**（录音设备）。

---

## 二、桌面单进程抓音实测流程（先手工跑通一次再交 AI）

先打开桌面版微信（或腾讯会议），按以下 5 条命令走一遍完整闭环：

### 1. 查找目标进程 PID
```bash
audio-use desktop-targets --preset wechat --json
# 会议软件可用 --preset meeting；macOS 接力电话可用 --preset phone
```

**macOS Phone / iPhone 接力电话（真机验证，`--preset phone`）**：

- 抓音目标进程是 **`avconferenced`**，使用它的 PID 启动端点。
- 仅修改 **系统设置 → 声音 → 输入** 不足以改变接力电话的麦克风；需在 App 的麦克风菜单（可用时为 **FaceTime → Video（视频）→ Microphone（麦克风）**）中明确选择 **AudioUse Virtual Mic**。
- macOS Phone 通话接通后，将菜单栏橙色 **Microphone Mode（麦克风模式）** 从 **Voice Isolation（语音突显）** 切为 **Standard（标准）**，避免 Apple 降噪在 1–2 秒后将虚拟麦中的 AI 语音静音。

### 2. 启动原生单进程隔离端点（抓对方声音 + 向虚拟麦送 AI 声音）
- **macOS**：
  ```bash
  audio-use desktop-start --pid <PID> --playback-device "AudioUse Virtual Sink" --json
  ```
- **Windows 11**：
  ```powershell
  audio-use desktop-start --pid <PID> --playback-device "CABLE Input" --json
  ```
核对返回 JSON：
- 记住返回的 `endpoint_id`；
- Windows 11 确认 `"capture_mode": "process"`（进程隔离成功）。

### 3. 手动拨通或接听电话，启动 AI 语音会话
（已经接通时加 `--no-wait-for-answer` 让 AI 立即进入全双工；正在外呼响铃时去掉该参数启用响铃过滤）：
```bash
audio-use start \
  --endpoint <ENDPOINT_ID> \
  --provider openai \
  --no-wait-for-answer \
  --prompt "你正在替机主接听测试电话，简短礼貌地回复对方，每次不超过两句话。" \
  --json
```
记住返回的 `session_id` 与 `next_cursor`。

### 4. 实时看字幕 & 中途发送 Whisper Nudge 即时打断改口
实时流式看字幕（NDJSON，断线自动带 `Last-Event-ID` 补读）：
```bash
audio-use watch <SESSION_ID> --format ndjson
```
或者增量拉取一页字幕：
```bash
audio-use read --session <SESSION_ID> --after-seq 0 --json
```
**核心亮点实测——通话中途即时耳语改口（`timing=now`）**：
```bash
audio-use nudge \
  --session <SESSION_ID> \
  --timing now \
  --text "立刻跟对方改口说：时间改成明天下午三点，确认一下他方便吗。" \
  --json
```
预期效果：AI 旧话立刻被截断清空，无缝改口按新指示回复。

### 5. 结束 AI 会话并释放桌面音频流
```bash
audio-use stop --session <SESSION_ID> --json
audio-use desktop-stop --endpoint <ENDPOINT_ID> --json
```
> 注意：`audio-use stop` 只停止 AI 语音会话并清空待播缓冲；桌面端点的 `hardware_hook: false`，`audio_call_control` 无法拨号、接听或挂断 App 通话。请在微信/会议窗口手动挂断。

---

## 三、接入 Claude Code / Codex / Cursor（CLI / MCP 音频控制）

### 1. 安装 Skill（让 Agent 学会完整 SOP）
根目录 [SKILL.md](../SKILL.md) 是规范源文件，复制或软链到你所用 Agent 的 Skill 目录即可：

| Agent | Skill 目标目录 |
|---|---|
| **Claude Code** | `.claude/skills/audio-use/SKILL.md` |
| **Codex** | `.agents/skills/audio-use/SKILL.md` |
| **Cursor** | `.cursor/skills/audio-use/SKILL.md` |

### 2. 配置本地薄 MCP Server（推荐 `stdio`）
保证已装 `pip install -e ".[mcp]"`，在 Agent 的 MCP 配置中添加：

```json
{
  "mcpServers": {
    "audio-use": {
      "command": "audio-use",
      "args": ["mcp", "--transport", "stdio"]
    }
  }
}
```

MCP 仅作为无状态控制转发层调用 `127.0.0.1:8767`，**MCP 断开或重启不会中断正在进行的通话**。

当前 11 个工具为：`audio_doctor`、`audio_devices`、`audio_desktop_targets`、`audio_desktop_start`、`audio_desktop_stop`、`audio_start`、`audio_read`、`audio_nudge`、`audio_dtmf`、`audio_stop`、`audio_call_control`。状态与字幕均由 `audio_read` 获取，没有独立的 `audio_status` / `audio_transcript`。macOS 的 `audio_desktop_start` 传 `playback_device="AudioUse Virtual Sink"`。

### 3. 一句话让 Agent 干活示例
> “先用 `audio-use doctor --json` 体检，缺啥能自动装的装好、需要我点的告诉我；准备好之后，我手动在微信给测试联系人拨号，你用 Audio Use 帮我跟对方确认明天下午三点开会，中途把字幕汇报给我，聊完停掉 AI 会话并释放音频流，提醒我手动挂断。”

---

## 四、常见排障速查

| 现象 / 错误 | 原因与处理 |
|---|---|
| Windows 返回 `process_capture_unavailable` | ① 检查系统 build 是否 ≥ 20348（`audio-use doctor --json`）；② 确认已装 `pip install -e ".[windows-capture]"`（`comtypes`）；③ 目标微信/会议重启过导致 PID 变更，重跑 `desktop-targets` 取最新 PID。**绝不要轻易开 `--allow-system-loopback`**（那会抓整台电脑所有声音）。 |
| macOS 抓到的音频 `silence_warning`（连续全零） | macOS 尚未给运行 `gateway/server.py` 的终端/宿主 App 授予 **“系统音频与屏幕录制（Audio Only / System Audio Recording）”** TCC 权限；前往系统设置 → 隐私与安全性授权后重启终端。 |
| `audio-use` 报 `401 Unauthorized` | 检查本机是否设置了冲突的环境变量 `AGENT_API_TOKEN`；清空后让网关与 CLI 共用默认自动生成的本机状态文件（macOS/Linux：`~/.audio-use/agent_token`，Windows：`%LOCALAPPDATA%\audio-use\agent_token`）。 |
| 微信里对方听不到 AI 声音或出现回声 | macOS 确认 `--playback-device` 为 `AudioUse Virtual Sink`，微信麦克风明确选择 `AudioUse Virtual Mic`（勿用被微信 4.x 过滤的 BlackHole / Aggregate Device）；安装后重开 App。Windows 确认播放填 `CABLE Input` 且微信麦克风选 `CABLE Output`。 |
| 已有 StickS3 硬件板子怎么共存？ | 完全共存无冲突！硬件板子照常连 `ws://<LAN-IP>:8765/ws/device` + `UDP 8766`（保持 650ms 稳流），可通过 `audio-use devices --json` 看到并随时用 `--endpoint sticks3` 切换。 |
