# Windows 安装、桌面音频与诊断

Audio Use 是跨平台 Audio Runtime 与 Agent Control Plane；默认体验为 **Microsoft WASAPI Application Loopback + VB-CABLE**，无需 StickS3。原生进程抓音要求 **Windows 11 build 20348+**，实现与模拟/CI 测试通过，**真实微信/会议通话仍待验收**。既有 Windows USB 枚举/测试音不能证明原生桌面路径已通过，详见[平台矩阵](PROJECT-STATUS.md)。

## 一、拉取仓库

可使用 [README 一句话安装](../README.zh-CN.md#4-桌面快速开始macos--windows)，或先克隆后在根目录运行安装器：

```powershell
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
.\install.ps1
```

安装器使用 uv/Python 3.12（或已有 Python 3.12），创建根目录 .venv 并注册检测到的项目客户端。`.\install.ps1 -SkipAgent` 跳过注册。VB-CABLE 不会由安装器自动安装。

## 二、启动网关与原生桌面音频

手动安装继续支持，基础网关/CLI Python 3.10+；以下从仓库根目录执行，不另建 gateway/.venv：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[windows]"
if (-not (Test-Path gateway/.env)) { Copy-Item gateway/.env.example gateway/.env }
# 私下编辑已有配置，或使用本地控制台配置 Key。
audio-use gateway
```

若安装器已建好环境，直接激活它并启动即可。模块化 `.[gateway,mcp,desktop,windows-capture]` 仍可用；`python gateway/server.py` 仍从根目录启动。打开 <http://127.0.0.1:8765> 配置并测试至少一家 OpenAI / Gemini Key，可选填写兼容服务器 URL。环境变量优先于本地文件；不要覆盖已有 .env。仅本机桌面可用 `audio-use gateway --host 127.0.0.1`。

### 安装与选择 VB-CABLE

从 [VB-Audio 官方页面](https://vb-audio.com/Cable/) 下载 VB-CABLE，管理员安装，按提示重启并重新打开通话 App。

| 音频方向 | 应选设备 |
|---|---|
| 网关 AI 播放输出 | **CABLE Input**（播放设备） |
| 微信/会议 App 麦克风 | **CABLE Output**（录音设备） |
| 对方声音 | WASAPI 指定进程树抓取；App 扬声器保持正常输出 |

不要把对方声音送入 CABLE Input，避免回送；无需修改系统默认设备。另开已激活环境的终端：

```powershell
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

将 PID 替换为发现结果，保留 endpoint_id 并核对 `capture_mode: process`。会话启动、字幕、Nudge 与释放见[桌面快速开始](QUICKSTART-DESKTOP-AGENT.md)；13 工具、客户端注册与 Skill 见 [MCP 指南](MCP-SETUP.md)。微信拨号/接听/挂断由用户手动操作；stop 只停止 AI，不挂断 App 通话。

### 隐私与排障

- 进程抓音失败返回 **process_capture_unavailable**，不静默回退全系统录音。检查系统 build、comtypes 和最新 PID；正常路线保持 `--allow-system-loopback` 关闭。显式启用该参数将允许抓取默认输出上的其他系统音频。
- AI 无声时检查 CABLE Input → CABLE Output 方向、App 内实际选麦、设备名称与重启状态。收到 accepted 不能证明对方听到了声音。
- 401 时检查是否有冲突的 AGENT_API_TOKEN；优先使用本地生成的状态文件，勿把 Token 放进命令。
- WAV 默认关闭；JSONL/WAV 及完整配置见 [PROJECT-STATUS.md](PROJECT-STATUS.md)。
- 默认控制台/设备 TCP 8765、硬件 UDP 8766；Agent HTTP/SSE 固定使用默认 loopback 8767。仅本机桌面不需要新增 LAN 防火墙规则；硬件接入时见下方 USB 指南。

### 网关与 USB 兼容路径

Windows 10 的历史步骤只针对网关/USB 耳麦，不代表支持原生进程抓音；Windows 安装器以 Windows 11 为目标。浏览器麦克风试聊可先检查引擎与字幕，它不验证真实 App 通话。旧版音频桥仍在 [DESKTOP-WECHAT.md](DESKTOP-WECHAT.md) 保留。

## 二、3 分钟跑通网关 + 双 Live API（零硬件先测）

旧章节入口保留：请使用上方仓库根目录环境与本地控制台。可以任选一家引擎试聊，不要求同时配置两家；所需时间随下载和系统环境变化。

## 三、无需 ESP-IDF，直接刷云端编译好的 StickS3 固件

StickS3 是可选 USB 兼容端点。五种 CI 固件、bridge48k 推荐、下载模式、COM 口查询、首次 0x0 与后续保留 NVS 的 0x10000 刷写见 [USB 指南](SETUP-USB-ENDPOINT.md#9-windows-下载模式刷写与免驱检查)。SoftAP 配网与 TCP 8765 / UDP 8766 私有 LAN 防火墙规则也在那里。

保留已有 Windows USB 证据：播放/录音与 HID 免驱枚举 **错误码 0**，2 秒 tone440 **64000/64000 B**。Android/Lightning/Linux USB 通话与 iOS HID 挂断边界见 [USB 指南](SETUP-USB-ENDPOINT.md#11-移动平台验证边界)。

## 四、Windows 本地编译固件（修改 Wi-Fi 与网关 IP）

仅开发固件时需要 ESP-IDF v5.4。预编译 bridge/bridge48k 直接用 SoftAP 配网即可；不要求把 Wi-Fi 密码编入固件。原 menuconfig、build、flash 和安全说明见 [Windows USB 构建](SETUP-USB-ENDPOINT.md#10-windows-可选-esp-idf-构建)。
