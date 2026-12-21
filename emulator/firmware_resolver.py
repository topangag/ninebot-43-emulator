"""Universal RV32 + XThead binary symbol & hook resolver for Ninebot 4.3-inch TFT firmware.

Automatically scans ArtInChip D13x (Luban-Lite / RT-Thread / LVGL v9) firmware binaries
to locate vendor CSR instructions, CLIC/PendSV context switching, hardware peripheral
polling loops (Timer, OTP, ADC, SPI, UART, VE JPEG/PNG, DE VSYNC), POSIX DFS asset
wrappers, LVGL flush, and Ninebot telemetry/key injection hooks — without hardcoding
offsets to any single OTA version.
"""
from dataclasses import dataclass, field
import struct
from typing import Dict, List, Optional, Tuple


VENDOR_CSRS = {0x307, 0x7C0, 0x7C1, 0x7C5, 0x7E1}


def _sign_ext(val: int, bits: int) -> int:
    sign = 1 << (bits - 1)
    return (val & (sign - 1)) - (val & sign)


def _decode_c_addi_sp(half: int) -> Optional[int]:
    """Decode compressed stack allocation (c.addi16sp or c.addi sp, -imm) -> positive bytes."""
    if (half & 0xEF83) == 0x6101:  # c.addi16sp (nzimm != 0)
        imm = (
            (((half >> 12) & 1) << 9)
            | (((half >> 6) & 1) << 4)
            | (((half >> 5) & 1) << 6)
            | (((half >> 3) & 3) << 7)
            | (((half >> 2) & 1) << 5)
        )
        signed = _sign_ext(imm, 10)
        return -signed if signed < 0 else None
    if (half & 0xEF83) == 0x0101:  # c.addi sp, imm
        imm = (((half >> 12) & 1) << 5) | ((half >> 2) & 0x1F)
        signed = _sign_ext(imm, 6)
        return -signed if signed < 0 else None
    return None


def _decode_lui_addi_pair(code: bytes, off: int) -> Optional[Tuple[int, int]]:
    """Decode `lui rd, hi` followed within 12 bytes by `addi/lw/sw ..., lo(rd)` -> (rd, addr)."""
    if off + 8 > len(code):
        return None
    w1, = struct.unpack_from("<I", code, off)
    if (w1 & 0x7F) != 0x37:
        return None
    rd = (w1 >> 7) & 31
    hi = w1 & 0xFFFFF000
    for delta in (4, 6, 8, 10, 12):
        if off + delta + 4 > len(code):
            break
        w2, = struct.unpack_from("<I", code, off + delta)
        op2 = w2 & 0x7F
        if op2 in (0x13, 0x03) and ((w2 >> 15) & 31) == rd:
            lo = _sign_ext(w2 >> 20, 12)
            return rd, (hi + lo) & 0xFFFFFFFF
        if op2 == 0x23 and ((w2 >> 15) & 31) == rd:
            lo = _sign_ext((((w2 >> 25) & 0x7F) << 5) | ((w2 >> 7) & 0x1F), 12)
            return rd, (hi + lo) & 0xFFFFFFFF
    return None


def _decode_auipc_addi_pair(code: bytes, off: int, base: int) -> Optional[Tuple[int, int]]:
    """Decode `auipc rd, hi` followed by `addi/lw rd2, lo(rd)` -> (rd, target_addr)."""
    if off + 8 > len(code):
        return None
    w1, = struct.unpack_from("<I", code, off)
    if (w1 & 0x7F) != 0x17:
        return None
    rd = (w1 >> 7) & 31
    pc = base + off
    hi = w1 & 0xFFFFF000
    for delta in (4, 6, 8):
        if off + delta + 4 > len(code):
            break
        w2, = struct.unpack_from("<I", code, off + delta)
        if (w2 & 0x7F) in (0x13, 0x03) and ((w2 >> 15) & 31) == rd:
            lo = _sign_ext(w2 >> 20, 12)
            return rd, (pc + hi + lo) & 0xFFFFFFFF
    return None


def _find_all(code: bytes, pat: bytes, start: int = 0, end: Optional[int] = None) -> List[int]:
    out = []
    if end is None:
        end = len(code)
    pos = start
    while True:
        idx = code.find(pat, pos, end)
        if idx < 0:
            break
        out.append(idx)
        pos = idx + 2
    return out


def _find_unique(code: bytes, pat: bytes, delta: int = 0, base: int = 0x40000000,
                 start: int = 0, end: Optional[int] = None, pick: str = "unique") -> Optional[int]:
    hits = _find_all(code, pat, start, end)
    if not hits:
        return None
    if pick == "unique" and len(hits) != 1:
        return None
    idx = hits[0] if pick in ("unique", "first") else hits[-1]
    return base + idx + delta


def _estimate_text_end(code: bytes) -> int:
    """Estimate the end of the RV32 .text section (before .rodata strings)."""
    # Most ArtInChip Luban-Lite 4.3" builds place .rodata after ~0x200000..0x240000.
    # Search for a long ASCII string block or cap at min(len(code), 0x260000).
    for marker in (b"RT-Thread", b"/data/romfs/", b"lv_obj"):
        idx = code.find(marker, 0x100000)
        if idx > 0x180000:
            return min(len(code), (idx + 0x10000) & ~0xFFF)
    return min(len(code), 0x240000)


def decode_de_vsync_flag_from_isr(isr_bytes: bytes) -> Optional[int]:
    """Decode DE_VSYNC_WAIT_FLAG RAM address directly from DE_ISR machine code."""
    lui_hits = []
    for off in range(0, min(len(isr_bytes), 0x80) - 8, 2):
        pair = _decode_lui_addi_pair(isr_bytes, off)
        if pair is not None:
            _, addr = pair
            if 0x40300000 <= addr < 0x42000000:
                lui_hits.append(addr)
    # In ArtInChip aic_de_irq_handler, the first RAM lui+addi is g_de_dev / reg struct
    # and the second distinct RAM lui+addi is the vsync wait flag (or vice versa if identical).
    if len(lui_hits) >= 2:
        return lui_hits[1]
    return lui_hits[0] if lui_hits else None


@dataclass
class FirmwareProfile:
    base: int
    code_size: int
    # Vendor CSR instruction offsets (relative to base)
    csr_sites: List[int] = field(default_factory=list)
    # Core CLIC / RT-Thread context switch
    irq_entry: Optional[int] = None
    ipop: Optional[int] = None
    trap_entry: Optional[int] = None
    first_irq: Optional[int] = None
    pendsv_entry: Optional[int] = None
    pendsv_resume: Optional[int] = None
    pendsv_after_t0: Optional[int] = None
    switch_request_ret: Optional[int] = None
    switch_request_bp: Optional[int] = None
    ctx_restore_swap: Optional[int] = None
    ctx_restore_mret: Optional[int] = None
    restore_irq_entry: Optional[int] = None
    restore_irq_ret: Optional[int] = None
    irq_handlers: Optional[int] = None
    # Timer / Idle / Console
    timer_read: Optional[int] = None
    idle: Optional[int] = None
    console_poll: Optional[int] = None
    # Hardware peripherals
    otp_hook: Optional[int] = None
    adc_hook: Optional[int] = None
    spi_status: Optional[int] = None
    spi_rx: Optional[int] = None
    spi_xfer: Optional[int] = None
    uart_dlab: Optional[int] = None
    uart_iir: Optional[int] = None
    ve_jpeg_start: Optional[int] = None
    ve_png_start: Optional[int] = None
    de_vsync_wait_flag: Optional[int] = None
    # DFS POSIX asset I/O
    asset_open: Optional[int] = None
    asset_close: Optional[int] = None
    asset_read: Optional[int] = None
    asset_seek: Optional[int] = None
    asset_stack_deltas: Dict[int, int] = field(default_factory=dict)
    # LVGL & Display
    lvgl_flush: Optional[int] = None
    lvgl_flush_stack_delta: int = 0x40
    lv_disp_buffers: Optional[int] = None
    fb_alloc: Optional[int] = None
    # Ninebot Interactive / Telemetry / Keys (optional)
    lvgl_loop_hook: Optional[int] = None
    lvgl_cmd_return: Optional[int] = None
    lvgl_loop_lui_val: int = 0x07A0D000
    set_exchanged_data: Optional[int] = None
    process_power_on: Optional[int] = None
    hardkey_cb_hook: Optional[int] = None
    view_switch_hook: Optional[int] = None
    view_switch_lui_val: Optional[int] = None
    # Optional tickless idle acceleration symbols
    rt_tick_addr: Optional[int] = None
    rt_soft_timer_list: Optional[int] = None
    rt_hard_timer_list: Optional[int] = None
    lv_tick_sys_time: Optional[int] = None

    def missing_required(self) -> List[str]:
        required = (
            "irq_entry", "ipop", "first_irq", "pendsv_entry", "switch_request_bp",
            "ctx_restore_swap", "restore_irq_ret", "irq_handlers", "timer_read",
            "idle", "otp_hook", "adc_hook", "spi_status", "spi_rx", "spi_xfer",
            "uart_dlab", "uart_iir", "ve_jpeg_start", "ve_png_start", "lvgl_flush",
        )
        return [name for name in required if getattr(self, name) is None]

    def summary(self) -> dict:
        out = {"base": hex(self.base), "code_size": self.code_size, "csr_count": len(self.csr_sites)}
        for k, v in self.__dict__.items():
            if k in ("base", "code_size", "csr_sites", "asset_stack_deltas"):
                continue
            out[k] = hex(v) if isinstance(v, int) else v
        out["missing_required"] = self.missing_required()
        return out


def resolve_firmware(code: bytes, base: int = 0x40000000) -> FirmwareProfile:
    """Scan any Ninebot 4.3-inch ArtInChip D13x RV32 binary and build a FirmwareProfile."""
    p = FirmwareProfile(base=base, code_size=len(code))
    text_end = _estimate_text_end(code)

    # 1. Scan all vendor XThead/CLIC CSR instructions in .text
    for off in range(0, text_end - 4, 2):
        w, = struct.unpack_from("<I", code, off)
        if (w & 0x7F) == 0x73:
            f3 = (w >> 12) & 7
            csr = w >> 20
            if f3 in (1, 2) and csr in VENDOR_CSRS:
                p.csr_sites.append(off)

    # 2. Core CLIC / RT-Thread startup & context switch (first 0x2000 bytes)
    boot_end = min(len(code), 0x2000)
    p.ipop = _find_unique(code, bytes.fromhex("0b005000"), 0, base, 0, boot_end, pick="first")
    if p.ipop is not None:
        # irq_entry is immediately after th.ipush (0b004000) preceding ipop
        p.irq_entry = _find_unique(code, bytes.fromhex("0b004000"), 4, base, 0, p.ipop - base, pick="last")
        # Decode IRQ_HANDLERS from `csrr t1, mcause` (73 23 20 34) + `auipc` inside irq_entry..ipop
        if p.irq_entry is not None:
            s_off = p.irq_entry - base
            e_off = p.ipop - base
            mcause_off = code.find(bytes.fromhex("73232034"), s_off, e_off)
            if mcause_off >= 0:
                for scan in range(mcause_off + 4, min(e_off, mcause_off + 32), 2):
                    pair = _decode_auipc_addi_pair(code, scan, base)
                    if pair is not None and 0x40300000 <= pair[1] < 0x42000000:
                        p.irq_handlers = pair[1]
                        break
        # Trap handler: `csrr t0, mcause` (f3 22 20 34) shortly after ipop
        trap_mc = code.find(bytes.fromhex("f3222034"), p.ipop - base, boot_end)
        if trap_mc > 0x20:
            # Step back to 16-byte aligned trap entry
            p.trap_entry = base + ((trap_mc - 0x10) & ~0xF)

    p.first_irq = _find_unique(code, bytes.fromhex("0b00a00173600430"), 8, base, 0, boot_end, pick="first")
    p.pendsv_entry = _find_unique(code, bytes.fromhex("73110134232e51fe232c61fe"), 0, base, 0, boot_end, pick="first")
    if p.pendsv_entry is not None:
        p.pendsv_resume = p.pendsv_entry + 4
        p.pendsv_after_t0 = p.pendsv_entry + 8
        p.switch_request_ret = p.pendsv_entry - 4
        p.switch_request_bp = p.pendsv_entry - 2

    p.ctx_restore_swap = _find_unique(code, bytes.fromhex("7311013473002030"), 0, base, 0, boot_end, pick="first")
    if p.ctx_restore_swap is not None:
        p.ctx_restore_mret = p.ctx_restore_swap + 4
        rest = code.find(bytes.fromhex("731005308280"), p.ctx_restore_swap - base, min(boot_end, p.ctx_restore_swap - base + 0x40))
        if rest >= 0:
            p.restore_irq_entry = base + rest
            p.restore_irq_ret = base + rest + 4

    # 3. Timer read (safe 64-bit mtime loop at 0x2000bff8)
    p.timer_read = _find_unique(
        code, bytes.fromhex("b7c7002003a887ff83a8c7ff03a587ff"), 0, base, 0, text_end, pick="first"
    )
    if p.timer_read is None:
        p.timer_read = _find_unique(
            code, bytes.fromhex("b7c7002003a887ff83a8c7ff"), 0, base, 0, text_end, pick="last"
        )

    # 4. Idle & Console Poll
    p.idle = _find_unique(code, bytes.fromhex("01448bc7844491c382970504e31b44ff"), 0, base, 0, text_end)
    p.console_poll = _find_unique(code, bytes.fromhex("aa85e34d05feed4780406315f5008547"), 0, base, 0, text_end)

    # 5. ArtInChip D13x Peripheral HAL hooks
    p.otp_hook = _find_unique(code, bytes.fromhex("0f0040013367070198c398430f002008418b65ff"), 10, base, 0, text_end)
    p.adc_hook = _find_unique(code, bytes.fromhex("0f004001232006011c420f002008858be5ff1c420f002008"), 8, base, 0, text_end)
    p.spi_status = _find_unique(code, bytes.fromhex("1c400f002008b3f7270181cb"), 0, base, 0, text_end)
    p.spi_rx = _find_unique(code, bytes.fromhex("83a70a000f00200893f7f70f"), 0, base, 0, text_end)
    p.spi_xfer = _find_unique(code, bytes.fromhex("797122d426d24ad04ece52cc56ca5ac85ec606d6ae8bb284"), 0, base, 0, text_end)
    p.uart_dlab = _find_unique(code, bytes.fromhex("23a27401dc4493f7f7f7dcc4938704089c5b"), 16, base, 0, text_end)
    p.uart_iir = _find_unique(code, bytes.fromhex("8bc7a74088473d898280"), 4, base, 0, text_end)
    p.ve_jpeg_start = _find_unique(code, bytes.fromhex("0f0040015c5c9387072084c36800"), 12, base, 0, text_end)
    p.ve_png_start = _find_unique(code, bytes.fromhex("0f0040013c5498469387871498c36800"), 14, base, 0, text_end)

    # 6. POSIX DFS open / close / read / lseek wrappers
    p.asset_open = _find_unique(code, bytes.fromhex("39714ac84ec606ce22cc26ca2a89ae8932d436d6"), 0, base, 0, text_end)
    p.asset_close = _find_unique(code, bytes.fromhex("411106c622c426c2efe0bfb911e95d55"), 0, base, 0, text_end)
    p.asset_read = _find_unique(code, bytes.fromhex("01112ec632c406ce22cc26caefe07fb5"), 0, base, 0, text_end)
    p.asset_seek = _find_unique(code, bytes.fromhex("011122cc32c606ce26ca4ac82e84efe0"), 0, base, 0, text_end)
    for addr, default_delta in (
        (p.asset_open, 64),
        (p.asset_close, 16),
        (p.asset_read, 32),
        (p.asset_seek, 32),
    ):
        if addr is not None:
            half, = struct.unpack_from("<H", code, addr - base)
            decoded = _decode_c_addi_sp(half)
            p.asset_stack_deltas[addr] = decoded if decoded is not None else default_delta

    # 7. LVGL Flush & Display
    p.lvgl_flush = _find_unique(code, bytes.fromhex("397106de22dc26da4ad8aa844ed652d4"), 0, base, 0, text_end)
    if p.lvgl_flush is not None:
        half, = struct.unpack_from("<H", code, p.lvgl_flush - base)
        decoded = _decode_c_addi_sp(half)
        if decoded is not None:
            p.lvgl_flush_stack_delta = decoded
        # lv_disp_buffers call is typically within +0x300 bytes after lvgl_flush
        p.lv_disp_buffers = _find_unique(
            code, bytes.fromhex("a68605475286d6854e85ef70"), 10, base,
            p.lvgl_flush - base, min(text_end, p.lvgl_flush - base + 0x400), pick="first"
        )
    p.fb_alloc = _find_unique(code, bytes.fromhex("938606710946930500020605efc0594828d8"), 16, base, 0, text_end)

    # 8. Ninebot Interactive / Telemetry / Key hooks (PROP_POWER_ON_MODE = 0x07a0cb02)
    # Find `lui a0, 0x07a0d; addi a0, a0, -0x4fe` (37 d5 a0 07 13 05 25 b0)
    power_prop_hits = _find_all(code, bytes.fromhex("37d5a007130525b0"), 0, text_end)
    if power_prop_hits:
        # Prefer the hit inside the LVGL main loop (the last hit, or the one followed by auipc+jalr)
        chosen = power_prop_hits[-1]
        p.lvgl_loop_hook = base + chosen
        p.lvgl_cmd_return = base + chosen + 4
        p.lvgl_loop_lui_val = 0x07A0D000

    p.set_exchanged_data = _find_unique(
        code, bytes.fromhex("797122d4375443409307043483d6470a06d626d24ad04ece"), 0, base, 0, text_end
    )
    if p.set_exchanged_data is None:
        # Version-independent fallback: match prologue + `srli a2, a0, 19` (13 56 35 01) + branch
        for hit in _find_all(code, bytes.fromhex("06d626d24ad04ece52cc2ec613563501"), 0, text_end):
            if hit >= 16:
                p.set_exchanged_data = base + hit - 16
                break

    p.process_power_on = _find_unique(
        code, bytes.fromhex("9307f00f630ff5320111aa8522cc2a84"), 0, base, 0, text_end
    )
    p.hardkey_cb_hook = _find_unique(
        code, bytes.fromhex("83270a028345090003c509008297"), 12, base, 0, text_end
    )
    # Optional view_switch_hook
    vs_hit = _find_unique(code, bytes.fromhex("8d450d45175312006700a33b"), 12, base, 0, text_end)
    if vs_hit is not None:
        w, = struct.unpack_from("<I", code, vs_hit - base)
        if (w & 0x7F) == 0x37 and ((w >> 7) & 31) == 12:  # lui a2, imm
            p.view_switch_hook = vs_hit
            p.view_switch_lui_val = w & 0xFFFFF000

    # 9. Optional RT-Thread tickless idle symbols
    # rt_tick_get() & rt_tick_get_millisecond(): `lui a5, hi; lw a0, lo(a5); ret` (82 80) near IDLE.
    # Picking the address referenced >= 2 times uniquely identifies rt_tick (vs single-use getters).
    if p.idle is not None:
        search_lo = max(0, (p.idle - base) - 0x2000)
        search_hi = min(text_end, (p.idle - base) + 0x2000)
        getter_counts: Dict[int, int] = {}
        for off in range(search_lo, search_hi - 10, 2):
            w1, w2 = struct.unpack_from("<II", code, off)
            h3, = struct.unpack_from("<H", code, off + 8)
            # lui a5, hi; lw a0, lo(a5); c.jr ra
            if (w1 & 0xFFF) == 0x7B7 and (w2 & 0x000FFFFF) == 0x0007A503 and h3 == 0x8082:
                hi = w1 & 0xFFFFF000
                lo = _sign_ext(w2 >> 20, 12)
                addr = (hi + lo) & 0xFFFFFFFF
                if 0x40300000 <= addr < 0x42000000:
                    getter_counts[addr] = getter_counts.get(addr, 0) + 1
        multi = [addr for addr, cnt in getter_counts.items() if cnt >= 2]
        if len(multi) == 1:
            p.rt_tick_addr = multi[0]
        elif multi:
            p.rt_tick_addr = multi[0]
        # Locate RT_SOFT_TIMER_LIST & RT_HARD_TIMER_LIST via (addr, addr + 8) pair in rt_timer_check
        if p.rt_tick_addr is not None:
            pair_hits: List[int] = []
            for off in range(p.idle - base, min(text_end, (p.idle - base) + 0x4000), 2):
                pair = _decode_lui_addi_pair(code, off)
                if pair is not None:
                    _, addr = pair
                    if p.rt_tick_addr + 0x1000 <= addr <= p.rt_tick_addr + 0x2000 and (addr & 3) == 0:
                        for off2 in range(off + 4, min(text_end, off + 0x80), 2):
                            pair2 = _decode_lui_addi_pair(code, off2)
                            if pair2 is not None and pair2[1] == addr + 8:
                                pair_hits.append(addr)
                                break
            if pair_hits:
                p.rt_soft_timer_list = pair_hits[-1]
                p.rt_hard_timer_list = pair_hits[-1] + 8

    # lv_tick_set_cb(): `lui a5, hi; sw a0, lo(a5); ret` inside LVGL region (last match is tick cb)
    if p.lvgl_flush is not None:
        lv_lo = max(0, (p.lvgl_flush - base) + 0x10000)
        lv_hi = min(text_end, (p.lvgl_flush - base) + 0x40000)
        lv_cands: List[int] = []
        for off in range(lv_lo, lv_hi - 10, 2):
            w1, w2 = struct.unpack_from("<II", code, off)
            h3, = struct.unpack_from("<H", code, off + 8)
            # lui a5, hi; sw a0, lo(a5); c.jr ra
            if (w1 & 0xFFF) == 0x7B7 and (w2 & 0x01FFF07F) == 0x00A7A023 and h3 == 0x8082:
                hi = w1 & 0xFFFFF000
                lo = _sign_ext((((w2 >> 25) & 0x7F) << 5) | ((w2 >> 7) & 0x1F), 12)
                cb_addr = (hi + lo) & 0xFFFFFFFF
                if 0x40400000 <= cb_addr < 0x42000000:
                    lv_cands.append(cb_addr - 8)
        if lv_cands:
            p.lv_tick_sys_time = lv_cands[-1]

    return p
