# USB / Mobile Endpoint 安装与验证指南

ESP32-S3 / M5Stack StickS3 是 Audio Use Runtime 的可选 USB Audio Class 耳麦端点，主要用于 iOS 兼容。macOS / Windows 默认先用[原生桌面端点](QUICKSTART-DESKTOP-AGENT.md)；无需为桌面原生路线刷机。当前产品定位见 [v0.5 架构](ARCHITECTURE-v0.5.md)。

## 1. 网关与主机准备

先按 [macOS](SETUP-MACOS.md)、[Windows](SETUP-WINDOWS.md) 或 [Linux 网关说明](PROJECT-STATUS.md#linux-and-modular-installations)安装网关；从仓库根目录激活环境并运行 `audio-use gateway`。打开 <http://127.0.0.1:8765> 配置/测试至少一家引擎。USB 主机与网关可为不同设备；iPhone 路径仍需要网关主机，板子不会独立运行语音模型。

使用数据 USB-C 线。板子连接 `ws://GATEWAY_LAN_IP:8765/ws/device`，音频使用 UDP 8766。不要填 `127.0.0.1`。Mac 可用 `ipconfig getifaddr en0` 查询地址（实际网卡可能不同）；Windows 使用 `ipconfig`。

仅硬件 LAN 接入需要放行 TCP 8765 与 UDP 8766；Agent API 8767 与 MCP 保持 loopback。Windows 管理员 PowerShell 示例：

```powershell
New-NetFirewallRule -DisplayName "Audio Use Gateway 8765" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Private -RemoteAddress LocalSubnet -Action Allow
New-NetFirewallRule -DisplayName "Audio Use Audio 8766" -Direction Inbound -Protocol UDP -LocalPort 8766 -Profile Private -RemoteAddress LocalSubnet -Action Allow
```

Mac 按提示允许 Python 的局域网入站连接。网关 LAN 监听必须可达；默认 `GATEWAY_HOST=0.0.0.0`，自定义端口时 UDP 为 `GATEWAY_PORT + 1`。`GATEWAY_TOKEN` 仅保护设备 WebSocket，不保护 UDP/控制台；在可信局域网使用。

## 2. 选择 CI 固件

从成功的 [GitHub Actions 构建](https://github.com/chenshaorong0118/audio-use/actions) 下载并解压 `audio-use-sticks3-<variant>`：

| 变体 | USB | 用途 |
|---|---|---|
| `bridge` | 16 kHz | Wi-Fi 网关，内部原生 16 kHz。 |
| **`bridge48k`** | **48 kHz** | **推荐 iOS VoIP / 微信**；相位连续 3:1 DSP 接内部 16 kHz。 |
| `loopback` | 16 kHz | 离线 400 ms 数字回环。 |
| `loopback48k` | 48 kHz | 离线回环，包含 48↔16 kHz DSP。 |
| `tone440` | 16 kHz | 离线 440 Hz 间歇麦克风音与扬声器电平监控。 |

所有变体为同步 UAC 2.0、16 位单声道 + HID，无显式反馈端点；CI 使用 ESP-IDF v5.4。48 kHz 模式在 USB 回调之间保留 DSP 相位，三样本均值抽取与线性插值转换；**Wi-Fi 音频仍是 20 ms、16 kHz PCM16**。

## 3. 刷写 StickS3

串口通常为 macOS `/dev/cu.usbmodem…`、Windows `COM5`、Linux `/dev/ttyACM0`；Linux 可能需要本机串口访问权限。以下为 Mac 步骤，Windows 步骤见后面的专节。

在已激活的仓库根目录虚拟环境中安装 esptool：

```bash
python -m pip install esptool
```

用数据线连接 Mac，长按 StickS3 侧面 PWR/Reset 约 2 秒，绿灯闪烁后松开，查看下载模式串口：

```bash
ls /dev/cu.usbmodem*
```

UAC 运行时 USB 被声卡占用，不会出现普通串口。下列命令替换实际串口和固件路径；首次安装使用合并镜像 **`0x0`**：

```bash
python -m esptool --chip esp32s3 --port /dev/cu.usbmodemXXXX write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin
```

刷完拔线，必要时双击侧面 PWR 彻底断电，再重新连接。

**后续升级并保留 Wi-Fi：**同一分区布局下，仅刷 Artifact 中的应用镜像 **`esp32_uac_call_poc.bin` 到 `0x10000`**，不执行整片擦除，即保留 NVS Wi-Fi、网关 URL 和 token。不要把合并镜像当成应用镜像刷到 `0x10000`。

```bash
python -m esptool --chip esp32s3 --port /dev/cu.usbmodemXXXX write_flash 0x10000 esp32_uac_call_poc.bin
```

## 4. SoftAP + NVS 网页配网

`bridge` / `bridge48k` 没有 Wi-Fi 设置时：

1. 在 Mac 或手机连接 **`AudioUse-Setup`**。
2. 手动打开 **`http://192.168.4.1`**；不依赖系统自动弹出配网页面。
3. 填入 Wi-Fi SSID/密码、**`ws://<网关局域网IP>:8765/ws/device`** 及可选网关 token。
4. 保存到 NVS 后自动重启；让网关主机回到与板子互通的网络，在控制台确认端点状态。

STA 多次联网失败会开启配网 AP；联网成功后关闭 AP 以减少 AP/STA 信道争用。STA 模式仍可在 **`http://<esp32-ip>/`** 修改设置，IP 可从控制台设备心跳或路由器查看。

`sdkconfig.defaults` 已设 **`CONFIG_HTTPD_MAX_REQ_HDR_LEN=2048`**，适配现代 Safari/Chrome 请求头。个人 Wi-Fi 设置无需编入固件；不要提交 NVS 导出或含个人凭据的构建产物。

## 5. 在 Mac 检查 USB 音频

```bash
system_profiler SPUSBDataType
```

在系统设置 → 声音、音频 MIDI 设置中确认 **`AudioUse Headset`** 输入/输出。`tone440` 下可用 QuickTime 新建音频录制并选择该输入，检查间歇 440 Hz 音。回环测试刷 `loopback` / `loopback48k`，将播放和录音都路由至板子，检查延迟后的回录；使用耳机避免声学回授。

已报告的 CoreAudio 结果：

| 检查 | 实测 |
|---|---|
| 免驱枚举 | 已通过。 |
| 2 秒 `tone440` 录音 | **64000/64000 B，peak=8000，440 Hz**。 |
| 400 ms 全双工 loopback | **peak=9999/10000，660 Hz，0 dropouts**。 |

QuickTime 录音适合人工听检；上述定量 PCM 结果不能仅从 QuickTime 文件大小推导。枚举失败时可在插拔时观察系统日志：

```bash
log stream --predicate 'subsystem == "com.apple.driver.AppleUSBAudio" OR process == "coreaudiod"' --info
```

## 6. 接 iPhone 实时通话

将已配网的 **`bridge48k`** StickS3 接到 USB-C iPhone，在网关控制台选择硬件端点与提供方并启动会话，按通话界面确认音频路由。硬件音频经 **UDP 8766**，每包 8 B `AU`/type/flags/seq_le 头 + 640 B PCM16；WebSocket 8765 只承担硬件 JSON 状态、flush、HID hook 控制。UDP 避免旧 TCP 音频通路的 HoL 阻塞，但不保证包送达。电脑虚拟声卡桥接仍使用 WebSocket 音频回退格式。

**已验证：**USB-C iPhone + StickS3 `bridge48k`，Gemini Live 与 OpenAI Realtime GA，蜂窝电话及微信语音端到端通话；连续全双工通话记录 **165 秒、0 断连、0 `tx_fail`、0 削波**。该记录不代表每种组合都分别跑过 165 秒，也不是所有网络的稳定性保证。

**HID 限制：**自动挂断已实现 Consumer Play/Pause **`0xCD`** + Telephony Drop **`0x26`**，但大陆版微信缺少 CallKit，自动挂断未验证；**iOS 蜂窝电话 HID 挂断仍在验证中**。Lightning iPhone 需 **OTG/Camera Adapter**，普通 USB-C 转 Lightning 充电线不能替代；Lightning 通话及 Android USB-C 真机结果尚未验证。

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

预编译桥接固件可通过网页配网，通常不需要本地编译。修改固件时使用 ESP-IDF v5.4，在仓库根目录执行：

```bash
source ~/esp/esp-idf/export.sh
cd /path/to/audio-use
idf.py set-target esp32s3
idf.py menuconfig
idf.py build
```

菜单当前名为 `CallStick UAC AI Bridge (StickS3)`；保留 Wi-Fi 凭据为空并使用门户配网。构建 `bridge48k` 时使用 `CONFIG_UAC_SAMPLE_RATE=48000`；具体模式覆盖见 `.github/workflows/build.yml`。本地 `build/esp32_uac_call_poc.bin` 也可按上面的 `0x10000` 应用升级步骤刷入。

不要提交 `sdkconfig`、`.env`、日志/WAV 或本地启动/测试脚本。仓库 CI 配置五种固件构建与网关测试；构建通过不代替真实硬件验证。

## 9. Windows 下载模式、刷写与免驱检查

### 安装 esptool

```powershell
pip install esptool
```

### 下载 CI 固件包

使用上方“选择 CI 固件”的五变体表；iPhone 通话选 bridge48k。

### 让 M5Stack StickS3 进入下载模式（重要！）

StickS3 跑 UAC 固件时 USB-OTG 被声卡占用，**不会自动弹出普通串口**，刷机必须手动进 ROM Bootloader：

1. 用支持数据传输的 USB-C 线将 StickS3 插到 Windows 电脑；
2. **长按 StickS3 侧面的 PWR / Reset 按键约 2 秒**，看到内部绿色 LED 闪烁后松开，即进入下载模式；
3. 在 PowerShell 查看新出现的 COM 口号：
   ```powershell
   Get-CimInstance Win32_SerialPort | Select-Object DeviceID, Description
   ```
   （或打开 **设备管理器 → 端口 (COM 和 LPT)** 查看 `USB 串行设备 (COMx)`）

### 一键刷入合并固件（地址 `0x0`）

```powershell
python -m esptool --chip esp32s3 --port COM5 write_flash 0x0 audio-use-sticks3-tone440-merged.bin
```

> 将 `COM5` 替换为实际端口号。刷完后：**拔掉 USB 线 → 双击侧面 PWR 键彻底关机（或按一下复位）→ 重新插回 USB-C**。

### 验证 Windows 免驱识别

重新插入后：
- 打开 **设置 → 系统 → 声音**：输入与输出设备列表中应出现 **`AudioUse Headset`**（麦克风 + 扬声器）。
- 打开 **设备管理器 → 声音、视频和游戏控制器** 与 **人体学输入设备 (HID)**，确认无黄色感叹号（若出现错误代码 10，记录截图/错误详情用于调整描述符）。
- 用 Windows 自带 **录音机** 录 5 秒（刷 `tone440` 固件时应录到清晰的 440Hz 间歇哔声）。

---

### Windows 仅应用升级与配网

同一分区布局下用应用镜像保留 NVS：

```powershell
python -m esptool --chip esp32s3 --port COM5 write_flash 0x10000 esp32_uac_call_poc.bin
```

初次 iPhone 安装将上方 tone440 合并镜像替换为 `audio-use-sticks3-bridge48k-merged.bin`（地址仍为 0x0）。离线 tone440 无需配网；桥接模式按“SoftAP + NVS 网页配网”操作。

Windows 已报告 USB 播放、录音、HID 枚举错误码 0，2 秒 tone440 为 **64000/64000 B**；这不证明 WASAPI 原生桌面通话已验证。

## 10. Windows 可选 ESP-IDF 构建

使用 ESP-IDF v5.4 的 PowerShell，在仓库根目录执行：

```powershell
idf.py set-target esp32s3
idf.py menuconfig
idf.py build
idf.py -p COM5 flash
```

安装器见 [Espressif 下载](https://dl.espressif.com/dl/esp-idf/)。菜单为 `CallStick UAC AI Bridge (StickS3)`；模式和采样率以 [CI workflow](../.github/workflows/build.yml) 为准。Wi-Fi/网关地址优先通过 SoftAP 保存到 NVS；保留 menuconfig 的可选配置方式，但不要提交含密码的 sdkconfig。

## 11. 移动平台验证边界

- **iOS USB-C**：上述已测试 iPhone 蜂窝/微信路径与 165 秒记录继续有效，不能扩展为全部机型、App 或网络保证。[91 秒演示与封面](../README.zh-CN.md#8-移动兼容android--ios--sticks3)继续保留。
- **Android USB-C**：通用 UAC 固件已实现，但设备/ROM、OTG 供电、微信等 App 路由尚待真机验证；无原生 Android 抓音后端。
- **Lightning iPhone / Linux USB 主机**：物理通话路由仍待验证。
- **HID**：发送成功不证明接听/挂断成功；停止 AI 会话不等于挂断远端通话。

完整分级见[项目状态](PROJECT-STATUS.md)，硬件帧格式见[协议](PROTOCOL.md)，音频参数见[调优](TUNING.md)。
