# 技术架构与多版本通用适配说明

## 1. 硬件平台抽象（ArtInChip D13x 4.3" 共性）

九号 4.3 寸彩屏仪表采用 **ArtInChip D13x（Luban-Lite SDK）** 平台：
- **CPU**：RISC-V 32-bit（玄铁 XThead 扩展：`xtheadba/memidx/bb/condmov/mac/sync/cmo`）
- **RTOS & GUI**：RT-Thread + LVGL v9，480×272 RGB565 双缓冲
- **固定 SoC 外设基址与中断号**：
  - `DE`（Display Engine）：`0x18A00000`，`DE_IRQ = 59`
  - `VE`（Video Engine JPEG/PNG 硬件解码）：`0x18C00000`，`VE_IRQ = 61`
  - `UART0..3`：`0x18710000 + 0x1000 * n`，`IRQ = 0x4C + n`
  - `SID / OTP`：`0x19010000`，`GPAI / ADC`：`0x19250004`
  - `CLINT mtime`：`0x2000BFF8`，`CLIC PendSV`：`0x2080100C`

## 2. 如何实现各版本 4.3 寸固件通用

1. **容器与分区解耦（`container_reader.py` + `rom.py`）**：
   - 自动检测 NinebotTea 加密包、明文分区表、裸 FIT（`0xD00DFEED`）或裸 RV32 镜像。
   - 使用标准 Flattened Device Tree (FDT) 状态机解析 FIT 头部，提取 `load` 地址、`data-size`/`data-offset` 并校验内置 hash（MD5/SHA1/SHA256），不依赖固定字节偏移。
   - 自动读取所有 `RAW TFATFS` 分区头偏移 `0x30` 处的挂载路径（如 `/data/romfs/default.rfs`、`/data/Font/*.ttf`），动态注册到 `GuestAssets`。
2. **RV32 机器码特征解析（`firmware_resolver.py`）**：
   - **厂商 CSR**：扫描 `.text` 段中所有访问 `0x307/0x7C0/0x7C1/0x7C5/0x7E1` 的 CSR 读写指令。
   - **CLIC 中断表与上下文切换**：通过 `th.ipush` / `th.ipop` / `csrrw sp, mscratch, sp` 等唯一指令序列定位入口，并直接从 `csrr t1, mcause` 后的 `auipc + addi` 指令解码 `IRQ_HANDLERS` RAM 地址。
   - **外设与中断动态校验**：`VE_ISR`、`DE_ISR`、`UART_ISR` 在运行时直接从 `IRQ_HANDLERS[irq]` 校验是否为有效代码地址；`DE_VSYNC_WAIT_FLAG` 直接从 `DE_ISR` 机器码中的 `lui + addi` 解码。
   - **显示缓冲自适应**：优先通过 `fb_alloc` 捕获，若版本差异导致未命中则直接从 ArtInChip DE 寄存器（`0x18A000C0..0x18A000CF`）读取当前扫描输出地址。
   - **遥测与车把按键**：通过九号通用属性 ID（如 `PROP_POWER_ON_MODE = 0x07A0CB02`）定位 LVGL 主循环注入点及 `set_exchanged_data`，缺失时自动降级为纯显示模拟。
3. **无 GCC 依赖的极致实时加速（`fast_accel.py` + `qemu_board.py`）**：
   - 内置纯 Python RV32I 两遍汇编器，根据当前固件的 `FirmwareProfile` 动态生成本地加速桩并写入 `0x3FFF8000`，省去外部 RISC-V 工具链依赖：
     - `0x3FFF8000 / 0x3FFF8080`：`rt_hw_interrupt_enable` & PendSV 快路径
     - `0x3FFF80A0 / 0x3FFF8180`：ROMFS / 字体资源直读 `read` / `lseek` 内存映射
     - `0x3FFF8240 / 0x3FFF8600`：VE JPEG RGB565 与 PNG BGRA 预解码 RAM DMA 拷贝桩
     - `0x3FFF8400 / 0x3FFF8500`：实时预览原生 CLIC 中断保存/恢复与 PendSV 切换桩（零 GDB 往返）
   - **本地进程内存直读**：Windows 64 位下在实时预览模式启动时通过 QEMU `gpa2hva` 校验 1056 MiB 客户机平坦内存基址，仅在 QEMU 暂停于断点时使用 `ReadProcessMemory` 读取帧缓冲与内核状态，校验失败或跨平台自动回退标准 GDB RSP。
   - **DE 双缓冲整帧扫描输出**：实时预览模式移除 `LVGL_FLUSH` 断点，在 `IDLE` / `CONSOLE_POLL` 时读取 DE UI 图层前缓冲地址并校验双缓冲边界，仅在发生前缓冲切换时一次性读取完整 480×272 RGB565 整帧，避免局部刷新撕裂并大幅降低主机开销。
