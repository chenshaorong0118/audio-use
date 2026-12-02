# Windows 端开发与调试指南

本指南适用于在 **Windows 10 / 11（PowerShell）** 上同时干以下三件事：
1. 启动 Audio Use Python 网关并用浏览器先调通 Gemini Live / OpenAI Realtime；
2. 无需本地安装 ESP-IDF，直接用 `esptool` 将云端 CI 编译好的固件刷入 **M5Stack StickS3**；
3. 如需修改 Wi-Fi/网关地址并本地编译固件，快速配置 Windows ESP-IDF。

---

v0.4.0 原生桌面抓音使用 **Windows 11 build 20348+**：在仓库根目录的虚拟环境执行 `pip install -e ".[windows]"`（原 `.[gateway,mcp,desktop,windows-capture]` 仍可用），另装 VB-CABLE。AI 播放到 **CABLE Input**，通话 App 麦克风选 **CABLE Output**；官方 WASAPI 单进程抓音已实现并通过模拟单测，仍待 Windows 真机通话验收。以下 Windows 10 步骤仅适用于网关/StickS3 路径。完整配置见 [PROJECT-STATUS.md](PROJECT-STATUS.md)，13 工具客户端配置见 [MCP-SETUP.md](MCP-SETUP.md)。

## 一、拉取仓库

```powershell
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
```

---

## 二、3 分钟跑通网关 + 双 Live API（零硬件先测）

要求：Python 3.10+。

```powershell
cd gateway
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 复制配置并填入你的 GEMINI_API_KEY / OPENAI_API_KEY
Copy-Item .env.example .env
notepad .env
```

启动网关：

```powershell
# 运行单元测试（可选）
python -m unittest discover -s tests -v

# 启动服务（默认监听 0.0.0.0:8765）
python server.py
```

1. 打开浏览器访问 `http://127.0.0.1:8765`。
2. 顶部应显示 **网关: 已连接**，日志区显示 Gemini / OpenAI Key 状态 `✓`。
3. 点击 **启动 AI 通话会话** → 点击 **浏览器麦克风试聊**，直接对着电脑说话测试语音回复、插话打断、文字提词和模型切换。
4. **Windows 防火墙放行（让局域网 StickS3 连过来）**：
   - 查本机局域网 IP：`ipconfig`（记下无线局域网适配器 WLAN 的 IPv4，如 `192.168.1.100`）。
   - 用管理员 PowerShell 在可信局域网放行入站 TCP 8765（控制）与 UDP 8766（硬件音频）：
     ```powershell
     New-NetFirewallRule -DisplayName "Audio Use Gateway 8765" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow
     New-NetFirewallRule -DisplayName "Audio Use Audio 8766" -Direction Inbound -Protocol UDP -LocalPort 8766 -Action Allow
     ```

---

## 三、无需 ESP-IDF，直接刷云端编译好的 StickS3 固件

### 1. 安装 `esptool`

```powershell
pip install esptool
```

### 2. 下载 CI 固件包

打开仓库 GitHub Actions → 点最新绿灯 `Build StickS3 Firmware & Test Gateway` → 下载以下任一 Artifact 并解压：
- `audio-use-sticks3-tone440`（440Hz 测试音 + 下行电平监控，**最适合首测 USB 声卡识别**）
- `audio-use-sticks3-loopback`（400ms 延迟数字回环，**最适合首测手机双向通话**）
- `audio-use-sticks3-bridge`（Wi-Fi WebSocket 网关桥接版）

### 3. 让 M5Stack StickS3 进入下载模式（重要！）

StickS3 跑 UAC 固件时 USB-OTG 被声卡占用，**不会自动弹出普通串口**，刷机必须手动进 ROM Bootloader：

1. 用支持数据传输的 USB-C 线将 StickS3 插到 Windows 电脑；
2. **长按 StickS3 侧面的 PWR / Reset 按键约 2 秒**，看到内部绿色 LED 闪烁后松开，即进入下载模式；
3. 在 PowerShell 查看新出现的 COM 口号：
   ```powershell
   Get-CimInstance Win32_SerialPort | Select-Object DeviceID, Description
   ```
   （或打开 **设备管理器 → 端口 (COM 和 LPT)** 查看 `USB 串行设备 (COMx)`）

### 4. 一键刷入合并固件（地址 `0x0`）

```powershell
python -m esptool --chip esp32s3 --port COM5 write_flash 0x0 audio-use-sticks3-tone440-merged.bin
```

> 将 `COM5` 替换为实际端口号。刷完后：**拔掉 USB 线 → 双击侧面 PWR 键彻底关机（或按一下复位）→ 重新插回 USB-C**。

### 5. 验证 Windows 免驱识别

重新插入后：
- 打开 **设置 → 系统 → 声音**：输入与输出设备列表中应出现 **`AudioUse Headset`**（麦克风 + 扬声器）。
- 打开 **设备管理器 → 声音、视频和游戏控制器** 与 **人体学输入设备 (HID)**，确认无黄色感叹号（若出现错误代码 10，记录截图/错误详情用于调整描述符）。
- 用 Windows 自带 **录音机** 录 5 秒（刷 `tone440` 固件时应录到清晰的 440Hz 间歇哔声）。

---

## 四、Windows 本地编译固件（修改 Wi-Fi 与网关 IP）

当四平台 USB 声卡验证通过、需要把自己的 Wi-Fi 和网关 IP 编进 `bridge` 固件时：

1. 安装乐鑫官方 **ESP-IDF Tools Installer（推荐 v5.4）**：`https://dl.espressif.com/dl/esp-idf/`
2. 打开 **ESP-IDF 5.4 PowerShell**，进入仓库根目录：
   ```powershell
   idf.py set-target esp32s3
   idf.py menuconfig
   ```
3. 进入 `AudioUse UAC AI Bridge (StickS3)` 菜单：
   - `Operating Mode` → 选 `Wi-Fi WebSocket AI Gateway Bridge`
   - `Wi-Fi SSID` / `Wi-Fi Password` → 填家里 Wi-Fi 或手机热点
   - `Gateway WebSocket URL` → 填 `ws://<你的电脑局域网IP>:8765/ws/device`
   - 保存退出（`S` → `Q`）。
4. 编译并刷机（先让 StickS3 进下载模式）：
   ```powershell
   idf.py build
   idf.py -p COM5 flash
   ```

> **注意安全**：不要把包含个人 Wi-Fi 密码的 `sdkconfig` 提交到 Git（`.gitignore` 已忽略 `sdkconfig` 和 `.env`）。
