# Ninebot 4.3" TFT Universal QEMU Emulator

离线运行九号（Ninebot）各版本 **4.3 寸彩屏仪表**（ArtInChip D13x RV32 + XThead、RT-Thread、LVGL v9、480×272 RGB565）固件的开源 PC 模拟器。

> **免责声明与边界说明**
> - **本仓库不包含任何原厂固件（`.bin`）、主题资源（`.rfs`）、字体（`.ttf`）或设备元数据**。用户需自行提供合法获取的 4.3 寸仪表 OTA 固件文件，本工具仅以只读方式在内存中解密与运行。
> - **离线模拟 ≠ 实车验证**：本模拟器仅在 PC 端通过 QEMU 模拟显示、资源挂载、车况遥测与车把按键交互，不模拟真实 SPI NAND、BLE 协处理器、车身 CAN/UART 实车协议或实车 OTA 验签。

## 核心特性

- **全版本 4.3 寸通用自动解析（零硬编码地址）**：
  - `emulator/container_reader.py` 自动识别加密 NinebotTea OTA（`.bin`）、已解密分区容器、原始 FIT 镜像（`0xD00DFEED`）及裸 RV32 镜像，不绑定任何固件版本号或 SHA-256。
  - `emulator/rom.py` 内置标准 FDT/FIT 解析器与 `-rom1fs-` 解析器，自动根据各 `RAW TFATFS` 分区头中的目标路径挂载 `/data/romfs/*.rfs`、`/data/Font/*.ttf` 等资源，不依赖固定分区序号。
  - `emulator/firmware_resolver.py` 启动时自动扫描 RV32 + XThead 机器码特征与交叉引用，动态定位厂商 CSR、CLIC/PendSV 上下文切换、Timer、OTP、ADC、QSPI、UART、VE JPEG/PNG 硬件解码、DE VSYNC、DFS 文件接口、LVGL 刷新及九号遥测/按键回调，缺失可选符号时自动平滑降级。
  - 支持**增量 / Safe-Slot 仅 OS 固件**：通过 `--base-ota`（或界面「基础原厂包」）自动合并原厂 `/data` 资源并叠加新固件中的 `RAW TFATFS` 分区。
- **纯 Python RV32I 实时加速（零外部编译器依赖）**：
  - `emulator/fast_accel.py` 内置纯 Python RV32I 迷你汇编器，无需安装 GCC 工具链，自动按当前固件解析地址生成本地加速桩（Native Timer、PendSV 快路径、ROMFS/字体内存映射及预解码 RGB565 DMA Blit），实现接近 **1.0× 现实时间** 的流畅渲染。
- **高分屏实时工作台（`cockpit_gui.py`）**：
  - 支持 1× / 1.5× / 2× 缩放、实时 480×272 帧率与节拍监控、一键截图。
  - 车把四键操控（上/下/中键 OK/右后自定义，支持短按、双击、长按与键盘快捷键 `↑`/`↓`/`Enter`/`Space`/`C`）。
  - 实时车速/功率/电量/续航滑块、6 档位切换、7 路原厂指示灯与 Wi-Fi 开关、内存自定义主题热切换。

## 环境准备

1. **安装 Python 3.10+** 及依赖：
   ```bash
   pip install -r requirements.txt
   ```
   *(Linux 用户若系统未自带 Tk，请同时安装 `python3-tk`)*

2. **安装 QEMU (`qemu-system-riscv32`)**（支持 XThead 扩展，建议 QEMU 9.0+）：
   - **Windows**：
     ```powershell
     winget install SoftwareFreedomConservancy.QEMU
     ```
     或将便携版 `qemu-system-riscv32.exe` 及其 DLL 放入本目录的 `qemu/` 文件夹，或设置环境变量 `QEMU_RISCV32`。
   - **macOS**：
     ```bash
     brew install qemu
     ```
   - **Ubuntu / Debian**：
     ```bash
     sudo apt install qemu-system-misc python3-tk
     ```

## 快速开始

### 1. 桌面图形界面（推荐）
- **Windows**：双击 `Start-Emulator.cmd`（也可直接将任意 4.3 寸 `.bin` 固件拖放到 `Start-Emulator.cmd` 上启动）。
- **macOS / Linux / 命令行**：
  ```bash
  python -m emulator.cli --gui
  # 或直接指定固件：
  python -m emulator.cli --gui /path/to/your_43_tft_ota.bin
  ```
- 若要测试仅包含 OS 分区的自定义/增量包，可同时传入原厂完整包提供字体与主题资源：
  ```bash
  python -m emulator.cli --gui /path/to/custom_os_only.bin --base-ota /path/to/stock_full_ota.bin
  ```

### 2. 固件结构与兼容性自检（无需 QEMU）
运行 `--inspect` 即可检查任意 4.3 寸固件的分区表、资源路径及所有 RV32 钩子的自动解析结果：
```bash
python -m emulator.cli --inspect /path/to/your_43_tft_ota.bin
```

### 3. 命令行自动化回归与截帧
```bash
# 自然开机 + 注入车速 42 km/h、电量 78%、功率 1950W + 导出 480x272 PNG
python -m emulator.cli --ota /path/to/your_43_tft_ota.bin \
  --ticks 2600 --fast-idle --speed 42 --battery 78 --power-watts 1950 \
  --frame snapshots/home.png

# 注入车把按键（长按中键 -> 单击下键）
python -m emulator.cli --ota /path/to/your_43_tft_ota.bin \
  --ticks 2900 --fast-idle --speed 42 --battery 78 \
  --key middle:long --key down:click --frame snapshots/menu.png

# 内存自定义主题对比（不修改磁盘原固件）
python -m emulator.cli --ota /path/to/your_43_tft_ota.bin \
  --ticks 2600 --fast-idle --custom-theme demo --frame snapshots/custom_theme.png
```
### 4.对于获取固件
本仓库不提供任何固件，固件获取请从正规渠道获取。

## 目录结构
```text
ninebot-43-emulator/
├── Start-Emulator.cmd          # Windows 一键启动 / 拖拽加载入口
├── start_emulator.sh           # macOS / Linux 启动入口
├── requirements.txt            # Python 依赖 (numpy, Pillow)
├── LICENSE                     # MIT 开源许可证
├── docs/
│   └── ARCHITECTURE.md         # 模拟架构与通用 RV32 特征解析说明
└── emulator/
    ├── cli.py                  # CLI & GUI 统一入口 (--inspect / --gui / 批处理)
    ├── cockpit_gui.py          # 高分屏实时桌面控制台 (Tkinter + Pillow)
    ├── qemu_board.py           # QEMU RV32 主板模拟核心 (CLIC/VE/DE/UART/SPI/LVGL)
    ├── firmware_resolver.py    # 4.3 寸各版本 RV32 符号与钩子自动解析器
    ├── fast_accel.py           # 纯 Python RV32I 加速桩汇编器与预加载缓存
    ├── container_reader.py     # NinebotTea OTA / FIT / RV32 通用读取器
    ├── rom.py                  # 分区表、FDT/FIT 与 -rom1fs- 解析器
    ├── guest_assets.py         # 只读 /data/* 虚拟文件系统映射
    └── custom_theme.py         # 内存 SKIN / -rom1fs- 主题重建工具
```

## 开源许可

本仓库代码采用 [MIT License](LICENSE) 开源。若本地附带 QEMU 二进制文件，请遵守 QEMU 自身的 GPLv2/LGPL 许可要求且勿将私有固件提交至公开仓库。
