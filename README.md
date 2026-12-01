# esp32-uac-call-poc（路线 A · 阶段 1）

将 ESP32-S3 模拟为纯 **USB-C 全双工 UAC 2.0 耳麦（16 kHz / 16-bit 单声道）** 的最小硬件验证工程，用于先证明 iPhone 蜂窝电话 / 微信语音 / FaceTime 的双向 USB 音频路由可行性，再进入阶段 2（Wi-Fi UDP 音频桥 + Realtime 语音模型）和阶段 3（与 `esp32-iphone-agent` 的 BLE HID 模式整合）。

## 为什么走路线 A

- ESP32-S3 仅支持 BLE 5.0（无经典蓝牙 BR/EDR），无法模拟蓝牙 HFP 通话耳机；USB-C UAC 是唯一硬件接管通路。
- ESP32-S3 USB-OTG 只有 6 个物理端点（EP0 + 5）。路线 A 让 **USB-C 专跑纯 UAC 全双工耳麦**（仅占 3 个端点：`0x01` Speaker OUT、`0x81` Feedback IN、`0x82` Mic IN），后续操控交由上游已有的 **BLE HID** 模式，避免 CDC + HID + UAC 复合设备爆端点与 FIFO。
- 默认开启 `CONFIG_UAC_SUPPORT_MACOS=y`（Apple Full-Speed 10.14 feedback 格式），日志走 `UART0` 避免抢占 USB-OTG。
- **不依赖任何外部声卡 Codec 芯片**，XIAO ESP32S3 / M5Stack StickS3 / ESP32-S3-DevKitC 均可直接刷入验证。

## 三种内置验证模式

可通过 `idf.py menuconfig` → `UAC Call PoC (Route A Stage 1)` 切换（GitHub Actions CI 默认同时产出 `loopback` 与 `tone440` 两份已合并固件）：

1. **`LOOPBACK`（默认）**：400ms 延迟数字回环（iPhone 下行 Speaker PCM → 32KB 环形缓冲 → iPhone 上行 Mic 端点）。通话测试时对方说话 0.4 秒后若能听到清晰回声，一步证明全双工收发打通。
2. **`TONE_440HZ`**：上行 Mic 端点持续发送 440Hz 间歇测试音（0.4s 响 / 0.6s 静，-12 dBFS），同时监测下行 Speaker 电平（`rms` / `peak`）。适合单机语音备忘录录放与通话单向排查。
3. **`SILENCE_MONITOR`**：上行恒发静音帧（保持 iOS USB 时钟存活），专注监测下行 Speaker 流稳定性。

## 构建与刷机（macOS / Linux / Windows ESP-IDF）

```bash
# 1. 准备 ESP-IDF >= 5.2（推荐 v5.4）
idf.py set-target esp32s3
idf.py build

# 2. 按住板子 BOOT 键插入电脑进入 ROM 下载模式，然后刷机
idf.py -p <串口> flash
```

或直接从 GitHub Actions Artifact 下载已编译的 `esp32-uac-call-poc-loopback-merged.bin` / `esp32-uac-call-poc-tone440-merged.bin`：

```bash
esptool.py --chip esp32s3 --port <串口> write_flash 0x0 esp32-uac-call-poc-loopback-merged.bin
```

> **提示**：由于 USB-OTG 已被 TinyUSB UAC 占用，运行期日志输出在 `UART0`（TX/RX 引脚）。刷入新固件时按住板子 `BOOT` 键上电/按 `RST` 进入 ROM Bootloader 即可。

## iPhone 真机 5 步验收测试矩阵（仅双方知情测试通话）

| 序号 | 测试项 | 推荐模式 | 通过标准 |
|---|---|---|---|
| 1 | macOS 预检 | `tone440` | macOS 声音设置中出现 `ESP32 UAC Headset`（输入+输出），QuickTime 录到清晰 440Hz 哔声，播放音乐无报错 |
| 2 | iPhone 语音备忘录 | `tone440` | 插上 iPhone（USB-C 直连），语音备忘录录到清晰间歇 440Hz 哔声 |
| 3 | 蜂窝电话双向路由 | `loopback` | 拨打另一部自用测试手机，音频路由自动切到外接耳机（或点音频图标可选 `ESP32 UAC Headset`）；对方说话 0.4s 后能听到自己清晰回声，无严重爆音/卡顿 |
| 4 | 微信语音 / FaceTime | `loopback` | 分别测试微信语音与 FaceTime，记录系统是否自动路由双工音频及是否需要手动切换 |
| 5 | 息屏 / 锁屏 3 分钟稳定性 | `loopback` | 通话期间息屏、锁屏 3 分钟，回声保持连贯、不掉线不无声 |

## 若实测 iOS 不自动路由通话的应急切换

`espressif/usb_device_uac` 默认已声明 `AUDIO_FUNC_HEADSET`，但输入/输出终端类型为 `0x0201`（Generic Mic）与 `0x0301`（Generic Speaker）。如果第 3 步中 iPhone 仅把设备识别为普通外接声卡而不自动路由通话，下一步开启 `CONFIG_USB_DEVICE_UAC_AS_PART=y` 将终端类型改为 `0x0402`（Bi-directional Headset）并重测。
