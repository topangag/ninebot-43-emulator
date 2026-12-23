# Ninebot 4.3" TFT Universal QEMU Emulator

离线运行九号（Ninebot）各版本 **4.3 寸彩屏仪表**（ArtInChip D13x RV32 + XThead、RT-Thread、LVGL v9、480×272 RGB565）固件的开源 PC 模拟器。

> **极致性能优化 · 基本可完全复现车机显示效果**
> - 通过 **Windows 本地进程直读内存（`gpa2hva` + `ReadProcessMemory`）**、**纯 Python RV32I 原生中断/PendSV/DMA 加速桩**、**ArtInChip DE 显示控制器双缓冲整帧扫描输出** 与 **有界 Tickless 实时时钟调度**，实现稳定 **1.00× 现实时间倍率**、**40+ FPS 完整 DE 整帧刷新**，无局部撕裂与明显卡顿，基本可完全复现真实车机开机自检、动态壁纸、表盘动画与车况切换的显示效果。

> **免责声明与边界说明**
> - **本仓库不包含任何原厂固件（`.bin`）、主题资源（`.rfs`）、字体（`.ttf`）或设备元数据**。用户需自行提供合法获取的 4.3 寸仪表 OTA 固件文件，本工具仅以只读方式在内存中解密与运行。
> - **离线模拟 ≠ 实车验证**：本模拟器仅在 PC 端通过 QEMU 模拟显示、资源挂载、车况遥测与车把按键交互，不模拟真实 SPI NAND、BLE 协处理器、车身 CAN/UART 实车协议或实车 OTA 验签。

## 核心特性

- **极致性能优化，基本可完全复现车机显示效果**：
  - **零 GDB 往返原生中断桩**：纯 Python 两遍 RV32I 汇编器动态生成 CLIC 中断现场保存/恢复与 PendSV 上下文切换桩（`0x3FFF8400` / `0x3FFF8500`），中断与线程切换完全在 RV32 端原生完成。
  - **本地虚拟 RAM 直读**：在 Windows 64 位下通过 QEMU `gpa2hva` 校验并映射 1056 MiB 连续客户机内存，QEMU 暂停瞬间直接通过 `ReadProcessMemory` 毫秒级读出 480×272 RGB565 帧缓冲（非 Windows 或校验失败自动无缝回退 GDB）。
  - **DE 硬件前端双缓冲整帧扫描**：实时预览模式不再在 LVGL 局部脏矩形刷新时截屏，而是监听 ArtInChip DE UI 图层（`0x18A000C0`）前缓冲翻转后一次性读取完整 480×272 RGB565 整帧，杜绝半帧撕裂与中间状态。
  - **VE JPEG/PNG 硬件解码 RAM DMA 预热**：开机动画/动态壁纸 JPEG（RGB565）与 PNG（16 字节对齐 BGRA）预解码至客户机高速缓存区（`0x30000000+`），由原生 RV32 DMA 桩直接拷贝。
  - **有界 Tickless 空闲时钟 & 4ms 低延迟 UI**：单次时钟推进上限 25ms，空闲时主动检查 DE VSYNC 与 UART 中断，配合 `timeBeginPeriod(1)` 与 4ms Tk 刷新轮询，实测开机自检扫表与 40 次连续变速均稳定维持 **0.98× ~ 1.00× 实时倍率**（开机数字扫表 45~47 帧、最大帧间隔 35~42ms；变速整帧刷新 ~40.8 FPS，P95 间隔 43.7ms）。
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

# 模拟 App 无线热推送：先以 A 主题开机，第 2400 tick 不重启推送 B 主题
python -m emulator.cli --ota /path/to/os31_safe_slot.bin --base-ota /path/to/stock_full_ota.bin \
  --nbtheme A.nbtheme --hot-theme 2400:B.nbtheme \
  --ticks 3600 --fast-idle --speed 0 --frame snapshots/hot_push.png
```

> **为什么需要热推送**：`--nbtheme` 只模拟「主题已在开机时挂载」的冷启动。车机上用 App 推送主题时，
> 固件（OS3.1 自定义模块的 `theme_load_path` → `theme_prepare_layout`）会**复用上一个主题已创建的 LVGL 对象**，
> 只在槽位类型（图片 / box·bar / 数字池）变化时新建对象，而 LVGL 的绘制层级取决于对象创建顺序。
> 因此同一个主题，冷启动显示正常，热推送到另一个主题之上时，后层元素可能盖住数字。`--hot-theme`
> 把新的 `active.rfs` 写入客户机内存，并直接调用固件自己的 `theme_load_path("/data/themes/active.rfs")`
> （与车机 COMMIT 相同的代码路径，地址自动扫描解析）；GUI 中对应「热推送…」按钮。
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
