# macOS 安装、桌面音频与诊断

Audio Use 是跨平台 Audio Runtime 与 Agent Control Plane；macOS 默认使用 **catap Process Tap + AudioUse Virtual Mic / Sink**，无需 StickS3。已报告微信 4.2 / Phone 零硬件、零回声通话通过，结论仅覆盖测试配置。其他主机/应用版本仍待验证；Universal 构建不等于 Intel / Apple Silicon 全机型实测。见[平台矩阵](PROJECT-STATUS.md)。

## 0. 零硬件桌面通话（推荐 AudioUse Virtual Audio）

要求 macOS **14.2+**；手动安装 catap 需 Python **3.11+**，安装脚本使用 **3.12**。驱动构建需 Xcode command line tools。默认流程见[桌面快速开始](QUICKSTART-DESKTOP-AGENT.md)。

## 1. 安装并启动网关

已有 checkout 时在仓库根目录运行 `bash install.sh`。首次安装可用：

```bash
curl -fsSL https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.sh | bash
```

脚本安装平台依赖、注册检测到的项目客户端，并在具备 Xcode 工具时尝试构建/安装驱动。驱动安装需 sudo，会重启 CoreAudio；先结束通话。跳过驱动用 `bash install.sh --skip-driver`，跳过客户端注册用 `--skip-agent`。

手动方式继续支持；统一使用仓库根目录虚拟环境：

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[macos]"
# 如需通过文件配置，避免覆盖已有 .env：
[ -f gateway/.env ] || cp gateway/.env.example gateway/.env
# 私下编辑 gateway/.env，或在本地控制台配置 Key。
audio-use gateway
```

原 `.[gateway,mcp,desktop,macos-capture]` extra 组合继续支持。`python gateway/server.py` 仍可从根目录启动；无需创建第二套 gateway/.venv。仅本机桌面可用 `audio-use gateway --host 127.0.0.1`。打开 <http://127.0.0.1:8765> 配置并测试至少一家语音引擎，支持自定义兼容服务器 URL；进程环境变量优先于文件。不要覆盖已有 .env。Provider 默认模型/音色是仓库配置，见[完整环境表](PROJECT-STATUS.md#complete-gateway-environment-reference)。

### 安装虚拟麦克风 / Sink

从仓库根目录执行（若安装器已完成则无需重复）：

```bash
(cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh)
```

安装 universal arm64+x86_64 HAL 插件 `AudioUseVirtualAudio.driver` 至 `/Library/Audio/Plug-Ins/HAL/`，以无锁环形缓冲桥接两台独立 USB transport 设备。当前为本地 ad-hoc 签名构建，正式签名/公证分发待完成。安装会通过 `sudo killall coreaudiod` 重启音频服务；安装后重新打开通话 App。

| 设备 | 格式 | 选择位置 |
|---|---|---|
| AudioUse Virtual Mic | 仅输入，1ch / 48 kHz | 微信 / Phone / 会议 App 内麦克风 |
| AudioUse Virtual Sink | 仅输出，2ch / 48 kHz | CLI --playback-device / MCP playback_device |

### 权限与应用路由

按系统提示，为运行网关的终端/宿主授予系统音频捕获权限；系统设置 → 隐私与安全性中的名称随 macOS 版本可能为系统音频或屏幕与系统音频录制。若请求麦克风权限，也需在实际使用的宿主上授权。连续全零帧 `silence_warning` 时检查 TCC 授权并重启宿主。

在 App 内显式选择 **AudioUse Virtual Mic**，AI 播放到 **AudioUse Virtual Sink**，对方声音由 catap 单进程抓取；App 扬声器保持正常输出。**不改 Mac 默认扬声器/麦克风，不需要 Multi-Output**。仅将 AI 送入 Sink 可隔离声学回声路径；驱动本身不做声学回声消除。

测试配置中的微信 4.x / Phone 会过滤 BlackHole 2ch（Virtual）和 Aggregate Device（Unknown）等设备，可能退回内建麦克风；AudioUse Virtual Mic 通过其选麦过滤。BlackHole 仅保留为接受虚拟设备的 App 的替代路径：`brew install --cask blackhole-2ch`。

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
```

替换 PID 并保留 endpoint_id。Doctor 在 desktop.virtual_devices 中以 driver=audiouse、input/output 识别设备对；无路由时仍可能建议 BlackHole。Doctor 不验证 App 内选麦结果。Phone / iPhone 接力电话用 `--preset phone` 发现 **avconferenced**，App 麦克风选 Virtual Mic（可用时在 FaceTime → Video → Microphone）；通话时 Microphone Mode 选 **Standard**，避免 Voice Isolation 抑制 AI 语音。

会话、字幕、Nudge、stop 与 desktop-stop 见[快速指南](QUICKSTART-DESKTOP-AGENT.md)。微信拨号/接听/挂断由用户手动操作；停止 AI 不会挂断通话。客户端配置、13 工具与 Skill 见 [MCP 指南](MCP-SETUP.md)及 [SKILL.md](../SKILL.md)。

## 2. 选择 CI 固件

仅可选 USB / iOS 路径需要固件。五种变体及 bridge48k 推荐见 [USB 指南](SETUP-USB-ENDPOINT.md#2-选择-ci-固件)。

## 3. 刷写 StickS3

首次 0x0 合并镜像、后续保留 NVS 的 0x10000 应用更新、下载模式与恢复见 [USB 刷写](SETUP-USB-ENDPOINT.md#3-刷写-sticks3)。

## 4. SoftAP + NVS 网页配网

AudioUse-Setup、192.168.4.1、Wi-Fi/网关 URL 保存及 LAN 端口见 [USB 配网](SETUP-USB-ENDPOINT.md#4-softap--nvs-网页配网)。桌面原生端点无需此步骤。

## 5. 在 Mac 检查 USB 音频

保留既有实测：免驱枚举；2 秒 tone440 **64000/64000 B、peak=8000、440 Hz**；400 ms 全双工回环 **peak=9999/10000、660 Hz、0 dropouts**。详细命令、QuickTime 听检与 CoreAudio 日志见 [USB 主机检查](SETUP-USB-ENDPOINT.md#5-在-mac-检查-usb-音频)。

## 6. 接 iPhone 实时通话

USB-C iPhone + bridge48k 蜂窝/微信与两家引擎的既有证据，以及 **165 秒、0 断连、0 tx_fail、0 削波**记录，见 [iPhone 兼容路径](SETUP-USB-ENDPOINT.md#6-接-iphone-实时通话)。单次记录不代表所有组合或 UDP 零丢包；Android、Lightning 与 HID 挂断边界仍保留。

## 7. 监听、遥测与本地分析

控制台支持实时 Mac 双通道监听（对方 / AI），可在同一页面切换硬件或电脑桥接端点。网关提供 `UplinkAGC`、语言锁定，以及基于单调时钟的 20 ms 下行节拍器（初始短暂预填抖动缓冲）。

结构化 JSONL 与可选双路 16 kHz WAV 输出至已忽略的 `gateway/logs/`。**WAV 默认关闭**；仅排障时在 `.env` 设置 `AUDIO_DEBUG_WAV=1` 后重启启用，JSONL 遥测仍保留。`AUDIO_USE_DISABLE_LOGS=1` 同时禁用 JSONL 和 WAV 文件。仅在参与者知情同意下录制，并在本地管理可能含通话内容的文件。

从 `gateway/` 分析：

```bash
python analyze_call.py
# 或指定日志文件：python analyze_call.py logs/<call-file>.jsonl
```

`/api/metrics` 提供当前指标；分析器汇总断连、`tx_fail`、节拍队列和 WAV 峰值/削波。`tx_fail=0` 不等于证明 UDP 零丢包。实现与完整验收矩阵见 [PROTOCOL.md](PROTOCOL.md)；零硬件 Mac 虚拟声卡接法见 [DESKTOP-WECHAT.md](DESKTOP-WECHAT.md)。

## 8. 可选：本地 ESP-IDF 构建

ESP-IDF v5.4、menuconfig、五变体与不提交凭据的要求见 [USB 源码构建](SETUP-USB-ENDPOINT.md#8-可选本地-esp-idf-构建)。协议继续保持 TCP/WS 8765 + UDP 8766，未因文档定位调整而变更。
