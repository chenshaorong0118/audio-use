# 桌面全自动接打电话实测指南（Computer Use + Audio Use）

本指南面向已经跑通或准备实测 **macOS / Windows 11 桌面微信语音、腾讯会议、Zoom** 的场景：
- **Computer Use（Codex / Claude / Cursor 原生桌面操作）** 负责点击“拨号 / 接听 / 挂断”；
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
- `kind: "agent_executable"`：可直接由你或 Coding Agent 执行的安装命令（如 `brew install --cask blackhole-2ch`）；
- `kind: "human_required"`：必须你手动点一次的步骤（虚拟声卡安装弹窗、macOS 系统音频捕获 TCC 授权、在微信/会议软件里选一次虚拟麦克风）。

### 第 4 步：安装虚拟麦克风（仅需一次，用于把 AI 声音送进通话软件）

- **macOS**：安装 **BlackHole 2ch**（`brew install --cask blackhole-2ch`）。
  - 得益于原生 `catap` 单进程抓音，**不再需要手工配置 Multi-Output Device**，你本机扬声器/耳机可照常监听；
  - 只需在微信 / 腾讯会议的音频设置里把 **麦克风** 选为 **`BlackHole 2ch`**。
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

### 2. 启动原生单进程隔离端点（抓对方声音 + 向虚拟麦送 AI 声音）
- **macOS**：
  ```bash
  audio-use desktop-start --pid <PID> --playback-device "BlackHole 2ch" --json
  ```
- **Windows 11**：
  ```powershell
  audio-use desktop-start --pid <PID> --playback-device "CABLE Input" --json
  ```
核对返回 JSON：
- 记住返回的 `endpoint_id`；
- Windows 11 确认 `"capture_mode": "process"`（进程隔离成功）。

### 3. 拨通或接听电话，启动 AI 语音会话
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
> 注意：`audio-use stop` 只停止 AI 语音会话并清空待播缓冲；挂断桌面通话请直接在微信/会议窗口点击挂断（或由 Computer Use 点击）。

---

## 三、接入 Claude Code / Codex / Cursor（全自动接打电话）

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

### 3. 一句话让 Agent 干活示例
> “先用 `audio-use doctor --json` 体检，缺啥能自动装的装好、需要我点的告诉我；准备好之后，用 Computer Use 打开桌面微信给测试联系人打语音电话，同时用 Audio Use 帮我跟对方确认明天下午三点开会，中途把字幕汇报给我，聊完自动停掉会话并挂断。”

---

## 四、常见排障速查

| 现象 / 错误 | 原因与处理 |
|---|---|
| Windows 返回 `process_capture_unavailable` | ① 检查系统 build 是否 ≥ 20348（`audio-use doctor --json`）；② 确认已装 `pip install -e ".[windows-capture]"`（`comtypes`）；③ 目标微信/会议重启过导致 PID 变更，重跑 `desktop-targets` 取最新 PID。**绝不要轻易开 `--allow-system-loopback`**（那会抓整台电脑所有声音）。 |
| macOS 抓到的音频 `silence_warning`（连续全零） | macOS 尚未给运行 `gateway/server.py` 的终端/宿主 App 授予 **“系统音频与屏幕录制（Audio Only / System Audio Recording）”** TCC 权限；前往系统设置 → 隐私与安全性授权后重启终端。 |
| `audio-use` 报 `401 Unauthorized` | 检查本机是否设置了冲突的环境变量 `AGENT_API_TOKEN`；清空后让网关与 CLI 共用默认自动生成的本机状态文件（macOS/Linux：`~/.audio-use/agent_token`，Windows：`%LOCALAPPDATA%\audio-use\agent_token`）。 |
| 微信里对方听不到 AI 声音 | macOS 确认微信麦克风选了 `BlackHole 2ch`；Windows 确认 `--playback-device` 填 `CABLE Input` 且微信麦克风选 `CABLE Output`。 |
| 已有 StickS3 硬件板子怎么共存？ | 完全共存无冲突！硬件板子照常连 `ws://<LAN-IP>:8765/ws/device` + `UDP 8766`（保持 650ms 稳流），可通过 `audio-use devices --json` 看到并随时用 `--endpoint sticks3` 切换。 |
