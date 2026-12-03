# Windows 安装指南

用 **Microsoft WASAPI Application Loopback** 抓取指定进程树，再通过 **VB-CABLE** 把 AI 语音送进通话应用。无需 StickS3，也无需更改系统默认音频设备。

要求 **Windows 11 build 20348+**。原生捕获实现与 CI/模拟单测已通过，真实微信/会议通话仍待验收；既有 USB 测试音结果不代表原生通话通过。[完整平台状态](PROJECT-STATUS.md)

## 安装与启动

已有仓库时，在根目录运行：

```powershell
.\install.ps1
.\.venv\Scripts\Activate.ps1
audio-use gateway
```

首次安装可用 [README 的一行命令](../README.zh-CN.md#桌面快速开始)。安装器使用 uv/Python 3.12（或已有 Python 3.12），创建根目录环境，并注册检测到的项目客户端；`-SkipAgent` 可跳过注册。

打开 **<http://127.0.0.1:8765>**，配置并测试 OpenAI 或 Gemini Key，可选填写自定义兼容服务器 URL。已有 `gateway/.env` 无需重新复制；进程环境变量优先于文件配置。

<details>
<summary><strong>手动安装</strong></summary>

基础网关/CLI 支持 Python 3.10+。从仓库根目录执行：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[windows]"
audio-use gateway
```

模块化 `.[gateway,mcp,desktop,windows-capture]` 仍可使用；`python gateway/server.py` 也可从根目录启动。仅本机使用时，`audio-use gateway --host 127.0.0.1` 将控制台监听限制在本机。

</details>

## 安装 VB-CABLE

从 [VB-Audio 官方页面](https://vb-audio.com/Cable/)下载 VB-CABLE，使用管理员安装器，按提示重启，再重新打开通话应用。Audio Use 安装脚本不代装此驱动。

| 位置 | 选择 |
|---|---|
| Audio Use 的 AI 播放设备 | **CABLE Input**（播放端） |
| 微信 / 会议应用的麦克风 | **CABLE Output**（录音端） |
| 通话应用的扬声器 | 保持原来的耳机或音箱 |
| 对方声音 | 由 WASAPI 抓取指定进程树 |

**AI → CABLE Input → CABLE Output → 应用麦克风。** 不要把对方声音送入 CABLE Input，避免将其回送给对方。

## 接入桌面端点

在另一个已激活环境的终端运行：

```powershell
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

替换 PID，保存返回的 `endpoint_id`，并核对 `capture_mode: process`。随后按[桌面快速开始](QUICKSTART-DESKTOP-AGENT.md)启动会话、读取字幕并释放端点。MCP/Skill 安装见 [MCP 指南](MCP-SETUP.md)。

微信拨号、接听和挂断由用户手动操作。`audio-use stop` 只停止 AI 参与，不会挂断应用通话。

## 隐私与排障

| 现象 | 检查 |
|---|---|
| process_capture_unavailable | 系统 build、comtypes、目标应用是否重启；重新发现 PID |
| 对方听不到 AI | 播放选 CABLE Input，应用麦克风选 CABLE Output；核对应用实际选麦 |
| 回声 | 对方声音不要进入 CABLE Input，保持应用扬声器正常输出 |
| 401 Unauthorized | 核对 AGENT_API_TOKEN 是否冲突；优先共用默认本地状态文件 |

进程抓音失败会报错，**不会静默回退全系统录音**。`--allow-system-loopback` 是显式选择，允许采集默认输出上的其他系统声音；正常流程保持关闭。

WAV 默认关闭。配置与日志选项见 [PROJECT-STATUS.md](PROJECT-STATUS.md)。本机桌面流程不需要新增 LAN 防火墙规则；Agent HTTP/SSE 保持 loopback，默认端口 8767。

## 可选 USB / 硬件路径

[USB / 移动端点指南](SETUP-USB-ENDPOINT.md)保留五种固件、COM 口查询、首次 0x0 / 应用 0x10000 刷写、SoftAP 配网，以及硬件接入所需的 TCP 8765 / UDP 8766 防火墙规则。固件开发才需要 ESP-IDF v5.4。

既有 Windows USB 证据为播放/录音与 HID 免驱枚举 **错误码 0**、2 秒 tone440 **64000/64000 B**。浏览器试聊与 USB 测试分别验证各自路径；原生桌面通话仍待实机验收。旧版 Windows 音频桥见[桌面路由](DESKTOP-WECHAT.md)。
