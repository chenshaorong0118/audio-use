# 协议规范与四平台真机验收矩阵

## 一、ESP32-S3 ↔ 网关 WebSocket 协议（`/ws/device`）

连接地址：`ws://<gateway-host>:8765/ws/device`（如配置了 `GATEWAY_TOKEN`，附加 `?token=<token>`）。

### 1. 二进制音频帧（16 kHz / 16-bit Signed Little-Endian / Mono）

为保持极低延迟与零 JSON 解析开销，音频采用单字节前缀 + 20 ms PCM16 帧（640 字节）：

| 首字节 | 方向 | 载荷 | 说明 |
|---|---|---|---|
| `0x01` | ESP32-S3 → 网关 | 640 B PCM16 | 来自手机/电脑 Speaker 端点的对方通话声音 |
| `0x02` | 网关 → ESP32-S3 | 640 B PCM16 | 来自 Gemini Live / OpenAI Realtime（或 DTMF）的 AI 声音，写入 Mic 端点 |

### 2. 文本 JSON 控制帧

- **网关 → ESP32-S3（打断清空队列）**：
  ```json
  {"type": "flush"}
  ```
  ESP32 立即清空 `s_play_ring` 播放缓冲并重置预缓冲状态，确保对方插话后 100 ms 内停止旧 AI 语音。

- **网关 → ESP32-S3（USB HID Telephony 线控）**：
  ```json
  {"type": "hook", "action": "answer" | "hangup" | "pulse" | "mute"}
  ```

- **ESP32-S3 → 网关（每 2 秒状态心跳）**：
  ```json
  {
    "type": "status",
    "board": "sticks3",
    "usb_mounted": true,
    "spk_active": true,
    "mic_active": true,
    "spk_rms": 1820,
    "rssi": -54
  }
  ```

---

## 二、四平台免驱真机验收矩阵（Phase 0 必测）

> 提醒：所有电话测试请仅在**双方知情的自用设备间**进行。

| 平台 | 测试 1：免驱枚举（`tone440`） | 测试 2：本地录放（`tone440`） | 测试 3：双向通话回环（`loopback`） | 测试 4：HID 接听/挂断 |
|---|---|---|---|---|
| **Windows 10/11** | 声音设置出现 `CallStick AI Headset`，设备管理器无黄标 | Windows 录音机录到 440Hz 哔声 | 微信/Teams/腾讯会议语音测试，0.4s 后听清回声 | Teams/浏览器软电话测试静音/挂断 |
| **macOS** | 系统设置→声音出现输入+输出 | QuickTime 录音录到 440Hz 哔声 | FaceTime / 腾讯会议 / 微信语音双工回环 | FaceTime/Teams 挂断测试 |
| **iOS (USB-C)** | 插上 iPhone 无报错弹窗 | 语音备忘录录到 440Hz 哔声 | 蜂窝电话 + 微信语音 + FaceTime，息屏 3 分钟不掉线 | 来电/通话中发 `answer` / `hangup` |
| **Android (USB-C)** | 插入识别为有线耳麦图标 | 录音机录到 440Hz 哔声 | 蜂窝电话 + 微信语音，息屏 3 分钟不掉线 | `KEYCODE_HEADSETHOOK` 接听/挂断 |

---

## 三、已知潜在排雷开关（如某平台实测异常时的调整顺序）

1. **个别平台对 16 kHz 不兼容 / 播放杂音**：
   - 将 `sdkconfig.defaults` 的 `CONFIG_UAC_SAMPLE_RATE` 改为 `48000`（四平台兼容度最高），在 `main.c` 的 UAC 回调里做 3:1 整数抽取/线性插值，网关协议仍保持 16 kHz 不变。
2. **某平台要求异步反馈**：
   - 当前为 `TUSB_ISO_EP_ATT_SYNCHRONOUS`（无 Explicit FB EP，已避开 Win 16.16 vs Mac 10.14 分裂）。若极少数设备要求反馈，优先将 Mic IN 改为 `TUSB_ISO_EP_ATT_IMPLICIT_FB`（隐式反馈），无需增加物理端点。
3. **StickS3 查运行日志**：
   - 因为 USB-C 被 UAC+HID 占用，运行期 ESP-IDF 日志默认走 `UART0` 引脚；日常调试直接看 Web 控制台顶部状态栏（已回传 `usb_mounted`、`spk_rms`、`rssi`），无需接串口线。
