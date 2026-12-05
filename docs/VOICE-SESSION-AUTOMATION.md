# 全自动拉取语音会话：调研结论与后续路线

> 整理日期：2026-12-04（基于 `audio-use` `main` 分支 `a4c8d72` 及本机 macOS 27.3 实测结果）

## 1. 背景与目标

本轮工作的核心目标是打通「Agent（如 Codex）通过 Audio Use 操控真实电话 / 微信通话，并对接实时语音能力」的闭环，同时解决三个实战痛点：

1. **避免拨号残留**：杜绝通话结束后 macOS 仍遗留「待拨打出去」系统弹窗。
2. **提升耳语与控制面可靠性**：修掉单轮耳语失效问题，并让 Agent 能通过 MCP/CLI 控制桌面语音桥接。
3. **探索全自动拉起第三方 / 原生语音会话**：梳理免 API Key 订阅语音与原生协议语音的真实边界，确定明天开工的最优路线。

---

## 2. 本轮已落地并验证的能力（`10ec3dc`、`a4c8d72`）

### 2.1 修复“待拨打出去”孤儿弹窗与通话控制细节（`10ec3dc`）
- **根因定位（来自 `call-20261203-234004-040879.jsonl` 与 Codex 会话复盘）**：
  - `audio_dial_prepare(launch=True)` 在 macOS 上执行 `open tel:...`，弹出的是系统通知/浮层确认横幅，**不在** `电话` App（`com.apple.mobilephone`）主窗口的 Accessibility 树内。
  - 调用方 Agent 检查 `电话` 主窗口树未见变化，误判 `open tel:` 未生效，遂又用 Computer Use 在 `电话` App 内直接点呼叫，甚至在已接通后再次补点，导致最初的 `tel:` 待呼叫确认一直残留在系统层。
- **已落地修复**：
  - [agent/dialer.py](../agent/dialer.py)：为 `prepare_dial(..., launch=True)` 增加线程安全的 60 秒同 `(channel, uri)` 防重冷却，重复调用返回 `launched=False, already_launched=True, duplicate_launch_suppressed=True`。
  - [agent/mcp_server.py](../agent/mcp_server.py) & [SKILL.md](../SKILL.md)：写明 macOS **单路径拨号规则**（走 `launch=True` 确认系统横幅，或 `launch=False` 配合 App 内直拨，二者禁止混用；`gate_state == "open"` 后禁止补点）。
  - [gateway/providers/openai_realtime.py](../gateway/providers/openai_realtime.py)：修复 `scope="next_turn"` 耳语在长静音后容易被忽略的问题——除 `response.instructions` 外同步插入带 `item_id` 的临时 `user` 项，并在 `response.done` 后自动 `conversation.item.delete`。
  - [gateway/protocol.py](../gateway/protocol.py)：自动归一化常见 BCP-47 语言标签（如 `zh-CN` / `zh-TW` → `zh`，`en-US` → `en`）。
- **真机日志核查留档**：
  - 核实桌面端 `_DESKTOP_TARGET_LEAD_MS = 90.0 ms`，实测 `tx_fps = 50.0`（单帧发送均值 `0.67 ms`）。
  - 日志中 `pacer_q_max_ms` 达 4.5–7.6 s 系 OpenAI Realtime 以 4 倍速突发下发整句音频时的正常稳速排队，并非播放卡死；通话中体感延时与中文转写偏差主要来自 OpenAI 端 `semantic_vad`、跨境网络 RTT 以及 `gpt-4o-mini-transcribe` 处理窄带电话音。

### 2.2 补齐桌面 Voice 桥接控制面（`10ec3dc` + `a4c8d72`）
- **系统默认麦借用与自动还原**：
  - 在 Agent API（[gateway/agent_api.py](../gateway/agent_api.py) `GET/POST /v1/desktop/system-input`）、CLI（`audio-use desktop-system-input`）与 MCP（`audio_desktop_system_input`，MCP 工具总数增至 14 个）完整暴露 macOS 默认输入借用接口（`status` / `voice_mic` / `restore`）。
  - `DesktopVoiceBridgeProvider.stop()` 在 `finally` 中自动调用 `system_input_manager.restore_if_borrowed()`，异常退出或挂断都会还原物理麦克风。
- **目标进程上线等待**：
  - `desktop_voice` 新增 `wait_for_target_s`（0–15 s，0.25 s 轮询），解决刚点开 Voice App 时 CoreAudio 进程尚未注册即报错的竞态问题。
- **方案 A：桌面 Voice 通用本地 TTS 简报 / 语音耳语（`a4c8d72`）**：
  - 新增 [gateway/providers/local_tts.py](../gateway/providers/local_tts.py)：macOS 走 `/usr/bin/say` 无 shell 拼接生成 16 kHz mono PCM16（Windows 提供 PowerShell 兜底），字符硬上限 1000。
  - 在 [gateway/providers/desktop_voice_bridge.py](../gateway/providers/desktop_voice_bridge.py) 接入统一的 `audio_nudge`（`scope="next_turn"`）与可选 `options.speak_prompt=True`：按 640 字节 / 20 ms（50 fps）稳速注入 `AudioUse Voice Sink`，尾部补 200 ms 静音触发对方 VAD，播报期间自动压掉电话来话，支持新耳语抢占与 `stop()` 立即取消。
  - **清晰边界**：本地 TTS 仅适合 1–2 句短简报或通话中途短耳语（3–8 秒），**不适合**替代超长文本 Prompt。

### 2.3 主机全套验证结果
- `agent/tests`：**94 / 94** 通过（含真实 FastMCP 闭环测试）
- `gateway/tests`：**295 / 295** 通过（含真实 socket `DualServerTests` 与新增 22 项 `local_tts` / `desktop_voice` 测试）
- `node gateway/tests/ui_state_test.js`：**5 / 5 组** 通过
- 本机 `/usr/bin/say` 16 kHz 中文合成实测通过（`239,836 bytes`, `7.49 s`, `rms=3936.9`, `peak=22243`）

---

## 3. 全自动拉取语音会话：本机实测与三条技术路线

### 3.1 本机实测事实（不靠猜测）

1. **Codex App Server 原生实验实时语音接口（`codex 0.172.0` 实测）**
   - 协议导出目录（`/private/tmp/audio-use-codex-protocol-20261204/v2/ThreadRealtime*.json`）确认存在完整接口：`thread/realtime/start`、`appendAudio`、`appendText`、`stop`，以及 `outputAudioDelta`、`transcriptDelta` 等通知；`start` 支持 `transport={"type": "websocket"}`、`prompt`、`realtimeStartInstructions`、`includeStartupContext` 及 V3 `initialItems`。
   - **实连探针结果**：通过 `codex app-server --stdio` 携带 `capabilities.experimentalApi=true` 完成 `initialize` → `thread/start(ephemeral=true)` → `thread/realtime/start`，分别测试 `v1`（`voice="sol"`）、`v2`、`v3`，**在本机 ChatGPT 订阅登录态下全部返回**：
     ```text
     thread/realtime/error: realtime conversation requires API key auth
     ```
   - **结论**：`codex app-server` **无法**用 ChatGPT Plus 订阅免费拉起语音；只有走 `OPENAI_API_KEY` 计费时，才可作为「零 UI + 完整 Codex 线程/工具链」的原生适配器路线。

2. **本机桌面端语音 App 自动化入口核查**
   - `/Applications/ChatGPT.app`（`com.openai.codex`，URL scheme：`codex`）：`appintents=False`，无 AppleScript 字典（`sdef=[]`）。
   - `/Applications/Doubao.app`（`com.bot.pc.doubao`，URL scheme：`doubaoapp`）：`appintents=False`，无 AppleScript 字典（`sdef=[]`）。
   - **结论**：闭源桌面端没有官方无界面启动语音的接口，自动化拉起只能依赖快捷键或 Computer Use UI 点击，脆弱性天然高于协议和网页 DOM。

### 3.2 三条全自动拉起路线对比

| 路线 | 覆盖对象 | 麦克风隔离 | 长文本 Prompt / 文本耳语 | 自动化稳定性 | 费用 / 边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **路线 1：独立托管浏览器 + Web Voice Bridge**（免 API Key 首选） | ChatGPT Web、豆包网页版、Gemini Live、AI Studio 等 | **极佳**：独立 Chrome `--user-data-dir` + `root_pid` `CATapMuted` 抓音；通过 CDP 锁定 `AudioUse Voice Mic`，**不动系统默认麦** | **极佳**：先往网页输入框发长文字背景，再点开网页语音；还可顺手读 DOM 字幕 | **高**：网页 DOM 远稳于系统 AX 树；首次需人工登录一次（不绕过登录/人机验证） | 复用网页订阅/免费额度；各站点需维护极薄选择器配方 |
| **路线 2：桌面端快捷键 / CUA + `desktop_voice`**（已有底座） | ChatGPT.app（Codex Desktop）、Doubao.app | 中等：需借用 macOS 系统默认输入至 `AudioUse Voice Mic`（已支持自动还原） | 有限：有聊天框的先打字；纯通话窗靠方案 A 本地 TTS 短指令 | 半自动最稳；全自动点击易受焦点/改版影响 | 复用桌面端订阅，无 API Key 费用 |
| **路线 3：原生协议适配器 `codex_realtime`** | `codex app-server --stdio` | **极佳**：纯协议 PCM 流，无虚拟语音麦、无浏览器 | **极佳**：原生 `prompt` + `appendText` + 完整 Codex 线程与工具链 | **最高**：零 UI、零点击 | 强制 `OPENAI_API_KEY` 按量计费，且接口标为 `EXPERIMENTAL` |

---

## 4. 路线 1（独立托管浏览器 Web Voice Bridge）核心设计草图

这也是 Audio Use [registry.py](../gateway/providers/registry.py) 中预留的 `web_bridge` 真正落地的最小闭环架构：

1. **托管专用浏览器实例**
   - Audio Use 拉起独立 Chrome：`--user-data-dir=~/.audio-use/web-voice-profile` + `--remote-debugging-port=<loopback_port>`，记录其 `root_pid`。
   - 仅在首次使用或登录态过期时弹出可见窗口由用户亲自登录（严格遵守不绕过 CAPTCHA / 风控边界），登录 Cookie 持久保留。
2. **零侵入音频路由**
   - **出站到网页（给 AI 听）**：通过 CDP `Page.addScriptToEvaluateOnNewDocument` 在该专用浏览器中将 `getUserMedia` 的音频输入锁定为 label 匹配的 `AudioUse Voice Mic`（不碰系统默认麦克风）。
   - **入站抓网页（AI 说话声）**：直接复用 `DesktopVoiceBridgeProvider(pid=root_pid, playback_device="AudioUse Voice Sink", mute_capture=True)`，用 `CATapMuted` 只抓这个专用浏览器进程树，彻底隔离日常 Chrome 标签页。
3. **可插拔站点配方（Site Recipes）**
   - 每个目标站点（如豆包网页版 / ChatGPT Web / Gemini Live）只维护一份薄配方：`url`、登录检测、可选长文本输入框发送、语音按钮启动、挂断/关闭标签页、可选 DOM 字幕抓取。

---

## 5. 明日继续计划

- **Step 1（优先推进路线 1 MVP）**：选定第一个目标网页语音（**豆包网页版 / ChatGPT Web / Gemini Live** 三选一），先打通最小验证闭环：
  - 独立 Chrome 启动并获取 `root_pid`
  - CDP 自动绑定 `AudioUse Voice Mic`（不改系统默认麦）
  - `CATapMuted` 仅抓该 `root_pid` 双向通话不串日常浏览器声音
- **Step 2（真机复测今日修复）**：用 `main` 最新代码复测一次 macOS Phone 通话，确认：
  - 单路径拨号不再残留「待拨打出去」弹窗
  - OpenAI Realtime `scope="next_turn"` 道别耳语稳定生效
- **Step 3（按需验证路线 3）**：如需「语音背后带 Codex 工具链」，用 `gateway/.env` 中的 `OPENAI_API_KEY` 跑一次 10 秒 `codex app-server` `thread/realtime/start` 实连探针，确认 `outputAudioDelta` 采样率与上下文延续后再决定是否实现 `provider="codex_realtime"`。

## 6. macOS Codex Desktop 同线程 Voice 自启动

### app.asar 源码调研与已有真机验证记录

以下记录本次实现所依据的前期 `app.asar` 调研和真机验证结论；4.3 ms 是已有测量记录，不是每台机器的延迟保证，也不代表本次构建重新执行了真实通话：

- **Ctrl+Shift+V 启动始终新建线程**，不能用于当前文本线程的 Voice 自启动。在已存在活动 Voice 时可用于挂断；空闲时发送会意外新建 Voice，因此 stop 必须先查找 `停止语音聊天` / `Stop voice chat`。
- `codex://threads/<UUID>` 可定位已有线程；追加 `?prompt=...` 只是 **prefill**，不会提交文本，也不会启动 Voice。
- **`composer_button_existing_thread`** 路径已做 AXButton 真机验证：点击已有线程 composer 的 `开启语音聊天` / `Start voice chat` / `Start new voice chat` 按钮可启动 Voice 并继承该线程上下文，随后使用 **Ctrl+Shift+V 挂断**。反向 DFS（`children.reversed()`，最大深度 40）优先命中右下角 composer，已有搜索测量为 **4.3 ms**。

### 落地接口与顺序

原生实现位于 [codex_voice_helper.swift](../drivers/macos-codex-voice/codex_voice_helper.swift)，执行 `./drivers/macos-codex-voice/build.sh` 可复现构建（产物不入库）。Python [codex_voice.py](../agent/codex_voice.py) 暴露 status/start/stop，CLI 对应 `audio-use codex-voice status|start|stop`，MCP 新增 `audio_codex_voice`，当前共 **15 个工具**。需要 macOS Accessibility 授权。

`audio_codex_voice` 与 CLI 现默认经认证的 `POST /v1/desktop/codex-voice` 调用：由本机 host gateway 通过 `asyncio.to_thread` 执行原生 helper。此前 Codex Desktop 的沙箱 MCP 子进程直接启动 helper，继承该进程的权限上下文，即使主机已授权仍可能得到 `trusted:false`；改由持有 macOS Accessibility / CoreAudio 权限的 host gateway 执行后，各 MCP 客户端共用该权限上下文。gateway 从请求端口构造自己的 loopback URL，并传入自身配置的 token（仅内存与 helper 环境，不进入响应、日志或 argv）。接口严格区分 status/start/stop 字段；CLI 的 `--local` 仅供直接运行 helper 调试，借麦/还原仍需 gateway 的 system-input 接口。

未指定第三方 App 的 `desktop_voice` 请求默认使用 Codex Desktop（ChatGPT），通过 `audio_codex_voice` 控制并设置 `target='ChatGPT'`。未明确点名时不得启动、聚焦或点击 Doubao 等第三方 App；若返回 `trusted:false` 或调用失败，应停止并报告 Accessibility 授权缺口，不切换其他桌面 App。

同线程 self-start 严格按四步执行：

1. `audio_desktop_start(preset='phone', playback_device='AudioUse Virtual Sink')`，保留 `endpoint_id`；通话 App 选择 **AudioUse Virtual Mic**。微信使用 `preset='wechat'`，拨打/接听仍完全由人操作。
2. `audio_start(provider='desktop_voice', endpoint_id=endpoint_id, options={'target': 'ChatGPT', 'playback_device': 'AudioUse Voice Sink', 'mute_capture': True, 'wait_for_target_s': 15})`，保留 `session_id`。默认 target 为 `ChatGPT`；若发现已安装 Codex 使用其他音频进程名，则按真实名称替换；预拨号时传 `wait_for_answer=True`。
3. `audio_codex_voice(action='start', thread_id=CURRENT_THREAD_UUID, detach=True)`；只传严格 UUID，不把 token 放入参数。
4. **立即结束当前文本 turn**，让 composer 恢复空闲。后台 helper 每 50 ms 反向 DFS；文本生成期间只等待，绝不借麦。Start 按钮可见且有有效尺寸后才激活窗口，等待 40 ms 并重读坐标，借用 Voice Mic，再用 CGEvent 点击和恢复鼠标；最长 3 秒确认 stop 标签。若已活动则返回 `already_active` 而不点击。

挂断使用 `audio_codex_voice(action='stop')` + `audio_stop(session_id=session_id)`，最后 `audio_desktop_stop(endpoint_id=endpoint_id)`。stop 先验证活动状态；仅活动时发送 Ctrl+Shift+V，1.5 秒后若仍活动则点击 stop 按钮，再检查 1.5 秒。即使已经空闲也执行默认麦还原。

`start` 默认 detached，返回 `scheduled` 只证明 helper 已启动；同步模式 `detach=False` 返回 `verified_active`，stop 返回 `verified_idle` 和 `mic_restored`。默认等待 15 秒（可设 0.5–60 秒），超时退出码 1，绝不借麦。Python 与原生层均限制 HTTP loopback gateway；HTTP 禁止代理与重定向，令牌沿用 AgentClient 本地文件/环境发现，只用子进程环境 `AUDIO_USE_AGENT_TOKEN` 传递。后台 stdin/stdout/stderr 全部接 DEVNULL，不落日志。该实现不涉及微信 UI 自动化。
