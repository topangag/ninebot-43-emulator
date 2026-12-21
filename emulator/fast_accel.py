"""Pure-Python RV32I native acceleration stubs & preloader for QEMU live desktop mode.

Zero external compiler / GCC toolchain required! Dynamically assembles native RV32I
stubs parameterized by the resolved FirmwareProfile addresses so acceleration works
across different Ninebot 4.3-inch firmware versions:
  - Native TIMER_READ (0x2000bff8 += 40)
  - Native PendSV / rt_hw_interrupt_enable & SWITCH_REQUEST fast path
  - Native GuestAssets READ & SEEK (when prologue matches; safe fallback otherwise)
  - Native VE RGB565 strided blit from pre-decoded RAM cache (0x30000000+)
"""
import hashlib
import io
import json
import struct
import tempfile
import zlib
from pathlib import Path

from .rom import read_rom

STUB_BASE = 0x3FFF8000
SLOT_TABLE = 0x3FFF9000      # 8 x 16B: {uint32_t base, size, pos, active}
BLIT_ARGS = 0x3FFF9100       # 5 x 4B: {src, dst, row_bytes, height, stride}
LIVE_IRQ_STATE = 0x3FFFA000  # {mcause, resume_pc, old_mcause, old_mstatus, x0..x31, switches}
LIVE_ENTER_PC = STUB_BASE + 0x400
LIVE_EXIT_PC = STUB_BASE + 0x500
LIVE_PNG_PC = STUB_BASE + 0x600
ASSET_RAM_BASE = 0x40A00000
BOOT_CACHE_BASE = 0x30000000

EXPECT_READ_HEAD = bytes.fromhex("01112ec632c406ce")
EXPECT_SEEK_HEAD = bytes.fromhex("011122cc32c606ce")

NATIVE_TIMER_READ = struct.pack(
    "<9I",
    0x2000C7B7,  # lui  a5, 0x2000c
    0xFF87A503,  # lw   a0, -8(a5)
    0xFFC7A583,  # lw   a1, -4(a5)
    0x02850613,  # addi a2, a0, 40   (+10 us)
    0x00A636B3,  # sltu a3, a2, a0
    0x00D586B3,  # add  a3, a1, a3
    0xFEC7AC23,  # sw   a2, -8(a5)
    0xFED7AE23,  # sw   a3, -4(a5)
    0x00008067,  # ret
)

# Register numbers for the mini RV32I assembler
ZERO, RA, SP = 0, 1, 2
T0, T1, T2 = 5, 6, 7
S0 = 8
A0, A1, A2, A5 = 10, 11, 12, 15
T3, T4, T5, T6 = 28, 29, 30, 31


def _jal(pc: int, target: int, rd: int = 0) -> bytes:
    imm = target - pc
    assert -0x100000 <= imm < 0x100000 and (imm & 1) == 0
    u = imm & 0x1FFFFF
    w = (
        (((u >> 20) & 1) << 31)
        | (((u >> 1) & 0x3FF) << 21)
        | (((u >> 11) & 1) << 20)
        | (((u >> 12) & 0xFF) << 12)
        | (rd << 7)
        | 0x6F
    )
    return struct.pack("<I", w)


def _lui_jr(target: int, reg: int = T0) -> bytes:
    hi = (target + 0x800) >> 12
    lo = target - (hi << 12)
    w1 = ((hi & 0xFFFFF) << 12) | (reg << 7) | 0x37
    w2 = ((lo & 0xFFF) << 20) | (reg << 15) | 0x67
    return struct.pack("<2I", w1, w2)


class _MiniRV32:
    """Tiny two-pass RV32I + Zicsr assembler for native emulator stubs."""

    def __init__(self, base: int):
        self.base = base
        self.ops = []
        self.labels = {}
        self.pos = 0

    def org(self, offset: int):
        assert offset >= self.pos
        while self.pos < offset:
            self.emit_u32(0x00000013)  # nop

    def label(self, name: str):
        self.labels[name] = self.pos

    def emit_u32(self, word: int):
        self.ops.append(("raw", word))
        self.pos += 4

    def emit_branch(self, funct3: int, rs1: int, rs2: int, target: str):
        self.ops.append(("b", self.pos, funct3, rs1, rs2, target))
        self.pos += 4

    def emit_j(self, target: str):
        self.ops.append(("j", self.pos, target))
        self.pos += 4

    # RV32I encoders
    def lui(self, rd, imm20):
        self.emit_u32(((imm20 & 0xFFFFF) << 12) | (rd << 7) | 0x37)

    def addi(self, rd, rs1, imm):
        self.emit_u32(((imm & 0xFFF) << 20) | (rs1 << 15) | (0 << 12) | (rd << 7) | 0x13)

    def andi(self, rd, rs1, imm):
        self.emit_u32(((imm & 0xFFF) << 20) | (rs1 << 15) | (7 << 12) | (rd << 7) | 0x13)

    def slli(self, rd, rs1, shamt):
        self.emit_u32(((shamt & 0x1F) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x13)

    def add(self, rd, rs1, rs2):
        self.emit_u32((rs2 << 20) | (rs1 << 15) | (0 << 12) | (rd << 7) | 0x33)

    def sub(self, rd, rs1, rs2):
        self.emit_u32((0x20 << 25) | (rs2 << 20) | (rs1 << 15) | (0 << 12) | (rd << 7) | 0x33)

    def or_(self, rd, rs1, rs2):
        self.emit_u32((rs2 << 20) | (rs1 << 15) | (6 << 12) | (rd << 7) | 0x33)

    def lw(self, rd, imm, rs1):
        self.emit_u32(((imm & 0xFFF) << 20) | (rs1 << 15) | (2 << 12) | (rd << 7) | 0x03)

    def lbu(self, rd, imm, rs1):
        self.emit_u32(((imm & 0xFFF) << 20) | (rs1 << 15) | (4 << 12) | (rd << 7) | 0x03)

    def sw(self, rs2, imm, rs1):
        u = imm & 0xFFF
        self.emit_u32(((u >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (2 << 12) | ((u & 0x1F) << 7) | 0x23)

    def sb(self, rs2, imm, rs1):
        u = imm & 0xFFF
        self.emit_u32(((u >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (0 << 12) | ((u & 0x1F) << 7) | 0x23)

    def jalr(self, rd, rs1, imm):
        self.emit_u32(((imm & 0xFFF) << 20) | (rs1 << 15) | (0 << 12) | (rd << 7) | 0x67)

    def csrrw(self, rd, csr, rs1):
        self.emit_u32(((csr & 0xFFF) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x73)

    def csrw(self, csr, rs1):
        self.csrrw(ZERO, csr, rs1)

    def csrr(self, rd, csr):
        self.emit_u32(((csr & 0xFFF) << 20) | (0 << 15) | (2 << 12) | (rd << 7) | 0x73)

    def mv(self, rd, rs1):
        self.addi(rd, rs1, 0)

    def li(self, rd, imm):
        self.addi(rd, ZERO, imm)

    def li32(self, rd, val: int):
        val &= 0xFFFFFFFF
        hi = ((val + 0x800) >> 12) & 0xFFFFF
        lo = (val - (hi << 12)) & 0xFFFFFFFF
        if lo >= 0x80000000:
            lo -= 0x100000000
        if hi == 0:
            self.addi(rd, ZERO, lo)
        else:
            self.lui(rd, hi)
            if lo != 0:
                self.addi(rd, rd, lo)

    def ret(self):
        self.jalr(ZERO, RA, 0)

    def jr(self, rs1):
        self.jalr(ZERO, rs1, 0)

    def jal_abs(self, target_addr: int, rd: int = 0):
        imm = target_addr - (self.base + self.pos)
        assert -0x100000 <= imm < 0x100000 and (imm & 1) == 0, f"jal out of range: {imm:#x}"
        u = imm & 0x1FFFFF
        w = (
            (((u >> 20) & 1) << 31)
            | (((u >> 1) & 0x3FF) << 21)
            | (((u >> 11) & 1) << 20)
            | (((u >> 12) & 0xFF) << 12)
            | (rd << 7)
            | 0x6F
        )
        self.emit_u32(w)

    def jump_abs(self, target_addr: int, reg: int = T0):
        hi = (target_addr + 0x800) >> 12
        lo = target_addr - (hi << 12)
        self.lui(reg, hi)
        self.jalr(ZERO, reg, lo)

    def beq(self, rs1, rs2, label):
        self.emit_branch(0, rs1, rs2, label)

    def bne(self, rs1, rs2, label):
        self.emit_branch(1, rs1, rs2, label)

    def blt(self, rs1, rs2, label):
        self.emit_branch(4, rs1, rs2, label)

    def bltu(self, rs1, rs2, label):
        self.emit_branch(6, rs1, rs2, label)

    def bgeu(self, rs1, rs2, label):
        self.emit_branch(7, rs1, rs2, label)

    def beqz(self, rs1, label):
        self.beq(rs1, ZERO, label)

    def bnez(self, rs1, label):
        self.bne(rs1, ZERO, label)

    def bltz(self, rs1, label):
        self.blt(rs1, ZERO, label)

    def bgtu(self, rs1, rs2, label):
        self.bltu(rs2, rs1, label)

    def j(self, label):
        self.emit_j(label)

    def assemble(self) -> bytes:
        out = bytearray()
        for op in self.ops:
            kind = op[0]
            if kind == "raw":
                out.extend(struct.pack("<I", op[1]))
            elif kind == "j":
                _, pos, target = op
                imm = self.labels[target] - pos
                u = imm & 0x1FFFFF
                w = (
                    (((u >> 20) & 1) << 31)
                    | (((u >> 1) & 0x3FF) << 21)
                    | (((u >> 11) & 1) << 20)
                    | (((u >> 12) & 0xFF) << 12)
                    | 0x6F
                )
                out.extend(struct.pack("<I", w))
            elif kind == "b":
                _, pos, f3, rs1, rs2, target = op
                imm = self.labels[target] - pos
                assert -4096 <= imm < 4096 and (imm & 1) == 0
                u = imm & 0x1FFF
                w = (
                    (((u >> 12) & 1) << 31)
                    | (((u >> 5) & 0x3F) << 25)
                    | (rs2 << 20)
                    | (rs1 << 15)
                    | (f3 << 12)
                    | (((u >> 1) & 0xF) << 8)
                    | (((u >> 11) & 1) << 7)
                    | 0x63
                )
                out.extend(struct.pack("<I", w))
        return bytes(out)


def can_use_native_irq(profile) -> bool:
    """Check whether native RV32 CLIC save/restore stubs can reach this firmware's vectors."""
    if None in (profile.ipop, profile.irq_entry, profile.pendsv_resume, profile.idle):
        return False
    return (
        abs(profile.ipop - LIVE_EXIT_PC) < 0xF0000
        and abs(profile.irq_entry - LIVE_ENTER_PC) < 0xF0000
        and abs(profile.pendsv_resume - LIVE_EXIT_PC) < 0xF0000
    )


def build_stub_bytes(profile, *, live: bool = False) -> bytes:
    """Assemble the native RV32I acceleration stubs for the resolved FirmwareProfile."""
    a = _MiniRV32(STUB_BASE)

    # 0x000: fast_restore_irq(a0 = saved mstatus)
    a.org(0x000)
    a.label("fast_restore_irq")
    a.csrw(0x300, A0)  # mstatus
    a.label("fast_check_pendsv")
    a.sw(T0, -12, SP)
    a.sw(T1, -16, SP)
    a.csrr(T0, 0x300)
    a.andi(T1, T0, 8)
    a.beqz(T1, "no_sw")
    a.lui(T1, 0x20801)
    a.lbu(T1, 12, T1)
    a.beqz(T1, "no_sw")
    a.lui(T1, 0x20801)
    a.sb(ZERO, 12, T1)
    a.csrw(0x341, RA)  # mepc
    a.andi(T0, T0, -9)
    a.lui(T1, 0x2)
    a.addi(T1, T1, -1920)  # 0x1880
    a.or_(T0, T0, T1)
    a.csrw(0x300, T0)
    a.lw(T1, -16, SP)
    a.lw(T0, -12, SP)
    a.sw(T0, -4, SP)
    a.jump_abs(profile.pendsv_after_t0, T0)
    a.label("no_sw")
    a.lw(T0, -12, SP)
    a.lw(T1, -16, SP)
    a.ret()

    # 0x080: fast_switch_ret (replaces c.addi sp, 12; ret before PendSV)
    a.org(0x080)
    a.label("fast_switch_ret")
    a.addi(SP, SP, 12)
    a.j("fast_check_pendsv")

    # 0x0A0: fast_read(a0=fd, a1=dst, a2=len)
    a.org(0x0A0)
    a.label("fast_read")
    a.lui(T0, 0x6)
    a.sub(T0, A0, T0)
    a.li(T1, 8)
    a.bgeu(T0, T1, "orig_read")
    a.slli(T0, T0, 4)
    a.lui(T1, SLOT_TABLE >> 12)
    a.add(T0, T0, T1)
    a.lw(T1, 12, T0)
    a.beqz(T1, "orig_read")
    a.lw(T2, 0, T0)
    a.lw(T3, 4, T0)
    a.lw(T4, 8, T0)
    a.bgeu(T4, T3, "read_eof")
    a.sub(T3, T3, T4)
    a.bltu(A2, T3, "read_len_ok")
    a.mv(A2, T3)
    a.label("read_len_ok")
    a.add(T2, T2, T4)
    a.add(T4, T4, A2)
    a.sw(T4, 8, T0)
    a.mv(A0, A2)
    a.beqz(A2, "read_done")
    a.or_(T5, T2, A1)
    a.andi(T5, T5, 3)
    a.bnez(T5, "byte_loop")
    a.li(T5, 4)
    a.label("word_loop")
    a.bltu(A2, T5, "byte_loop")
    a.lw(T6, 0, T2)
    a.sw(T6, 0, A1)
    a.addi(T2, T2, 4)
    a.addi(A1, A1, 4)
    a.addi(A2, A2, -4)
    a.j("word_loop")
    a.label("byte_loop")
    a.beqz(A2, "read_done")
    a.lbu(T6, 0, T2)
    a.sb(T6, 0, A1)
    a.addi(T2, T2, 1)
    a.addi(A1, A1, 1)
    a.addi(A2, A2, -1)
    a.j("byte_loop")
    a.label("read_eof")
    a.li(A0, 0)
    a.label("read_done")
    a.ret()
    a.label("orig_read")
    a.addi(SP, SP, -32)
    a.sw(A1, 12, SP)
    a.sw(A2, 8, SP)
    a.sw(RA, 28, SP)
    a.jump_abs((profile.asset_read or profile.base) + 8, T0)

    # 0x180: fast_seek(a0=fd, a1=off, a2=whence)
    a.org(0x180)
    a.label("fast_seek")
    a.lui(T0, 0x6)
    a.sub(T0, A0, T0)
    a.li(T1, 8)
    a.bgeu(T0, T1, "orig_seek")
    a.slli(T0, T0, 4)
    a.lui(T1, SLOT_TABLE >> 12)
    a.add(T0, T0, T1)
    a.lw(T1, 12, T0)
    a.beqz(T1, "orig_seek")
    a.lw(T3, 4, T0)
    a.lw(T4, 8, T0)
    a.beqz(A2, "seek_set")
    a.li(T5, 1)
    a.beq(A2, T5, "seek_cur")
    a.li(T5, 2)
    a.beq(A2, T5, "seek_end")
    a.li(A0, -1)
    a.ret()
    a.label("seek_set")
    a.mv(T4, A1)
    a.j("seek_clamp")
    a.label("seek_cur")
    a.add(T4, T4, A1)
    a.j("seek_clamp")
    a.label("seek_end")
    a.add(T4, T3, A1)
    a.label("seek_clamp")
    a.bltz(T4, "seek_zero")
    a.bgtu(T4, T3, "seek_max")
    a.j("seek_store")
    a.label("seek_zero")
    a.li(T4, 0)
    a.j("seek_store")
    a.label("seek_max")
    a.mv(T4, T3)
    a.label("seek_store")
    a.sw(T4, 8, T0)
    a.mv(A0, T4)
    a.ret()
    a.label("orig_seek")
    a.addi(SP, SP, -32)
    a.sw(S0, 24, SP)
    a.sw(A2, 12, SP)
    a.sw(RA, 28, SP)
    a.jump_abs((profile.asset_seek or profile.base) + 8, T0)

    # 0x240: fast_ve_blit() - copies BLIT_ARGS from 0x30000000+ to guest dst with stride
    a.org(0x240)
    a.label("fast_ve_blit")
    a.addi(SP, SP, -32)
    a.sw(T0, 0, SP)
    a.sw(T1, 4, SP)
    a.sw(T2, 8, SP)
    a.sw(T3, 12, SP)
    a.sw(T4, 16, SP)
    a.sw(T5, 20, SP)
    a.sw(T6, 24, SP)
    a.lui(T0, BLIT_ARGS >> 12)
    a.addi(T0, T0, BLIT_ARGS & 0xFFF)
    a.lw(T1, 0, T0)   # src
    a.lw(T2, 4, T0)   # dst_row
    a.lw(T3, 8, T0)   # row_bytes
    a.lw(T4, 12, T0)  # height
    a.lw(T5, 16, T0)  # stride
    a.label("row_loop")
    a.beqz(T4, "blit_done")
    a.mv(T0, T2)
    a.add(T6, T1, T3)
    a.label("col_loop")
    a.bgeu(T1, T6, "row_next")
    a.lw(A0, 0, T1)
    a.sw(A0, 0, T0)
    a.addi(T1, T1, 4)
    a.addi(T0, T0, 4)
    a.j("col_loop")
    a.label("row_next")
    a.add(T2, T2, T5)
    a.addi(T4, T4, -1)
    a.j("row_loop")
    a.label("blit_done")
    a.lw(T0, 0, SP)
    a.lw(T1, 4, SP)
    a.lw(T2, 8, SP)
    a.lw(T3, 12, SP)
    a.lw(T4, 16, SP)
    a.lw(T5, 20, SP)
    a.lw(T6, 24, SP)
    a.addi(SP, SP, 32)
    a.addi(A0, SP, 12)  # original VE_JPEG_START insn (`c.addi4spn a0, 12`)
    a.jump_abs((profile.ve_jpeg_start or profile.base) + 2, T0)

    if live and can_use_native_irq(profile):
        # 0x400: live_enter — native CLIC IRQ register save & vector jump (zero GDB round-trips)
        a.org(0x400)
        a.label("live_enter")
        a.csrrw(SP, 0x340, SP)  # mscratch
        a.sw(T0, -4, SP)
        a.lui(T0, LIVE_IRQ_STATE >> 12)
        for n in (1, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31):
            a.sw(n, 16 + 4 * n, T0)
        a.lw(T1, -4, SP)
        a.sw(T1, 36, T0)
        a.lw(T1, 0, T0)
        a.csrrw(T1, 0x342, T1)  # mcause
        a.sw(T1, 8, T0)
        a.csrr(T1, 0x300)       # mstatus
        a.sw(T1, 12, T0)
        a.andi(T1, T1, -9)
        a.li32(T2, 0x1880)
        a.or_(T1, T1, T2)
        a.csrw(0x300, T1)
        a.lw(T2, 44, T0)
        a.lw(T1, 40, T0)
        a.lw(T0, 36, T0)
        a.jal_abs(profile.irq_entry)

        # 0x500: live_exit — native CLIC IRQ restore & PendSV fast switch
        a.org(0x500)
        a.label("live_exit")
        a.csrrw(SP, 0x340, SP)  # mscratch
        a.lui(T0, LIVE_IRQ_STATE >> 12)
        a.lw(T1, 8, T0)
        a.csrw(0x342, T1)       # mcause
        a.lw(T1, 12, T0)
        a.csrw(0x300, T1)       # mstatus
        for n in (1, 3, 4, 7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31):
            a.lw(n, 16 + 4 * n, T0)
        a.lw(A5, 4, T0)
        a.li32(T1, profile.idle + 2)
        a.bne(A5, T1, "console_resume")
        a.li(S0, 0)
        a.j("check_switch")
        a.label("console_resume")
        a.mv(A1, A0)
        a.label("check_switch")
        a.lui(T1, 0x20801)
        a.lbu(T1, 12, T1)
        a.bnez(T1, "live_switch")
        a.lw(T1, 40, T0)
        a.lw(T0, 36, T0)
        a.jr(A5)
        a.label("live_switch")
        a.lui(T1, 0x20801)
        a.sb(ZERO, 12, T1)
        a.csrw(0x341, A5)       # mepc
        a.lw(A5, 144, T0)       # switch counter @ LIVE_IRQ_STATE + 0x90
        a.addi(A5, A5, 1)
        a.sw(A5, 144, T0)
        a.lw(T1, 12, T0)
        a.andi(T1, T1, -9)
        a.li32(A5, 0x1880)
        a.or_(T1, T1, A5)
        a.csrw(0x300, T1)
        a.lw(A5, 76, T0)
        a.lw(T1, 40, T0)
        a.lw(T0, 36, T0)
        a.jal_abs(profile.pendsv_resume)

    if live and profile.ve_png_start is not None:
        # 0x600: live_png — contiguous BGRA copy for pre-decoded PNGs (16-byte aligned pitch)
        a.org(0x600)
        a.label("live_png")
        a.sw(T0, -4, SP)
        a.sw(T1, -8, SP)
        a.sw(T2, -12, SP)
        a.sw(T3, -16, SP)
        a.lui(T0, BLIT_ARGS >> 12)
        a.lw(T1, 0x100, T0)     # src
        a.lw(T2, 0x104, T0)     # dst
        a.lw(T3, 0x108, T0)     # byte_len (multiple of 4)
        a.add(T3, T3, T1)
        a.label("copy_png")
        a.lw(A0, 0, T1)
        a.sw(A0, 0, T2)
        a.addi(T1, T1, 4)
        a.addi(T2, T2, 4)
        a.bltu(T1, T3, "copy_png")
        a.lw(T3, -16, SP)
        a.lw(T2, -12, SP)
        a.lw(T1, -8, SP)
        a.lw(T0, -4, SP)
        a.addi(A0, SP, 12)      # original VE_PNG_START insn (`c.addi4spn a0, 12`)
        a.jump_abs(profile.ve_png_start + 2, RA)

    return a.assemble()


def prepare_preload(temp_dir, code: bytes, guest_assets, profile, *, live: bool = False):
    """Write patched firmware, pure-Python stubs, OTA assets, and pre-decoded RGB565 boot frames."""
    import numpy as np
    from PIL import Image

    temp_dir = Path(temp_dir)
    preload = []
    base = profile.base
    fw = bytearray(code)
    nop = struct.pack("<I", 0x00000013)

    # 1. Patch native timer & PendSV fast path using resolved addresses
    if profile.timer_read is not None:
        t_off = profile.timer_read - base
        fw[t_off : t_off + len(NATIVE_TIMER_READ)] = NATIVE_TIMER_READ
    if profile.pendsv_entry is not None and profile.ctx_restore_swap is not None and profile.restore_irq_entry is not None:
        fw[profile.pendsv_entry - base : profile.pendsv_entry - base + 4] = nop
        fw[profile.ctx_restore_swap - base : profile.ctx_restore_swap - base + 4] = nop
        fw[profile.restore_irq_entry - base : profile.restore_irq_entry - base + 6] = (
            _jal(profile.restore_irq_entry, STUB_BASE + 0x000) + struct.pack("<H", 0x0001)
        )
        fw[profile.switch_request_ret - base : profile.switch_request_ret - base + 4] = (
            _jal(profile.switch_request_ret, STUB_BASE + 0x080)
        )

    native_io_patched = False
    if guest_assets is not None and profile.asset_read is not None and profile.asset_seek is not None:
        r_off = profile.asset_read - base
        s_off = profile.asset_seek - base
        if bytes(fw[r_off : r_off + 8]) == EXPECT_READ_HEAD and bytes(fw[s_off : s_off + 8]) == EXPECT_SEEK_HEAD:
            fw[r_off : r_off + 8] = _lui_jr(STUB_BASE + 0x0A0)
            fw[s_off : s_off + 8] = _lui_jr(STUB_BASE + 0x180)
            native_io_patched = True

    (temp_dir / "fw.bin").write_bytes(fw)
    preload.append(("fw.bin", base))

    # 2. Pure-Python assembled RV32I stub block (zero GCC dependency)
    (temp_dir / "stubs.bin").write_bytes(build_stub_bytes(profile, live=live))
    preload.append(("stubs.bin", STUB_BASE))

    # 3. Concatenate read-only OTA assets at ASSET_RAM_BASE
    asset_addrs = {}
    boot_cache = {}
    if guest_assets is not None:
        if native_io_patched:
            blob = bytearray()
            for path_bytes, data in guest_assets.assets.items():
                addr = ASSET_RAM_BASE + len(blob)
                asset_addrs[path_bytes] = (addr, len(data))
                blob.extend(data)
                rem = len(blob) % 64
                if rem:
                    blob.extend(bytes(64 - rem))
            (temp_dir / "assets.bin").write_bytes(blob)
            preload.append(("assets.bin", ASSET_RAM_BASE))

        # 4. Pre-decode .jpg frames from .rfs partitions into RGB565 cache at BOOT_CACHE_BASE
        cache_dir = Path(tempfile.gettempdir()) / "ninebot43_qemu_jpg_cache"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            cache_dir = None

        boot_blob = bytearray()
        max_cache_bytes = 220 * 1024 * 1024

        for path_bytes, rfs_bytes in sorted(guest_assets.assets.items()):
            if not path_bytes.endswith(b".rfs") or len(rfs_bytes) < 64:
                continue
            rom_off = rfs_bytes.find(b"-rom1fs-", 0, 256)
            if rom_off < 0:
                continue
            is_default = path_bytes == b"/data/romfs/default.rfs"
            try:
                rom_files = read_rom(rfs_bytes[rom_off:])
            except ValueError:
                continue
            if live and not is_default:
                for rel, packet in rom_files.items():
                    if not rel.endswith(".png") or not packet.startswith(b"\x89PNG"):
                        continue
                    try:
                        with Image.open(io.BytesIO(packet)) as im:
                            w, h = im.size
                            pitch = (w * 4 + 15) & ~15
                            if w > 480 or h > 272 or len(boot_blob) + pitch * h > max_cache_bytes:
                                continue
                            boot_cache[packet] = (BOOT_CACHE_BASE + len(boot_blob), w, h)
                            boot_blob.extend(im.convert("RGBA").tobytes("raw", "BGRA", pitch))
                    except Exception:
                        continue
            jpg_items = []
            for rel, jbytes in sorted(rom_files.items()):
                if not rel.endswith(".jpg") or jbytes[:2] != b"\xff\xd8":
                    continue
                if is_default and not (rel.startswith("skin/boot/") or rel.startswith("skin/ani_frames/")):
                    continue
                jpg_items.append((rel, jbytes))
            if not jpg_items:
                continue

            rfs_hash = hashlib.sha256(rfs_bytes).hexdigest()[:16]
            bin_cache = (cache_dir / f"{rfs_hash}.bin") if cache_dir else None
            idx_cache = (cache_dir / f"{rfs_hash}.json") if cache_dir else None
            loaded_from_disk = False
            if bin_cache and idx_cache and bin_cache.is_file() and idx_cache.is_file():
                try:
                    if idx_cache.stat().st_size > 1024 * 1024 or bin_cache.stat().st_size > max_cache_bytes - len(boot_blob):
                        raise ValueError("oversized cache")
                    index = json.loads(idx_cache.read_text(encoding="ascii"))
                    idx_entries = index["entries"]
                    raw_blob = bin_cache.read_bytes()
                    if len(idx_entries) == len(jpg_items) and hashlib.sha256(raw_blob).hexdigest() == index.get("sha256"):
                        base_off = BOOT_CACHE_BASE + len(boot_blob)
                        valid = True
                        offset = 0
                        for (_, jbytes), ent in zip(jpg_items, idx_entries):
                            sz, crc, rel_off, w, h = ent
                            if rel_off != offset or sz != len(jbytes) or crc != (zlib.crc32(jbytes) & 0xFFFFFFFF):
                                valid = False
                                break
                            offset += w * h * 2
                        if valid and offset == len(raw_blob):
                            boot_blob.extend(raw_blob)
                            for (_, jbytes), (sz, crc, rel_off, w, h) in zip(jpg_items, idx_entries):
                                boot_cache[(sz, crc)] = (jbytes, base_off + rel_off, w, h)
                            loaded_from_disk = True
                except (OSError, ValueError, TypeError, KeyError):
                    loaded_from_disk = False

            if not loaded_from_disk:
                part_blob = bytearray()
                part_idx = []
                base_off = BOOT_CACHE_BASE + len(boot_blob)
                for _, jbytes in jpg_items:
                    key = (len(jbytes), zlib.crc32(jbytes) & 0xFFFFFFFF)
                    if key in boot_cache:
                        continue
                    with Image.open(io.BytesIO(jbytes)) as im:
                        rgb = np.asarray(im.convert("RGB"), dtype=np.uint16)
                        h, w, _ = rgb.shape
                        packed = (((rgb[:, :, 0] >> 3) << 11) | ((rgb[:, :, 1] >> 2) << 5) | (rgb[:, :, 2] >> 3)).astype("<u2")
                        raw_565 = packed.tobytes()
                    if len(boot_blob) + len(part_blob) + len(raw_565) > max_cache_bytes:
                        break
                    rel_off = len(part_blob)
                    part_blob.extend(raw_565)
                    part_idx.append([key[0], key[1], rel_off, int(w), int(h)])
                    boot_cache[key] = (jbytes, base_off + rel_off, int(w), int(h))
                boot_blob.extend(part_blob)
                if bin_cache and idx_cache and len(part_idx) == len(jpg_items):
                    try:
                        bin_cache.write_bytes(part_blob)
                        idx_cache.write_text(
                            json.dumps(dict(entries=part_idx, sha256=hashlib.sha256(part_blob).hexdigest())),
                            encoding="ascii",
                        )
                    except OSError:
                        pass

        if boot_blob:
            (temp_dir / "boot565.bin").write_bytes(boot_blob)
            preload.append(("boot565.bin", BOOT_CACHE_BASE))

    return preload, (asset_addrs if native_io_patched else None), boot_cache, native_io_patched


def register_fast_slot(gdb, slot: int, base_addr: int, size: int):
    idx = slot - 0x6000
    if 0 <= idx < 8:
        gdb.memory(SLOT_TABLE + idx * 16, struct.pack("<4I", base_addr, size, 0, 1))


def clear_fast_slot(gdb, slot: int):
    idx = slot - 0x6000
    if 0 <= idx < 8:
        gdb.memory(SLOT_TABLE + idx * 16 + 12, struct.pack("<I", 0))


def trigger_fast_ve_blit(gdb, src_addr: int, dst_addr: int, row_bytes: int, height: int, stride: int) -> int:
    """Write blit args and return entry PC (0x3FFF8240) to execute native VE copy."""
    gdb.memory(BLIT_ARGS, struct.pack("<5I", src_addr, dst_addr, row_bytes, height, stride))
    return STUB_BASE + 0x240
