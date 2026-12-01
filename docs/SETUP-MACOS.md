# macOS 端开发与调试指南

本指南适用于在 **macOS（Apple Silicon / Intel）** 上同时完成：
1. 跑通 Python 双 Live API 网关并用 Mac 浏览器先调试；
2. 用 `esptool` 刷入 **M5Stack StickS3** 固件；
3. 用 macOS 原生 CoreAudio 日志快速排查 USB 描述符问题，再直插 iPhone / Android 真机实测。

---

## 一、拉取仓库

```bash
git clone https://github.com/chenshaorong0118/esp32-live-call-agent.git
cd esp32-live-call-agent
```

---

## 二、3 分钟跑通网关 + 双 Live API（零硬件先测）

```bash
cd gateway
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 用你喜欢的编辑器填入 GEMINI_API_KEY / OPENAI_API_KEY
open -e .env
```

启动服务：

```bash
python3 -m unittest discover -s tests -v
python3 server.py
```

1. 浏览器打开 `http://127.0.0.1:8765`，点 **启动 AI 通话会话** → **浏览器麦克风试聊**，先验证 Gemini Live 与 OpenAI Realtime 双方语音畅通。
2. 查 Mac 局域网 IP（供 StickS3 连过来）：
   ```bash
   ipconfig getifaddr en0
   ```
   若系统弹窗询问是否允许 Python 接收传入网络连接，点 **允许**。

---

## 三、刷入云端编译好的 StickS3 固件（无需装 ESP-IDF）

### 1. 安装 `esptool`

```bash
pip3 install --user esptool
# 或使用 gateway 虚拟环境：source gateway/.venv/bin/activate && pip install esptool
```

### 2. 让 StickS3 进入下载模式并查找串口

1. 用数据线将 StickS3 插到 Mac；
2. **长按 StickS3 侧面 PWR/Reset 键约 2 秒**，看到内部绿灯闪烁后松开；
3. 查看出现的串口：
   ```bash
   ls /dev/cu.usbmodem*
   ```

### 3. 一键刷入合并固件（地址 `0x0`）

```bash
esptool.py --chip esp32s3 --port /dev/cu.usbmodem1101 write_flash 0x0 callstick-sticks3-tone440-merged.bin
```

刷完后：**拔掉 USB 线 → 双击侧面 PWR 键彻底断电 → 重新插回 Mac**。

---

## 四、macOS 专属排雷利器（先在 Mac 验通，再插 iPhone）

macOS 与 iOS 共享底层 CoreAudio / USB Audio 协议栈，但 macOS 可以直接看详细系统日志：

1. **检查设备树识别**：
   ```bash
   system_profiler SPUSBDataType | grep -A 15 -i "CallStick"
   ```
2. **检查音频输入输出设备**：
   - 打开 **系统设置 → 声音**，确认输出与输入中均出现 **`CallStick AI Headset`**。
   - 打开 **QuickTime Player → 新建音频录制**，麦选 `CallStick AI Headset`（刷 `tone440` 固件时应看到电平跳动并录到 440Hz 间歇哔声）。
3. **抓 CoreAudio / USB 驱动报错日志**（如果枚举失败或无声）：
   ```bash
   log stream --predicate 'subsystem == "com.apple.driver.AppleUSBAudio" OR process == "coreaudiod"' --info
   ```
   然后插拔一次 StickS3，把报错行直接复制发出来即可精准定位描述符字段。

---

## 五、macOS 本地安装 ESP-IDF 编译 `bridge` 固件（写入自己的 Wi-Fi）

```bash
# 1. 安装前置工具
brew install cmake ninja dfu-util

# 2. 克隆 ESP-IDF v5.4（一次性，约 1GB）
mkdir -p ~/esp && cd ~/esp
git clone -b v5.4 --recursive https://github.com/espressif/esp-idf.git
cd ~/esp/esp-idf && ./install.sh esp32s3

# 3. 回到本项目配置 Wi-Fi 与网关 IP 并编译刷机
source ~/esp/esp-idf/export.sh
cd /path/to/esp32-uac-call-poc
idf.py set-target esp32s3
idf.py menuconfig   # 进入 CallStick UAC AI Bridge (StickS3) 填 Wi-Fi 与 ws://<Mac IP>:8765/ws/device
idf.py build
idf.py -p /dev/cu.usbmodemXXXX flash
```

---

## 六、Win / Mac 双端协作 Git 规范

- 两边改完代码或文档前先 `git pull --rebase`；
- `sdkconfig`（含 Wi-Fi 密码）和 `gateway/.env`（含 API Key）已被 `.gitignore` 忽略，**切勿强行 `git add -f`**；
- 修改 `main/` 固件后推送到 `main`，GitHub Actions 会自动在云端重新编译三套 StickS3 固件，另一台电脑直接下载最新 Artifact 即可刷机。
