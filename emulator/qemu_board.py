"""Universal Ninebot 4.3-inch TFT (ArtInChip D13x RV32 + XThead) QEMU Board Emulator.

Runs any compatible Ninebot 4.3-inch (480x272 RGB565, RT-Thread, LVGL v9) firmware
offline via QEMU's local GDB RSP transport, with automatic symbol/hook resolution
across firmware versions.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import io
import os
from pathlib import Path
from queue import Empty
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib

from .container_reader import load_firmware_container
from .custom_theme import NBTHEME_GUEST_PATH, build_demo_custom_theme, load_nbtheme
from .fast_accel import (
    BLIT_ARGS,
    LIVE_ENTER_PC,
    LIVE_EXIT_PC,
    LIVE_IRQ_STATE,
    LIVE_PNG_PC,
    SLOT_TABLE,
    _jal,
    can_use_native_irq,
    clear_fast_slot,
    prepare_preload,
    register_fast_slot,
    trigger_fast_ve_blit,
)
from .firmware_resolver import decode_de_vsync_flag_from_isr, resolve_firmware
from .guest_assets import GuestAssets
from .rom import extract_fit_program, partitions_with_headers

CPU = (
    "rv32,xtheadba=true,xtheadmemidx=true,xtheadbb=true,xtheadcondmov=true,"
    "xtheadmac=true,xtheadsync=true,xtheadcmo=true"
)
GUEST_RAM_START = 0x40300000
GUEST_RAM_END = 0x42000000

# ArtInChip D13x fixed SoC MMIO addresses & IRQ lines (shared across all 4.3" boards)
VE_BASE = 0x18C00000
DE_BASE = 0x18A00000
UART0_BASE = 0x18710000
DE_IRQ = 59
VE_IRQ = 61
UART_IRQ_FIRST = 0x4C

# Ninebot 4.3-inch exchanged_data property IDs
PROP_POWER_ON_MODE = 0x07A0CB02
PROP_MAX_SPEED = 0x04508A01
PROP_SPEED_BAR = 0x07B0CC02
PROP_DISPLAY_SPEED = 0x0620B302
PROP_BATTERY_SOC = 0x03286501
PROP_REMAINING_RANGE = 0x05E0AF02
PROP_POWER_WATTS = 0x0610B202
PROP_MAX_POWER = 0x0B20EE04
PROP_POWER_PCT = 0x04408801
PROP_GEAR_STATE = 0x02F85F01
PROP_KEY_CODE = 0x06A0BB02
PROP_KEY_STATUS = 0x06B0BC02

KEY_CODES = {"up": 1, "down": 2, "middle": 5, "right_rear": 9, "custom": 9}
KEY_STATUSES = {"click": 1, "double": 2, "long": 4}


def find_qemu_executable(explicit_path=None) -> Path:
    """Locate qemu-system-riscv32 across Windows, macOS, and Linux."""
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_qemu = os.environ.get("QEMU_RISCV32")
    if env_qemu:
        candidates.append(Path(env_qemu))
    repo_root = Path(__file__).resolve().parent.parent
    exe_name = "qemu-system-riscv32.exe" if sys.platform == "win32" else "qemu-system-riscv32"
    candidates.append(repo_root / "qemu" / exe_name)
    candidates.append(repo_root / "emulator" / "qemu" / exe_name)
    if sys.platform == "win32":
        candidates.extend([
            Path(r"C:\Program Files\qemu\qemu-system-riscv32.exe"),
            Path(r"C:\Program Files (x86)\qemu\qemu-system-riscv32.exe"),
        ])
    for cand in candidates:
        if cand and cand.is_file():
            return cand
    which = shutil.which("qemu-system-riscv32")
    if which:
        return Path(which)
    raise FileNotFoundError(
        "qemu-system-riscv32 not found. Install QEMU (e.g. `winget install SoftwareFreedomConservancy.QEMU` "
        "on Windows, `brew install qemu` on macOS, `sudo apt install qemu-system-misc` on Linux), "
        "set QEMU_RISCV32, or place portable QEMU in ./qemu/."
    )


def parse_key_spec(spec: str):
    """Parse '<key>:<gesture>' (e.g. 'middle:long', 'up:click') into (code, status, label)."""
    parts = spec.strip().lower().split(":")
    if len(parts) != 2 or parts[0] not in KEY_CODES or parts[1] not in KEY_STATUSES:
        raise ValueError(
            f"Invalid key spec {spec!r}; expected <up|down|middle|right_rear>:<click|double|long>"
        )
    return KEY_CODES[parts[0]], KEY_STATUSES[parts[1]], f"{parts[0]}:{parts[1]}"


def load_firmware_package(ota_path, base_ota_path=None) -> dict:
    """Load any 4.3-inch firmware package (full OTA, Safe-Slot partial OTA, FIT, or raw RV32)."""
    ota_path = Path(ota_path).resolve()
    fmt, payload = load_firmware_container(ota_path)
    asset_map = {}
    partitions_info = []

    if fmt == "container":
        entries = list(partitions_with_headers(payload))
        # Find main TFT FIT partition (prefer RAW TFT / first FIT magic)
        fit_payload = None
        for pname, _, target, pbytes in entries:
            partitions_info.append({
                "name": pname,
                "target": target.decode("ascii", errors="replace") if target else "",
                "size": len(pbytes),
            })
            if fit_payload is None and pbytes[:4] == b"\xd0\x0d\xfe\xed":
                fit_payload = pbytes
            elif target:
                asset_map[target] = pbytes
        if fit_payload is None:
            raise ValueError(f"No FIT firmware partition found in {ota_path.name}")
        code, load_addr = extract_fit_program(fit_payload)
        # If this is a partial / Safe-Slot OS-only OTA (missing default.rfs), merge base_ota assets
        if base_ota_path is not None:
            base_fmt, base_payload = load_firmware_container(base_ota_path)
            if base_fmt == "container":
                base_assets = {}
                for _, _, target, pbytes in partitions_with_headers(base_payload):
                    if target:
                        base_assets[target] = pbytes
                # Base assets first, overlay target OTA assets on top
                merged = dict(base_assets)
                merged.update(asset_map)
                asset_map = merged
    elif fmt == "fit":
        code, load_addr = extract_fit_program(payload)
        partitions_info.append({"name": "FIT", "target": "", "size": len(payload)})
    else:
        code, load_addr = payload, 0x40000000
        partitions_info.append({"name": "RAW_RV32", "target": "", "size": len(payload)})

    profile = resolve_firmware(code, base=load_addr)
    return {
        "path": str(ota_path),
        "format": fmt,
        "code": code,
        "load_addr": load_addr,
        "assets": asset_map,
        "partitions": partitions_info,
        "profile": profile,
    }


def build_telemetry_commands(telemetry, set_exch_addr):
    """Expand high-level telemetry dict into guest set_exchanged_data calls."""
    cmds = []
    if not telemetry or set_exch_addr is None:
        return cmds
    if "max_speed" in telemetry and telemetry["max_speed"] is not None:
        cmds.append(("call", set_exch_addr, PROP_MAX_SPEED, int(telemetry["max_speed"])))
    if "speed" in telemetry and telemetry["speed"] is not None:
        spd = max(0, min(199, int(telemetry["speed"])))
        if "max_speed" not in telemetry:
            cmds.append(("call", set_exch_addr, PROP_MAX_SPEED, 85))
        cmds.append(("call", set_exch_addr, PROP_SPEED_BAR, spd * 10))
        cmds.append(("call", set_exch_addr, PROP_DISPLAY_SPEED, spd * 10))
    if "battery" in telemetry and telemetry["battery"] is not None:
        soc = max(0, min(100, int(telemetry["battery"])))
        cmds.append(("call", set_exch_addr, PROP_BATTERY_SOC, soc))
    if "range_km" in telemetry and telemetry["range_km"] is not None:
        rng = max(0, min(999, int(telemetry["range_km"])))
        cmds.append(("call", set_exch_addr, PROP_REMAINING_RANGE, rng))
    if "remain_km" in telemetry and telemetry["remain_km"] is not None:
        rkm = max(0, min(999, int(telemetry["remain_km"])))
        cmds.append(("call", set_exch_addr, 0x07D0CE02, rkm * 10))
    if "power_watts" in telemetry and telemetry["power_watts"] is not None:
        pwr = max(-3000, min(5000, int(telemetry["power_watts"])))
        max_pwr = 3000
        pct = min(100, (max(0, pwr) * 100) // max_pwr)
        cmds.append(("call", set_exch_addr, PROP_MAX_POWER, (max_pwr << 16) | 1000))
        cmds.append(("call", set_exch_addr, PROP_POWER_WATTS, pwr & 0xFFFFFFFF))
        cmds.append(("call", set_exch_addr, PROP_POWER_PCT, pct))
    if "gear" in telemetry and telemetry["gear"] is not None:
        cmds.append(("call", set_exch_addr, PROP_GEAR_STATE, int(telemetry["gear"])))
    if "tcs_onoff" in telemetry and telemetry["tcs_onoff"] is not None:
        cmds.append(("call", set_exch_addr, 0x02504A01, int(telemetry["tcs_onoff"])))
    if "bt_ble" in telemetry and telemetry["bt_ble"] is not None:
        cmds.append(("call", set_exch_addr, 0x03306601, int(telemetry["bt_ble"])))
    if "bt_navi" in telemetry and telemetry["bt_navi"] is not None:
        cmds.append(("call", set_exch_addr, 0x03606C01, int(telemetry["bt_navi"])))
    if "navi_frame_ready" in telemetry and telemetry["navi_frame_ready"] is not None:
        cmds.append(("call", set_exch_addr, 0x01883101, int(telemetry["navi_frame_ready"])))
    if "high_temp" in telemetry and telemetry["high_temp"] is not None:
        cmds.append(("call", set_exch_addr, 0x01402801, int(telemetry["high_temp"])))
    if "low_temp" in telemetry and telemetry["low_temp"] is not None:
        cmds.append(("call", set_exch_addr, 0x01782F01, int(telemetry["low_temp"])))
    if "brightness" in telemetry and telemetry["brightness"] is not None:
        cmds.append(("call", set_exch_addr, 0x04688D01, int(telemetry["brightness"])))
    if "carwithin_frame" in telemetry and telemetry["carwithin_frame"] is not None:
        cmds.append(("carwithin_frame", telemetry["carwithin_frame"]))
    return cmds


class Remote:
    """Minimal synchronous GDB RSP client over local loopback TCP."""

    CHUNK = 56000

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.no_ack = False
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.settimeout(5)
        self._buf = bytearray()

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError("QEMU disconnected")
        self._buf.extend(chunk)

    def _read_packet(self) -> str:
        buf = self._buf
        while True:
            idx = buf.find(b"$")
            if idx != -1:
                if idx > 0:
                    del buf[:idx]
                break
            buf.clear()
            self._fill()
        while True:
            end = buf.find(b"#", 1)
            if end != -1 and len(buf) >= end + 3:
                payload = bytes(buf[1:end])
                chk = int(buf[end + 1 : end + 3], 16)
                del buf[: end + 3]
                if chk != sum(payload) % 256:
                    raise IOError("QEMU GDB packet checksum mismatch")
                if not self.no_ack:
                    self.sock.sendall(b"+")
                return payload.decode("ascii", errors="replace")
            self._fill()

    def _send(self, command: str):
        data = command.encode("ascii")
        checksum = sum(data) % 256
        self.sock.sendall(b"$" + data + b"#%02x" % checksum)

    def command(self, command: str) -> str:
        self._send(command)
        return self._read_packet()

    def continue_exec(self, start: int, timeout: float = 1.5) -> str:
        self._send(f"c{start:x}")
        self.sock.settimeout(timeout)
        try:
            return self._read_packet()
        except socket.timeout:
            self.sock.sendall(b"\x03")
            self.sock.settimeout(5)
            return self._read_packet()
        finally:
            self.sock.settimeout(5)

    def require(self, command: str):
        if self.command(command) != "OK":
            raise RuntimeError("QEMU rejected GDB command: " + command[:16])

    def memory(self, address: int, data: bytes):
        step = self.CHUNK
        for pos in range(0, len(data), step):
            block = data[pos : pos + step]
            self.require(f"M{address + pos:x},{len(block):x}:" + block.hex())

    ram_reader = None
    child_handle = None

    def enable_live_reads(self, verify_addr: int = 0x40000000) -> bool:
        """Map QEMU's flat 1056 MiB guest RAM via gpa2hva + ReadProcessMemory (Windows x64).

        Only reads the child QEMU process we launched while it is stopped at a GDB breakpoint.
        Falls back cleanly to standard GDB memory packets on other platforms or verification failure.
        """
        import ctypes
        import re

        if not self.child_handle or not hasattr(ctypes, "windll") or ctypes.sizeof(ctypes.c_void_p) != 8:
            return False
        limit = 1056 << 20

        def translate(addr: int):
            reply = self.command("qRcmd," + f"gpa2hva {addr:#x}".encode().hex())
            output = bytearray()
            while reply.startswith("O") and reply != "OK":
                output.extend(bytes.fromhex(reply[1:]))
                reply = self._read_packet()
            match = re.search(rb"\(ram\) is (?:0x)?([0-9a-fA-F]+)", output)
            return int(match[1], 16) if reply == "OK" and match else None

        hva_base = translate(0)
        if not hva_base or translate(limit - 1) != hva_base + limit - 1:
            return False
        read_fn = ctypes.WinDLL("kernel32").ReadProcessMemory
        read_fn.argtypes = (
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        )
        read_fn.restype = ctypes.c_int

        def read_ram(addr: int, size: int):
            if size < 0 or not 0 <= addr <= limit - size:
                return None
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t()
            if read_fn(self.child_handle, hva_base + addr, buf, size, ctypes.byref(got)) and got.value == size:
                return buf.raw
            return None

        if read_ram(verify_addr, 64) != self.read_memory(verify_addr, 64):
            return False
        self.ram_reader = read_ram
        return True

    def read_memory(self, address: int, size: int) -> bytes:
        if self.ram_reader is not None:
            data = self.ram_reader(address, size)
            if data is not None:
                return data
            self.ram_reader = None
        if size <= self.CHUNK:
            chunk = self.command(f"m{address:x},{size:x}")
            if len(chunk) != 2 * size:
                raise IOError(f"Cannot read guest memory at {address:#x} ({size} bytes)")
            return bytes.fromhex(chunk)
        data = bytearray()
        step = self.CHUNK
        for offset in range(0, size, step):
            length = min(size - offset, step)
            chunk = self.command(f"m{address + offset:x},{length:x}")
            if len(chunk) != 2 * length:
                raise IOError(f"Cannot read guest memory at {address + offset:#x}")
            data.extend(bytes.fromhex(chunk))
        return bytes(data)

    def registers(self):
        return struct.unpack("<33I", bytes.fromhex(self.command("g"))[:132])


@contextmanager
def board(qemu_exe: Path, preload_files=None, cwd=None):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        port = listener.getsockname()[1]
        args = [str(qemu_exe), "-M", "none", "-cpu", CPU, "-m", "1056M"]
        if preload_files:
            for fname, addr in preload_files:
                args.extend(["-device", f"loader,file={fname},addr={addr:#x},force-raw=on"])
        args.extend([
            "-nodefaults", "-display", "none", "-S", "-nic", "none",
            "-chardev", f"socket,id=probe,host=127.0.0.1,port={port}",
            "-gdb", "chardev:probe",
        ])
        popen_kwargs = {"cwd": cwd}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        process = subprocess.Popen(args, **popen_kwargs)
        try:
            conn, _ = listener.accept()
            with conn:
                remote = Remote(conn)
                remote.child_handle = getattr(process, "_handle", None)
                yield remote
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()


CUSTOM_RAM_START = 0x40660000
CUSTOM_RAM_END = 0x40680000
THEME_BIN_BYTES = 4096


def _find_theme_store(gdb, header: bytes):
    """Locate the custom module's in-RAM ThemeStore.raw[] copy of the active theme.bin."""
    ram = gdb.read_memory(CUSTOM_RAM_START, CUSTOM_RAM_END - CUSTOM_RAM_START)
    off = ram.find(header)
    while off >= 0 and off % 4:
        off = ram.find(header, off + 1)
    if off < 0:
        return None, None
    # ThemeStore = raw[4096] + status bytes + uint32 generation. V38 puts generation at
    # +0x1004, OS3.1 at +0x1008. Pick the first small non-zero counter after the flags.
    tail = ram[off + THEME_BIN_BYTES : off + THEME_BIN_BYTES + 16]
    for gen_off in (8, 4, 12):
        gen, = struct.unpack_from("<I", tail, gen_off)
        if 0 < gen < 0x10000:
            return CUSTOM_RAM_START + off, CUSTOM_RAM_START + off + THEME_BIN_BYTES + gen_off
    return CUSTOM_RAM_START + off, None


HOT_RFS_SLOTS = (0x3E000000, 0x3E200000)  # 2 x 2 MiB free guest RAM (below stubs, above boot cache)
THEME_ACTIVE_PATH = b"/data/themes/active.rfs"
THEME_BACKUP_PATH = b"/data/themes/previous.rfs"


def _rv32_calls_with_a0_const(code: bytes, base: int):
    """Linear-sweep RV32IMC: yield (a0_const, call_target) for `lui rX; addi a0, rX, lo; jal/c.jal`."""
    lui = {}
    prev_a0 = None
    i = 0
    n = len(code)
    while i + 2 <= n:
        h = code[i] | (code[i + 1] << 8)
        if h & 3 != 3:  # 16-bit compressed
            if (h & 0xE003) == 0x2001:  # c.jal (RV32 only)
                imm = (((h >> 12) & 1) << 11) | (((h >> 11) & 1) << 4) | (((h >> 9) & 3) << 8) | \
                      (((h >> 8) & 1) << 10) | (((h >> 7) & 1) << 6) | (((h >> 6) & 1) << 7) | \
                      (((h >> 3) & 7) << 1) | (((h >> 2) & 1) << 5)
                if imm & 0x800:
                    imm -= 0x1000
                if prev_a0 is not None:
                    yield prev_a0, (base + i + imm) & 0xFFFFFFFF
            prev_a0 = None
            i += 2
            continue
        if i + 4 > n:
            break
        w = struct.unpack_from("<I", code, i)[0]
        op, rd, rs1 = w & 0x7F, (w >> 7) & 0x1F, (w >> 15) & 0x1F
        if op == 0x37:
            lui[rd] = w & 0xFFFFF000
            prev_a0 = None
        elif op == 0x13 and (w >> 12) & 7 == 0 and rd == 10 and rs1 in lui:
            prev_a0 = (lui[rs1] + ((w >> 20) - (0x1000 if w & 0x80000000 else 0))) & 0xFFFFFFFF
        elif op == 0x6F and rd == 1:
            imm = (((w >> 31) & 1) << 20) | (((w >> 12) & 0xFF) << 12) | (((w >> 20) & 1) << 11) | \
                  (((w >> 21) & 0x3FF) << 1)
            if imm & 0x100000:
                imm -= 0x200000
            if prev_a0 is not None:
                yield prev_a0, (base + i + imm) & 0xFFFFFFFF
            prev_a0 = None
        else:
            prev_a0 = None
        i += 4


def resolve_theme_loader(gdb):
    """Find the custom module's theme_load_path(const char *path) and the active.rfs string.

    Boot code calls it with "/data/themes/active.rfs" and, on failure, "/data/themes/previous.rfs";
    the function called with both strings is the loader. Returns (fn_addr, active_str_addr) or (None, None).
    """
    ram = gdb.read_memory(CUSTOM_RAM_START, CUSTOM_RAM_END - CUSTOM_RAM_START)
    a_off = ram.find(THEME_ACTIVE_PATH + b"\0")
    b_off = ram.find(THEME_BACKUP_PATH + b"\0")
    if a_off < 0 or b_off < 0:
        return None, None
    a_addr, b_addr = CUSTOM_RAM_START + a_off, CUSTOM_RAM_START + b_off
    with_active, with_backup = {}, set()
    for const, target in _rv32_calls_with_a0_const(ram, CUSTOM_RAM_START):
        if not CUSTOM_RAM_START <= target < CUSTOM_RAM_END:
            continue
        if const == a_addr:
            with_active[target] = with_active.get(target, 0) + 1
        elif const == b_addr:
            with_backup.add(target)
    both = [t for t in with_active if t in with_backup]
    if not both:
        return None, a_addr
    return max(both, key=lambda t: with_active[t]), a_addr


def _hot_swap_theme_bin(gdb, new_bin: bytes, tick: int, header: bytes) -> dict:
    """Layout-only hot reload (N3TP LIVE_LAYOUT semantics): replace theme.bin in RAM, bump generation.

    The firmware keeps its LVGL widget objects across reloads and only rebuilds the
    layout when ThemeStore.generation changes, so this reproduces the vehicle's
    object-reuse path that a clean boot never exercises.
    """
    raw_addr, gen_addr = _find_theme_store(gdb, header)
    info = {"tick": tick, "raw": hex(raw_addr) if raw_addr else None,
            "generation_addr": hex(gen_addr) if gen_addr else None}
    if raw_addr is None or gen_addr is None:
        info["error"] = "ThemeStore not found in custom RAM"
        return info
    gen, = struct.unpack("<I", gdb.read_memory(gen_addr, 4))
    gdb.memory(raw_addr, bytes(new_bin[:THEME_BIN_BYTES]).ljust(THEME_BIN_BYTES, b"\0"))
    gdb.memory(gen_addr, struct.pack("<I", gen + 1))
    info["generation"] = [gen, gen + 1]
    return info


def _pack_ve_pixels(img_rgba, fmt_code: int, alpha_override=None):
    import numpy as np

    arr = np.asarray(img_rgba, dtype=np.uint8)
    h, w, _ = arr.shape
    if fmt_code == 6:  # MPP_FMT_RGB_565
        u16 = arr[:, :, :3].astype(np.uint16)
        packed = (((u16[:, :, 0] >> 3) << 11) | ((u16[:, :, 1] >> 2) << 5) | (u16[:, :, 2] >> 3)).astype("<u2")
        return packed.tobytes(), "RGB565", 2
    if fmt_code == 7:  # MPP_FMT_BGR_565
        u16 = arr[:, :, :3].astype(np.uint16)
        packed = (((u16[:, :, 2] >> 3) << 11) | ((u16[:, :, 1] >> 2) << 5) | (u16[:, :, 0] >> 3)).astype("<u2")
        return packed.tobytes(), "BGR565", 2
    if fmt_code == 4:  # MPP_FMT_RGB_888
        return arr[:, :, 2::-1].copy().tobytes(), "RGB888", 3
    if fmt_code == 5:  # MPP_FMT_BGR_888
        return arr[:, :, :3].copy().tobytes(), "BGR888", 3
    if fmt_code in (0, 1, 2, 3):
        out = np.empty((h, w, 4), dtype=np.uint8)
        a = alpha_override if alpha_override is not None else arr[:, :, 3]
        if fmt_code == 0:
            out[:, :, 0], out[:, :, 1], out[:, :, 2], out[:, :, 3] = arr[:, :, 2], arr[:, :, 1], arr[:, :, 0], a
            return out.tobytes(), "ARGB8888", 4
        if fmt_code == 1:
            out[:, :, 0], out[:, :, 1], out[:, :, 2], out[:, :, 3] = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2], a
            return out.tobytes(), "ABGR8888", 4
        if fmt_code == 2:
            out[:, :, 0], out[:, :, 1], out[:, :, 2], out[:, :, 3] = a, arr[:, :, 2], arr[:, :, 1], arr[:, :, 0]
            return out.tobytes(), "RGBA8888", 4
        out[:, :, 0], out[:, :, 1], out[:, :, 2], out[:, :, 3] = a, arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        return out.tobytes(), "BGRA8888", 4
    raise ValueError(f"Unsupported VE pixel format code {fmt_code}")


def _write_strided_image(gdb, dst_addr, raw_rows, width, height, bpp, stride):
    row_len = width * bpp
    if stride < row_len or not (GUEST_RAM_START <= dst_addr <= GUEST_RAM_END - height * stride):
        raise ValueError(f"Invalid VE output buffer {dst_addr:#x} stride={stride} height={height}")
    if stride == row_len:
        gdb.memory(dst_addr, raw_rows)
        return
    out_buf = bytearray(height * stride)
    for y in range(height):
        out_buf[y * stride : y * stride + row_len] = raw_rows[y * row_len : (y + 1) * row_len]
    gdb.memory(dst_addr, bytes(out_buf))


def handle_ve_jpeg(gdb, regs, boot_cache=None):
    from PIL import Image

    ve_jpg_en, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x14, 4))
    jpg_start, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x200, 4))
    jpg_irq_en, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x208, 4))
    jpg_254, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x254, 4))
    jpg_bas_addr, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x39C, 4))
    frm_fmt, frm_sz, dst0 = struct.unpack("<3I", gdb.read_memory(VE_BASE + 0x600, 12))
    if ve_jpg_en != 1 or jpg_start != 1:
        raise ValueError(f"Unexpected VE JPEG start state en={ve_jpg_en:#x} start={jpg_start:#x}")
    stride = frm_fmt & 0xFFFF
    width, height = frm_sz >> 16, frm_sz & 0xFFFF
    if not (0 < width <= 1920 and 0 < height <= 1080 and stride >= width * 2):
        raise ValueError(f"Invalid VE JPEG geometry {width}x{height} stride={stride}")
    s0 = regs[8]
    pkt_ptr, = struct.unpack("<I", gdb.read_memory(s0 + 0x4C, 4))
    pkt_hdr = struct.unpack("<8I", gdb.read_memory(pkt_ptr, 32))
    phy_base, pkt_size = pkt_hdr[7], pkt_hdr[1]
    if not (GUEST_RAM_START <= phy_base < GUEST_RAM_END and 0 < pkt_size <= 2 * 1024 * 1024):
        raise ValueError(f"Invalid VE JPEG packet buffer {phy_base:#x} size={pkt_size}")
    if not (phy_base <= jpg_bas_addr < phy_base + pkt_size):
        raise ValueError(f"VE scan address {jpg_bas_addr:#x} outside packet")
    jpeg_bytes = gdb.read_memory(phy_base, pkt_size)
    if jpeg_bytes[:2] != b"\xff\xd8":
        raise ValueError("VE JPEG packet does not begin with SOI")
    if not (jpg_254 & 1):
        raise ValueError(f"Unsupported VE non-RGB output jpg_254={jpg_254:#x}")
    fmt_code = (jpg_254 >> 1) & 7
    blit_pc = None
    if boot_cache and fmt_code == 6:
        entry = boot_cache.get((pkt_size, zlib.crc32(jpeg_bytes) & 0xFFFFFFFF))
        if entry is not None and entry[0] == jpeg_bytes and (entry[2], entry[3]) == (width, height):
            blit_pc = trigger_fast_ve_blit(gdb, entry[1], dst0, width * 2, height, stride)
            fmt_name = "RGB565"
            backend = "ram_dma_rgb565"
    if blit_pc is None:
        img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGBA")
        if img.size != (width, height):
            raise ValueError(f"JPEG size {img.size} does not match VE register {width}x{height}")
        raw_rows, fmt_name, bpp = _pack_ve_pixels(img, fmt_code, alpha_override=(jpg_254 >> 8) & 0xFF)
        _write_strided_image(gdb, dst0, raw_rows, width, height, bpp, stride)
        backend = "host_pillow"
    gdb.memory(VE_BASE + 0x200, struct.pack("<2I", 0, 1))
    return {
        "codec": "jpeg",
        "backend": backend,
        "output": hex(dst0),
        "width": width,
        "height": height,
        "stride": stride,
        "format": fmt_name,
        "irq_enabled": bool(jpg_irq_en & 1),
        "blit_pc": blit_pc,
    }


def handle_ve_png(gdb, regs, cache=None):
    from PIL import Image

    ve_png_en, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x18, 4))
    png_irq_en, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x108, 4))
    png_size, png_stride, png_fmt = struct.unpack("<3I", gdb.read_memory(VE_BASE + 0x114, 12))
    dst0, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x130, 4))
    png_start, = struct.unpack("<I", gdb.read_memory(VE_BASE + 0x148, 4))
    clip_pos, clip_sz = struct.unpack("<2I", gdb.read_memory(VE_BASE + 0x160, 8))
    if ve_png_en != 1 or not (png_start & 0x80000000):
        raise ValueError(f"Unexpected VE PNG start state en={ve_png_en:#x} start={png_start:#x}")
    width, height = png_size & 0x1FFF, (png_size >> 16) & 0x1FFF
    stride = png_stride & 0xFFFF
    s0 = regs[8]
    pkt_ptr, = struct.unpack("<I", gdb.read_memory(s0 + 0x50, 4))
    pkt_hdr = struct.unpack("<8I", gdb.read_memory(pkt_ptr, 32))
    phy_base, pkt_size = pkt_hdr[7], pkt_hdr[1]
    if not (GUEST_RAM_START <= phy_base < GUEST_RAM_END and 0 < pkt_size <= 2 * 1024 * 1024):
        raise ValueError(f"Invalid VE PNG packet buffer {phy_base:#x} size={pkt_size}")
    png_bytes = gdb.read_memory(phy_base, pkt_size)
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("VE PNG packet does not begin with PNG signature")
    entry = cache.get(png_bytes) if cache else None
    dma = bool(
        entry
        and entry[1:] == (width, height)
        and not (clip_sz & 0x80000000)
        and not (png_fmt & 7)
        and stride == ((width * 4 + 15) & ~15)
        and GUEST_RAM_START <= dst0 <= GUEST_RAM_END - height * stride
    )
    if dma:
        fmt_name = "ARGB8888"
        gdb.memory(BLIT_ARGS, struct.pack("<3I", entry[0], dst0, stride * height))
    else:
        img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
        if img.size != (width, height):
            raise ValueError(f"PNG size {img.size} does not match VE register {width}x{height}")
        if clip_sz & 0x80000000:
            cx, cy = (clip_pos >> 16) & 0x1FFF, clip_pos & 0x1FFF
            cw, ch = (clip_sz >> 16) & 0x1FFF, clip_sz & 0x1FFF
            img = img.crop((cx, cy, cx + cw, cy + ch))
            width, height = cw, ch
        raw_rows, fmt_name, bpp = _pack_ve_pixels(img, png_fmt & 7)
        _write_strided_image(gdb, dst0, raw_rows, width, height, bpp, stride)
    gdb.memory(VE_BASE + 0x148, struct.pack("<I", png_start & ~0x80000000))
    gdb.memory(VE_BASE + 0x104, struct.pack("<I", 1))
    return {
        "codec": "png",
        "backend": "ram_dma_argb" if dma else "host_pillow",
        "output": hex(dst0),
        "width": width,
        "height": height,
        "stride": stride,
        "format": fmt_name,
        "irq_enabled": bool(png_irq_en & 1),
    }


def read_de_state(gdb) -> dict:
    """Inspect ArtInChip DE UI layer registers (0x18a000a0..0x18a000cf)."""
    ui_ctrl, _ui_size, _, _, ui_rect_ctrl = struct.unpack("<5I", gdb.read_memory(DE_BASE + 0xA0, 20))
    rect_size, rect_off, rect_stride, rect_addr = struct.unpack("<4I", gdb.read_memory(DE_BASE + 0xC0, 16))
    return {
        "ui_enabled": bool(ui_ctrl & 1),
        "ui_format": (ui_ctrl >> 8) & 0x7F,
        "rect0_enabled": bool(ui_rect_ctrl & 1),
        "rect0_size": [rect_size & 0x1FFF, (rect_size >> 16) & 0x1FFF],
        "rect0_offset": [rect_off & 0x1FFF, (rect_off >> 16) & 0x1FFF],
        "rect0_stride": rect_stride & 0x7FFF,
        "rect0_addr": hex(rect_addr),
    }


def validate_de_scanout(fb: dict, de: dict) -> int:
    """Validate that ArtInChip DE UI rect0 points to one of the guest's two RGB565 framebuffers."""
    if (
        not de["ui_enabled"]
        or not de["rect0_enabled"]
        or de["ui_format"] != 14
        or de["rect0_size"] != [480, 272]
        or de["rect0_offset"] != [0, 0]
        or de["rect0_stride"] != 960
        or (fb["width"], fb["height"], fb["stride"], fb["bpp"], fb["bytes"]) != (480, 272, 960, 16, 261120)
    ):
        raise ValueError("Unverified TFT display geometry or layer format")
    addr = int(de["rect0_addr"], 16)
    fb_base = int(fb["address"], 16)
    if (
        not (GUEST_RAM_START <= fb_base <= GUEST_RAM_END - fb["bytes"] * 2)
        or addr not in (fb_base, fb_base + fb["bytes"])
        or addr + fb["bytes"] > GUEST_RAM_END
    ):
        raise ValueError(f"Unexpected TFT display plane {addr:#x} (base={fb_base:#x})")
    return addr


def get_csr(gdb, number: int) -> int:
    value = gdb.command(f"p{number + 66:x}")
    return int.from_bytes(bytes.fromhex(value), "little")


def set_csr(gdb, number: int, value: int):
    gdb.require(f"P{number + 66:x}=" + struct.pack("<I", value).hex())


def exchange_irq_stack(gdb, regs):
    saved = gdb.command("p382")
    gdb.require("P382=" + struct.pack("<I", regs[2]).hex())
    gdb.require("P2=" + saved)


def run(
    ota_path,
    tick_limit: int = 2400,
    *,
    base_ota_path=None,
    qemu_path=None,
    on_stage=None,
    frame_path=None,
    assets: bool = True,
    power_on: bool = True,
    telemetry=None,
    keys=None,
    custom_theme=None,
    nbtheme=None,
    fast_idle: bool = False,
    realtime: bool = False,
    live_preview: bool = False,
    on_frame=None,
    on_clock=None,
    on_event=None,
    command_queue=None,
    stop_event=None,
    scenario=None,
    hot_themes=None,
):
    """Boot and emulate any compatible Ninebot 4.3-inch TFT firmware on QEMU RV32."""
    qemu_exe = find_qemu_executable(qemu_path)
    pkg = load_firmware_package(ota_path, base_ota_path=base_ota_path)
    code = pkg["code"]
    base = pkg["load_addr"]
    profile = pkg["profile"]
    missing = profile.missing_required()
    if missing:
        raise RuntimeError(
            f"Unsupported or unrecognized 4.3-inch RV32 firmware; missing required hooks: {', '.join(missing)}"
        )

    asset_map = dict(pkg["assets"])
    overrides = None
    theme_meta = None
    if assets and custom_theme:
        default_rfs = asset_map.get(b"/data/romfs/default.rfs")
        if default_rfs is None:
            raise ValueError("Custom theme requires /data/romfs/default.rfs (supply --base-ota for partial OTAs)")
        overlay_dir = None if custom_theme == "demo" else Path(custom_theme)
        rfs_bytes, theme_meta = build_demo_custom_theme(default_rfs, overlay_dir=overlay_dir)
        overrides = {b"/data/romfs/default.rfs": rfs_bytes}
    wallpaper_meta = None
    active_theme_header = [None]
    if assets and nbtheme:
        rfs_bytes, wallpaper_meta = load_nbtheme(nbtheme)
        asset_map[NBTHEME_GUEST_PATH] = rfs_bytes
        active_theme_header[0] = bytes(rfs_bytes[:64])

    guest_assets = None
    if assets and asset_map and profile.asset_open and profile.asset_close and profile.asset_read and profile.asset_seek:
        guest_assets = GuestAssets(
            asset_map,
            open_addr=profile.asset_open,
            close_addr=profile.asset_close,
            read_addr=profile.asset_read,
            seek_addr=profile.asset_seek,
            overrides=overrides,
        )

    report = {
        "stages": [],
        "csr_accesses": 0,
        "tick_limit": tick_limit,
        "ota_path": pkg["path"],
        "format": pkg["format"],
        "firmware_size": len(code),
        "firmware_sha256": hashlib.sha256(code).hexdigest(),
        "resolved_profile": profile.summary(),
        "accelerated_io": fast_idle,
    }
    if theme_meta:
        report["custom_theme"] = theme_meta
    if wallpaper_meta:
        report["nbtheme"] = wallpaper_meta

    set_exch = profile.set_exchanged_data
    pending_cmds = []
    if power_on and set_exch is not None:
        pending_cmds.append(("call", set_exch, PROP_POWER_ON_MODE, 1))
        if profile.process_power_on is not None:
            pending_cmds.append(("call", profile.process_power_on, 1, 0))
    scheduled_cmds = []
    if telemetry:
        base_tel_tick = 2050 if power_on else 350
        for cmd in build_telemetry_commands(telemetry, set_exch):
            scheduled_cmds.append((base_tel_tick, cmd))
    if keys and set_exch is not None:
        key_tick = 2200 if power_on else 450
        for spec in keys:
            kcode, kstat, klabel = parse_key_spec(spec)
            scheduled_cmds.append((key_tick, ("key", kcode, kstat, klabel)))
            key_tick += 220
    for when, theme_path in hot_themes or ():
        if active_theme_header[0] is None:
            raise ValueError("--hot-theme requires --nbtheme (a theme must already be active)")
        hot_rfs, _ = load_nbtheme(theme_path)
        scheduled_cmds.append((int(when), ("theme_rfs", bytes(hot_rfs))))
    theme_loader = [None]
    hot_slot = [0]

    timed_inputs = []
    for when, payload in scenario or ():
        if isinstance(payload, str):
            timed_inputs.append((when, ("key", *parse_key_spec(payload))))
        else:
            timed_inputs.extend((when, cmd) for cmd in build_telemetry_commands(payload, set_exch))

    use_loop_hook = bool(
        profile.lvgl_loop_hook is not None
        and set_exch is not None
        and (power_on or telemetry or keys or scenario or command_queue is not None)
    )
    can_tickless_idle = bool(
        fast_idle
        and profile.rt_tick_addr is not None
        and profile.rt_soft_timer_list is not None
        and profile.rt_hard_timer_list is not None
    )

    with ExitStack() as stack:
        preload_files = None
        fast_asset_addrs = None
        boot_cache = None
        native_io_patched = False
        live = bool(live_preview and realtime and fast_idle)
        stage_dir = None
        if fast_idle:
            stage_dir = stack.enter_context(tempfile.TemporaryDirectory())
            preload_files, fast_asset_addrs, boot_cache, native_io_patched = prepare_preload(
                stage_dir, code, guest_assets, profile, live=live
            )
        if realtime and sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.winmm.timeBeginPeriod(1)
                stack.callback(ctypes.windll.winmm.timeEndPeriod, 1)
            except Exception:
                pass

        gdb = stack.enter_context(board(qemu_exe, preload_files=preload_files, cwd=stage_dir))
        gdb.command("qSupported:multiprocess+;xmlRegisters=riscv")
        if gdb.command("QStartNoAckMode") == "OK":
            gdb.no_ack = True
        gdb.command("qXfer:features:read:target.xml:0,700")
        gdb.command("?")

        png_dma = False
        if live and profile.ve_png_start is not None:
            png_off = profile.ve_png_start - base
            if png_off + 6 <= len(code) and code[png_off : png_off + 2] == b"\x68\x00":
                next_w, = struct.unpack_from("<I", code, png_off + 2)
                png_dma = (next_w & 0x7F) == 0x6F and ((next_w >> 7) & 31) == 1

        native_irq = False
        if live and can_use_native_irq(profile):
            ipop_off = profile.ipop - base
            idle_off = profile.idle - base
            cpoll_ok = (
                profile.console_poll is None
                or code[profile.console_poll - base : profile.console_poll - base + 2] == bytes.fromhex("aa85")
            )
            if (
                code[ipop_off : ipop_off + 4] == bytes.fromhex("0b005000")
                and code[idle_off : idle_off + 6] == bytes.fromhex("01448bc78444")
                and cpoll_ok
            ):
                gdb.memory(profile.ipop, _jal(profile.ipop, LIVE_EXIT_PC))
                native_irq = True
        report["native_irq"] = native_irq
        if live:
            report["ram_reader"] = "local" if gdb.enable_live_reads(base) else "gdb"
        if not fast_idle:
            gdb.memory(base, code)
        # Initialize CLIC base config register
        gdb.memory(0x20800004, struct.pack("<I", (4 << 21) | 96))

        # Dynamic stage markers
        stages = {}
        if profile.lv_disp_buffers:
            stages[profile.lv_disp_buffers] = "lv_disp_buffers"
        if profile.fb_alloc:
            stages[profile.fb_alloc] = "guest_fb_alloc"

        csr_set = {base + off for off in profile.csr_sites}
        hooks = [
            profile.uart_iir,
            profile.otp_hook,
            profile.adc_hook,
            profile.spi_xfer,
            profile.uart_dlab,
            0,
            profile.first_irq,
            profile.idle,
            profile.ipop,
            profile.spi_status,
            profile.spi_rx,
            profile.ve_jpeg_start,
            profile.ve_png_start,
            profile.lvgl_flush,
        ]
        if native_irq and profile.ipop in hooks:
            hooks.remove(profile.ipop)
        # LVGL may flush several dirty rectangles before a single DE flip.
        # In live_display mode, read the complete 480x272 front plane on DE swap at idle.
        live_display = bool(live and on_frame is not None and profile.fb_alloc is not None)
        if live_display and profile.lvgl_flush in hooks:
            hooks.remove(profile.lvgl_flush)
        if profile.trap_entry:
            hooks.append(profile.trap_entry)
        if profile.console_poll:
            hooks.append(profile.console_poll)
        if profile.hardkey_cb_hook:
            hooks.append(profile.hardkey_cb_hook)
        if profile.view_switch_hook:
            hooks.append(profile.view_switch_hook)
        if not fast_idle:
            hooks.extend([profile.timer_read, profile.switch_request_bp])

        loop_hook_active = False
        if use_loop_hook and (pending_cmds or scheduled_cmds):
            hooks.append(profile.lvgl_loop_hook)
            loop_hook_active = True

        if guest_assets:
            if fast_idle and native_io_patched:
                hooks.extend([profile.asset_open, profile.asset_close])
            else:
                hooks.extend(profile.asset_stack_deltas.keys())

        bp_set = set(csr_set) | set(h for h in hooks if h is not None) | set(stages.keys())
        for addr in bp_set:
            gdb.require(f"Z0,{addr:x},4")

        shadow = {}
        spi_status_read = False
        uart_ports = set()
        active_uart = None
        ve_irq_pending = False
        ve_isr_verified = False
        de_isr_verified = False
        de_enabled_verified = False
        de_vsync_check = False
        de_vsync_flag_addr = profile.de_vsync_wait_flag
        uart_tx_busy = True
        verified_uart_irqs = set()
        cmd_saved_regs = None
        active_view_id = None
        cmd_return_bp_set = False
        lvgl_ready = False

        sim_wall_t0 = None
        sim_tick_t0 = 0
        clock_due = 0.0
        rate_wall_t0 = time.perf_counter()
        rate_tick_t0 = 0
        sim_speed = 0.0
        shadow_fb = None
        dirty_span = None
        dirty_pix_addr = 0
        live_front = None
        last_frame_emit = 0.0
        last_flush_buf = None

        start = base
        ticks = 0
        waiting = False
        interrupted = None
        count = 0
        report["stop"] = "event limit"
        max_events = None if tick_limit == 0 else (tick_limit * 32 + 24000)
        event_iter = 0

        def _valid_code_ptr(addr: int) -> bool:
            return base <= addr < base + len(code)

        def _hot_push_rfs(new_rfs: bytes) -> dict:
            """Emulate the vehicle's wireless COMMIT: replace /data/themes/active.rfs, then run the
            firmware's own theme_load_path() on it while the previous theme's LVGL objects are live."""
            info = {"tick": count, "rfs_bytes": len(new_rfs), "mode": "commit"}
            fn, path_addr = theme_loader[0] if theme_loader[0] else resolve_theme_loader(gdb)
            theme_loader[0] = (fn, path_addr)
            if fn is None or guest_assets is None or THEME_ACTIVE_PATH not in guest_assets.assets:
                # Fall back to a LIVE_LAYOUT-style swap (layout only; assets stay as booted).
                info.update(_hot_swap_theme_bin(gdb, new_rfs, count, active_theme_header[0]))
                info["mode"] = "layout_only"
                return info
            old = guest_assets.assets[THEME_ACTIVE_PATH]
            guest_assets.assets[THEME_ACTIVE_PATH] = new_rfs
            if fast_asset_addrs is not None:
                addr = HOT_RFS_SLOTS[hot_slot[0] % len(HOT_RFS_SLOTS)]
                hot_slot[0] += 1
                gdb.memory(addr, new_rfs)
                fast_asset_addrs[THEME_ACTIVE_PATH] = (addr, len(new_rfs))
            for slot, (data, pos) in list(guest_assets.handles.items()):
                if data is old:  # the firmware's U: driver keeps active.rfs open
                    guest_assets.handles[slot] = (new_rfs, pos)
                    if fast_asset_addrs is not None and 0x6000 <= slot < 0x6008:
                        gdb.memory(SLOT_TABLE + (slot - 0x6000) * 16,
                                   struct.pack("<2I", *fast_asset_addrs[THEME_ACTIVE_PATH]))
            pending_cmds.insert(0, ("call", fn, path_addr, 0))
            info.update(theme_load_path=hex(fn), path=hex(path_addr))
            return info

        def _consume_special_cmds():
            while pending_cmds and pending_cmds[0][0] in ("theme_bin", "theme_rfs"):
                kind, payload = pending_cmds.pop(0)
                if kind == "theme_rfs":
                    entry = _hot_push_rfs(payload)
                else:
                    entry = _hot_swap_theme_bin(gdb, payload, count, active_theme_header[0])
                    entry["mode"] = "layout_only"
                report.setdefault("theme_hot_swaps", []).append(entry)
                active_theme_header[0] = bytes(payload[:64])
                if on_event:
                    on_event("theme_hot_swap", entry)
            while pending_cmds and pending_cmds[0][0] == "carwithin_frame":
                _, val = pending_cmds.pop(0)
                if isinstance(val, (bytes, bytearray)) and len(val) == 480 * 272 * 2:
                    raw_rgb565 = bytes(val)
                else:
                    import numpy as _np
                    _img = _np.zeros((272, 480, 3), dtype=_np.uint8)
                    _img[:, :, :] = (24, 34, 48)
                    _img[:, :64, :] = (16, 20, 30)
                    _img[22:250, 82:456, :] = (32, 48, 66)
                    _img[118:156, 82:456, :] = (64, 148, 255)
                    _img[34:86, 94:300, :] = (22, 138, 86)
                    _u16 = _img.astype(_np.uint16)
                    raw_rgb565 = (((_u16[:, :, 0] >> 3) << 11) | ((_u16[:, :, 1] >> 2) << 5) | (_u16[:, :, 2] >> 3)).astype("<u2").tobytes()
                # Best-effort CarWithin buffer write when custom status block is active
                try:
                    hdr = struct.unpack("<II", gdb.read_memory(0x4067FF00, 8))
                    if hdr[0] == 0x4E334346:
                        guest_ms, = struct.unpack("<I", gdb.read_memory(0x4067FF3C, 4))
                        gdb.memory(0x403270BC, raw_rgb565)
                        gdb.memory(0x40383CF4, struct.pack("<I", max(1, guest_ms)))
                        gdb.memory(0x40383CCC, b"\x01")
                except Exception:
                    pass

        while max_events is None or event_iter < max_events:
            event_iter += 1
            if stop_event is not None and stop_event.is_set():
                report["stop"] = "stopped"
                break
            gdb.continue_exec(start, timeout=1.5)
            regs = list(gdb.registers())
            pc = regs[32]
            report.update(pc=hex(pc), sp=hex(regs[2]))

            if pc == profile.lvgl_loop_hook and use_loop_hook:
                lvgl_ready = True
                if "lvgl_main_loop" not in report["stages"]:
                    report["stages"].append("lvgl_main_loop")
                    if on_stage:
                        on_stage("lvgl_main_loop")
                if command_queue is not None:
                    while True:
                        try:
                            item = command_queue.get_nowait()
                        except Empty:
                            break
                        if item[0] == "power_on":
                            pending_cmds.append(("call", set_exch, PROP_POWER_ON_MODE, 1))
                            if profile.process_power_on:
                                pending_cmds.append(("call", profile.process_power_on, 1, 0))
                        elif item[0] == "power_off":
                            pending_cmds.append(("call", set_exch, PROP_POWER_ON_MODE, 0))
                            if profile.process_power_on:
                                pending_cmds.append(("call", profile.process_power_on, 0, 0))
                        elif item[0] == "telemetry":
                            pending_cmds.extend(build_telemetry_commands(item[1], set_exch))
                        elif item[0] == "key":
                            kcode, kstat, klabel = parse_key_spec(item[1])
                            pending_cmds.append(("key", kcode, kstat, klabel))
                        elif item[0] == "prop":
                            pending_cmds.append(("call", set_exch, int(item[1]), int(item[2])))
                        elif item[0] == "hot_theme" and active_theme_header[0] is not None:
                            try:
                                pending_cmds.append(("theme_rfs", bytes(load_nbtheme(item[1])[0])))
                            except (OSError, ValueError) as exc:
                                if on_event:
                                    on_event("theme_hot_swap", {"error": str(exc)})
                if scheduled_cmds:
                    ready = [c for t, c in scheduled_cmds if count >= t]
                    if ready:
                        scheduled_cmds = [(t, c) for t, c in scheduled_cmds if count < t]
                        pending_cmds.extend(ready)
                _consume_special_cmds()
                if pending_cmds and cmd_saved_regs is None:
                    nxt = pending_cmds.pop(0)
                    if nxt[0] == "key":
                        _, kcode, kstat, klabel = nxt
                        report.setdefault("injected_keys", []).append(
                            {"tick": count, "label": klabel, "code": kcode, "status": kstat, "view_id": active_view_id}
                        )
                        pending_cmds.insert(0, ("call", set_exch, PROP_KEY_STATUS, kstat))
                        nxt = ("call", set_exch, PROP_KEY_CODE, kcode)
                    _, fn_addr, arg0, arg1 = nxt
                    cmd_saved_regs = regs.copy()
                    regs[2] = (regs[2] - 64) & 0xFFFFFFFF
                    regs[1] = profile.lvgl_cmd_return
                    regs[10] = arg0 & 0xFFFFFFFF
                    regs[11] = arg1 & 0xFFFFFFFF
                    if not cmd_return_bp_set:
                        gdb.require(f"Z0,{profile.lvgl_cmd_return:x},4")
                        cmd_return_bp_set = True
                    gdb.require("G" + struct.pack("<33I", *regs).hex())
                    start = fn_addr
                else:
                    if loop_hook_active and (live or not scheduled_cmds) and (command_queue is None or command_queue.empty()):
                        gdb.require(f"z0,{profile.lvgl_loop_hook:x},4")
                        loop_hook_active = False
                    regs[10] = profile.lvgl_loop_lui_val
                    gdb.require("P10=" + struct.pack("<I", profile.lvgl_loop_lui_val).hex())
                    start = pc + 4

            elif pc == profile.lvgl_cmd_return and cmd_saved_regs is not None:
                _consume_special_cmds()
                if pending_cmds:
                    nxt = pending_cmds.pop(0)
                    if nxt[0] == "key":
                        _, kcode, kstat, klabel = nxt
                        report.setdefault("injected_keys", []).append(
                            {"tick": count, "label": klabel, "code": kcode, "status": kstat, "view_id": active_view_id}
                        )
                        pending_cmds.insert(0, ("call", set_exch, PROP_KEY_STATUS, kstat))
                        nxt = ("call", set_exch, PROP_KEY_CODE, kcode)
                    _, fn_addr, arg0, arg1 = nxt
                    regs = cmd_saved_regs.copy()
                    regs[2] = (regs[2] - 64) & 0xFFFFFFFF
                    regs[1] = profile.lvgl_cmd_return
                    regs[10] = arg0 & 0xFFFFFFFF
                    regs[11] = arg1 & 0xFFFFFFFF
                    gdb.require("G" + struct.pack("<33I", *regs).hex())
                    start = fn_addr
                else:
                    regs = cmd_saved_regs
                    cmd_saved_regs = None
                    if cmd_return_bp_set:
                        gdb.require(f"z0,{profile.lvgl_cmd_return:x},4")
                        cmd_return_bp_set = False
                    if loop_hook_active and (live or not scheduled_cmds) and (command_queue is None or command_queue.empty()):
                        gdb.require(f"z0,{profile.lvgl_loop_hook:x},4")
                        loop_hook_active = False
                    regs[10] = profile.lvgl_loop_lui_val
                    gdb.require("G" + struct.pack("<33I", *regs).hex())
                    start = profile.lvgl_cmd_return

            elif pc == profile.hardkey_cb_hook and profile.hardkey_cb_hook is not None:
                s4 = regs[20]
                view_id = gdb.read_memory(s4, 1)[0] if GUEST_RAM_START <= s4 < GUEST_RAM_END else -1
                ev = {
                    "tick": count,
                    "key_code": regs[10],
                    "key_status": regs[11],
                    "view_id": view_id,
                    "callback": hex(regs[15]),
                }
                report.setdefault("key_events", []).append(ev)
                if on_event:
                    on_event("hardkey", ev)
                regs[1] = pc + 2
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = regs[15]

            elif pc == profile.view_switch_hook and profile.view_switch_hook is not None:
                active_view_id = regs[10]
                ev = {"tick": count, "view_id": active_view_id}
                report.setdefault("view_switches", []).append(ev)
                if on_event:
                    on_event("view", ev)
                regs[12] = profile.view_switch_lui_val
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = pc + 4

            elif pc == profile.ve_jpeg_start:
                info = handle_ve_jpeg(gdb, regs, boot_cache=boot_cache)
                blit_pc = info.pop("blit_pc", None)
                if tick_limit > 0:
                    report.setdefault("ve_decodes", []).append(info)
                else:
                    report["ve_decode_count"] = report.get("ve_decode_count", 0) + 1
                if info["irq_enabled"]:
                    ve_irq_pending = True
                if blit_pc is not None:
                    start = blit_pc
                else:
                    regs[10] = (regs[2] + 0xC) & 0xFFFFFFFF
                    gdb.require("G" + struct.pack("<33I", *regs).hex())
                    start = pc + 2

            elif pc == profile.ve_png_start:
                info = handle_ve_png(gdb, regs, boot_cache) if png_dma else handle_ve_png(gdb, regs)
                if tick_limit > 0:
                    report.setdefault("ve_decodes", []).append(info)
                else:
                    report["ve_decode_count"] = report.get("ve_decode_count", 0) + 1
                if info["irq_enabled"]:
                    ve_irq_pending = True
                if info["backend"] == "ram_dma_argb":
                    start = LIVE_PNG_PC
                else:
                    regs[10] = (regs[2] + 0xC) & 0xFFFFFFFF
                    gdb.require("G" + struct.pack("<33I", *regs).hex())
                    start = pc + 2

            elif pc == profile.lvgl_flush:
                lvgl_ready = True
                de_vsync_check = True
                area = list(struct.unpack("<4i", gdb.read_memory(regs[11], 16)))
                pix_addr = regs[12]
                fb_size = report.get("lv_buffers", {}).get("size", 480 * 272 * 2)
                snap = dict(area=area, pixels=hex(pix_addr), tick=count, sim_speed=round(sim_speed, 2))
                if GUEST_RAM_START <= pix_addr <= GUEST_RAM_END - fb_size:
                    if fast_idle and realtime and on_frame and fb_size == 480 * 272 * 2:
                        now_f = time.perf_counter()
                        y1 = max(0, min(271, int(area[1])))
                        y2 = max(y1, min(271, int(area[3])))
                        if shadow_fb is None:
                            buf = gdb.read_memory(pix_addr, fb_size)
                            shadow_fb = bytearray(buf)
                            last_flush_buf = buf
                            dirty_span = None
                            dirty_pix_addr = pix_addr
                            last_frame_emit = now_f
                            snap["populated"] = any(buf)
                            if "first_flush" not in report:
                                snap["sha256"] = hashlib.sha256(buf).hexdigest()
                            on_frame(buf, dict(snap, view_id=active_view_id))
                        else:
                            dirty_pix_addr = pix_addr
                            if dirty_span is None:
                                dirty_span = [y1, y2]
                            else:
                                dirty_span[0] = min(dirty_span[0], y1)
                                dirty_span[1] = max(dirty_span[1], y2)
                            dy1, dy2 = dirty_span
                            if (now_f - last_frame_emit) >= 0.018 or (dy2 - dy1) >= 260:
                                row_off = dy1 * 960
                                row_len = (dy2 - dy1 + 1) * 960
                                patch = gdb.read_memory(dirty_pix_addr + row_off, row_len)
                                shadow_fb[row_off : row_off + row_len] = patch
                                dirty_span = None
                                last_frame_emit = now_f
                                snap["populated"] = True
                                last_flush_buf = bytes(shadow_fb)
                                on_frame(last_flush_buf, dict(snap, view_id=active_view_id))
                    else:
                        buf = gdb.read_memory(pix_addr, fb_size)
                        last_flush_buf = buf
                        snap["populated"] = any(buf)
                        if tick_limit > 0 or "first_flush" not in report:
                            snap["sha256"] = hashlib.sha256(buf).hexdigest()
                        if on_frame:
                            on_frame(buf, dict(snap, view_id=active_view_id))
                if "lvgl_flush" not in report["stages"]:
                    report["stages"].append("lvgl_flush")
                    if on_stage:
                        on_stage("lvgl_flush")
                if "first_flush" not in report:
                    report["first_flush"] = snap
                report["last_flush"] = snap
                report["flush_count"] = report.get("flush_count", 0) + 1
                regs[2] = (regs[2] - profile.lvgl_flush_stack_delta) & 0xFFFFFFFF
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = pc + 2

            elif guest_assets and pc in profile.asset_stack_deltas:
                result = guest_assets.handle(gdb, regs)
                if result is None:
                    regs[2] = (regs[2] - profile.asset_stack_deltas[pc]) & 0xFFFFFFFF
                    start = pc + 2
                else:
                    if fast_asset_addrs is not None:
                        if pc == profile.asset_open and 0x6000 <= result < 0x6008:
                            path_b = gdb.read_memory(regs[10], 128).split(b"\x00", 1)[0]
                            if path_b in fast_asset_addrs:
                                register_fast_slot(gdb, result, *fast_asset_addrs[path_b])
                        elif pc == profile.asset_close and 0x6000 <= regs[10] < 0x6008:
                            clear_fast_slot(gdb, regs[10])
                    regs[10] = result & 0xFFFFFFFF
                    start = regs[1]
                gdb.require("G" + struct.pack("<33I", *regs).hex())

            elif pc == profile.uart_iir:
                regs[10] = 2 if regs[15] == active_uart else 1
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = pc + 2

            elif pc == profile.otp_hook:
                if regs[15] != 0x19010000:
                    raise ValueError(f"Unexpected OTP controller base {regs[15]:#x}")
                regs[14] &= ~0x10
                gdb.memory(regs[15], struct.pack("<I", regs[14]))
                gdb.memory(regs[15] + 12, bytes(4))
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                report["blank_otp_reads"] = report.get("blank_otp_reads", 0) + 1
                start = pc + 2

            elif pc == profile.adc_hook:
                if regs[12] != 0x19250004:
                    raise ValueError(f"Unexpected ADC register {regs[12]:#x}")
                regs[15] = (regs[16] & 0xFFFE) | (2048 << 16)
                gdb.memory(regs[12], struct.pack("<I", regs[15]))
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                report["synthetic_samples"] = report.get("synthetic_samples", 0) + 1
                start = pc + 2

            elif pc == profile.spi_xfer:
                op = gdb.command(f"m{regs[11]:x},1") if regs[12] else ""
                spi_status_read = op in ("0f", "05")
                key = op if op in ("0f", "05", "9f", "03", "0b", "13", "ff") else "other"
                ops = report.setdefault("flash_commands", {})
                ops[key] = ops.get(key, 0) + 1
                start = pc + 2
                gdb.require("P2=" + struct.pack("<I", (regs[2] - 48) & 0xFFFFFFFF).hex())

            elif pc == profile.uart_dlab:
                uart = regs[9]
                uart_ports.add(uart)
                uart_tx_busy = True
                divisors = bytes.fromhex(gdb.command(f"m{uart:x},8"))
                gdb.memory(uart + 0xB0, divisors)
                gdb.memory(uart + 0x14, struct.pack("<I", 0x60))
                regs[15] = divisors[0]
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                report["uart_configurations"] = report.get("uart_configurations", 0) + 1
                start = pc + 2

            elif pc == profile.spi_status:
                regs[15] = 0x1000
                report["spi_transactions"] = report.get("spi_transactions", 0) + 1
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = pc + 2

            elif pc == profile.spi_rx:
                regs[15] = min(regs[8], 64)
                gdb.memory(regs[9], b"\x00" if spi_status_read else b"\xff")
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = pc + 4

            elif pc in (profile.idle, profile.console_poll):
                if live_display and "guest_fb" in report:
                    de = read_de_state(gdb)
                    if de["ui_enabled"] and de["rect0_enabled"]:
                        try:
                            front = validate_de_scanout(report["guest_fb"], de)
                        except ValueError:
                            front = None
                        if front is not None and front != live_front:
                            live_front = front
                            plane = gdb.read_memory(front, report["guest_fb"]["bytes"])
                            last_flush_buf = plane
                            report["display_flips"] = report.get("display_flips", 0) + 1
                            if report["display_flips"] >= 2:
                                lvgl_ready = True
                            if "lvgl_flush" not in report["stages"]:
                                report["stages"].append("lvgl_flush")
                                if on_stage:
                                    on_stage("lvgl_flush")
                            on_frame(
                                plane,
                                dict(
                                    tick=count,
                                    view_id=active_view_id,
                                    source="DE",
                                    sim_speed=round(sim_speed, 2),
                                    pixels=hex(front),
                                ),
                            )
                if dirty_span is not None and shadow_fb is not None and dirty_pix_addr and fast_idle and realtime and on_frame:
                    now_f = time.perf_counter()
                    if (now_f - last_frame_emit) >= 0.016:
                        dy1, dy2 = dirty_span
                        row_off = dy1 * 960
                        row_len = (dy2 - dy1 + 1) * 960
                        patch = gdb.read_memory(dirty_pix_addr + row_off, row_len)
                        shadow_fb[row_off : row_off + row_len] = patch
                        dirty_span = None
                        last_frame_emit = now_f
                        last_flush_buf = bytes(shadow_fb)
                        on_frame(
                            last_flush_buf,
                            dict(area=[0, dy1, 479, dy2], pixels=hex(dirty_pix_addr), tick=count,
                                 sim_speed=round(sim_speed, 2), populated=True, view_id=active_view_id),
                        )
                if tick_limit > 0 and count >= tick_limit:
                    report["stop"] = "tick limit"
                    break
                while timed_inputs and timed_inputs[0][0] <= count:
                    pending_cmds.append(timed_inputs.pop(0)[1])
                if use_loop_hook and not loop_hook_active:
                    due_input = live and any(t <= count for t, _ in scheduled_cmds)
                    if due_input or pending_cmds or (command_queue is not None and not command_queue.empty()):
                        gdb.require(f"Z0,{profile.lvgl_loop_hook:x},4")
                        loop_hook_active = True
                if native_irq:
                    active_uart = None

                status = get_csr(gdb, 0x300)
                irq = 7
                if status & 8:
                    if ve_irq_pending:
                        if not ve_isr_verified:
                            handler, = struct.unpack("<I", gdb.read_memory(profile.irq_handlers + 4 * VE_IRQ, 4))
                            ve_isr_verified = _valid_code_ptr(handler)
                        if ve_isr_verified:
                            irq = VE_IRQ
                            ve_irq_pending = False
                    if irq == 7 and (live or de_vsync_check or (count & 15) == 0):
                        if not de_enabled_verified:
                            de_ctrl, de_ien = struct.unpack("<2I", gdb.read_memory(DE_BASE + 0x1D0, 8))
                            de_enabled_verified = bool((de_ctrl & 1) and (de_ien & 1))
                        if de_enabled_verified:
                            if not de_isr_verified:
                                handler, = struct.unpack("<I", gdb.read_memory(profile.irq_handlers + 4 * DE_IRQ, 4))
                                if _valid_code_ptr(handler):
                                    de_isr_verified = True
                                    if de_vsync_flag_addr is None:
                                        isr_off = handler - base
                                        de_vsync_flag_addr = decode_de_vsync_flag_from_isr(code[isr_off : isr_off + 0x80])
                            if de_isr_verified and de_vsync_flag_addr is not None:
                                vsync_wait, = struct.unpack("<I", gdb.read_memory(de_vsync_flag_addr, 4))
                                if vsync_wait:
                                    gdb.memory(DE_BASE + 0x1D8, struct.pack("<I", 1))
                                    irq = DE_IRQ
                                else:
                                    de_vsync_check = False
                    if irq == 7 and uart_ports and (live or uart_tx_busy or (count & 15) == 0):
                        found_tx = False
                        for uart in sorted(uart_ports):
                            port = (uart - UART0_BASE) // 0x1000
                            if not 0 <= port < 4:
                                continue
                            ier, _, lcr = struct.unpack("<3I", gdb.read_memory(uart + 4, 12))
                            if (ier & 2) and not (lcr & 0x80):
                                candidate = UART_IRQ_FIRST + port
                                if candidate not in verified_uart_irqs:
                                    handler, = struct.unpack("<I", gdb.read_memory(profile.irq_handlers + 4 * candidate, 4))
                                    if _valid_code_ptr(handler):
                                        verified_uart_irqs.add(candidate)
                                if candidate in verified_uart_irqs:
                                    irq, active_uart = candidate, uart
                                    found_tx = True
                                    break
                        uart_tx_busy = found_tx

                if irq == 7:
                    step = 1
                    if can_tickless_idle and pc == profile.idle and lvgl_ready:
                        rt_tick, rt_hook = struct.unpack("<2I", gdb.read_memory(profile.rt_tick_addr, 8))
                        if rt_hook == 0:
                            soft_head, _, hard_head = struct.unpack("<3I", gdb.read_memory(profile.rt_soft_timer_list, 12))
                            best = 25 if live else 50
                            for head, list_addr in (
                                (hard_head, profile.rt_hard_timer_list),
                                (soft_head, profile.rt_soft_timer_list),
                            ):
                                if head != list_addr and GUEST_RAM_START <= head < GUEST_RAM_END - 24:
                                    tout, = struct.unpack("<I", gdb.read_memory(head + 20, 4))
                                    diff = (tout - rt_tick) & 0xFFFFFFFF
                                    if diff == 0 or diff >= 0x80000000:
                                        best = 1
                                        break
                                    if diff < best:
                                        best = diff
                            if live and sim_wall_t0 is not None:
                                due = sim_tick_t0 + int((time.perf_counter() - sim_wall_t0) * 1000)
                                if due - count > best + 1:
                                    best = max(best, min(25, due - count))
                                if timed_inputs and timed_inputs[0][0] > count:
                                    best = min(best, timed_inputs[0][0] - count)
                            if tick_limit > 0:
                                best = min(best, max(1, tick_limit - count))
                            if scheduled_cmds:
                                nxt_sched = min(t for t, _ in scheduled_cmds)
                                if nxt_sched > count:
                                    best = min(best, nxt_sched - count)
                            if command_queue is not None and not command_queue.empty():
                                best = 1
                            if best > 1:
                                step = best
                                gdb.memory(profile.rt_tick_addr, struct.pack("<I", (rt_tick + step - 1) & 0xFFFFFFFF))
                                if profile.lv_tick_sys_time is not None:
                                    lv_sys, _, lv_cb = struct.unpack("<3I", gdb.read_memory(profile.lv_tick_sys_time, 12))
                                    if lv_cb == 0:
                                        gdb.memory(
                                            profile.lv_tick_sys_time,
                                            struct.pack("<I", (lv_sys + step - 1) & 0xFFFFFFFF),
                                        )
                    count += step
                    ticks += 4000 * step
                    gdb.memory(0x2000BFF8, struct.pack("<Q", ticks))
                    if live and lvgl_ready:
                        now = time.perf_counter()
                        if sim_wall_t0 is None:
                            sim_wall_t0 = rate_wall_t0 = now
                            sim_tick_t0 = rate_tick_t0 = count
                        ahead = sim_wall_t0 + (count - sim_tick_t0) * 0.001 - now
                        if ahead > 0.001 and (command_queue is None or command_queue.empty()):
                            if stop_event is not None:
                                stop_event.wait(ahead)
                            else:
                                time.sleep(ahead)
                            now = time.perf_counter()
                        elif ahead < -2.0:
                            report["clock_resets"] = report.get("clock_resets", 0) + 1
                            sim_wall_t0 = now
                            sim_tick_t0 = count
                        if now - rate_wall_t0 >= 0.5:
                            sim_speed = (count - rate_tick_t0) * 0.001 / (now - rate_wall_t0)
                            rate_wall_t0, rate_tick_t0 = now, count
                        if on_clock and now >= clock_due:
                            on_clock(count, sim_speed)
                            clock_due = now + 0.05
                    elif not live:
                        if (count - rate_tick_t0) >= 32:
                            now = time.perf_counter()
                            dt = now - rate_wall_t0
                            if dt >= 0.20:
                                sim_speed = ((count - rate_tick_t0) / 1000.0) / dt
                                rate_wall_t0 = now
                                rate_tick_t0 = count
                        if realtime and lvgl_ready:
                            now = time.perf_counter()
                            if sim_wall_t0 is None:
                                sim_wall_t0 = now
                                sim_tick_t0 = count
                            else:
                                target_wall = sim_wall_t0 + (count - sim_tick_t0) / 1000.0
                                ahead = target_wall - now
                                if ahead > 0.001 and (command_queue is None or command_queue.empty()):
                                    time.sleep(min(ahead, 0.012))
                                elif ahead < -0.25:
                                    sim_wall_t0 = now
                                    sim_tick_t0 = count
                elif irq == VE_IRQ:
                    report["ve_interrupts"] = report.get("ve_interrupts", 0) + 1
                elif irq == DE_IRQ:
                    report["de_vsync_interrupts"] = report.get("de_vsync_interrupts", 0) + 1
                else:
                    report["uart_tx_interrupts"] = report.get("uart_tx_interrupts", 0) + 1

                if native_irq:
                    gdb.memory(LIVE_IRQ_STATE, struct.pack("<II", 0x80000000 | irq, pc + 2))
                    start = LIVE_ENTER_PC
                    continue

                interrupted = (regs, status, get_csr(gdb, 0x342))
                set_csr(gdb, 0x342, 0x80000000 | irq)
                set_csr(gdb, 0x300, (status & ~8) | 0x1880)
                exchange_irq_stack(gdb, regs)
                start = profile.irq_entry

            elif pc == profile.ipop and interrupted:
                active_uart = None
                saved, status, cause = interrupted
                exchange_irq_stack(gdb, regs)
                set_csr(gdb, 0x300, status)
                set_csr(gdb, 0x342, cause)
                if saved[32] == profile.idle:
                    saved[8] = 0
                else:
                    saved[11] = saved[10]
                gdb.require("G" + struct.pack("<33I", *saved).hex())
                start = saved[32] + 2
                interrupted = None
                if gdb.command("m2080100c,1") == "01":
                    if waiting:
                        gdb.require(f"z0,{profile.restore_irq_ret:x},4")
                    waiting = False
                    set_csr(gdb, 0x341, start)
                    set_csr(gdb, 0x300, (status & ~8) | 0x1880)
                    gdb.memory(0x2080100C, b"\x00")
                    if fast_idle:
                        start = profile.pendsv_resume
                    else:
                        exchange_irq_stack(gdb, saved)
                        stages[profile.ctx_restore_mret] = "context_restore"
                        gdb.require(f"Z0,{profile.ctx_restore_mret:x},4")
                        start = profile.pendsv_entry
                    report["switches"] = report.get("switches", 0) + 1

            elif pc == profile.timer_read:
                if tick_limit > 0 and report.get("timer_reads", 0) >= max(5500, tick_limit * 4):
                    report["stop"] = "timer poll limit"
                    break
                ticks += 4000
                report["timer_reads"] = report.get("timer_reads", 0) + 1
                gdb.memory(0x2000BFF8, struct.pack("<Q", ticks))
                regs[15] = 0x2000C000
                gdb.require("G" + struct.pack("<33I", *regs).hex())
                start = pc + 4

            elif pc == profile.switch_request_bp:
                if not waiting and not interrupted:
                    gdb.require(f"Z0,{profile.restore_irq_ret:x},4")
                    waiting = True
                start = regs[1]

            elif pc in (profile.first_irq, profile.restore_irq_ret):
                if pc == profile.restore_irq_ret and not waiting:
                    report["stop"] = "time slice"
                    break
                status = int.from_bytes(bytes.fromhex(gdb.command("p342")), "little")
                if not (status & 8):
                    start = regs[1]
                    continue
                if gdb.command("m2080100c,1") != "01":
                    gdb.require(f"z0,{pc:x},4")
                    waiting = False
                    start = pc
                    continue
                vector = shadow[0x307] + 3 * 4
                start = int.from_bytes(bytes.fromhex(gdb.command(f"m{vector:x},4")), "little")
                gdb.require("P383=" + struct.pack("<I", pc).hex())
                gdb.require("P342=" + struct.pack("<I", (status & ~8) | 0x1880).hex())
                gdb.memory(0x2080100C, b"\x00")
                gdb.require(f"z0,{pc:x},4")
                waiting = False
                report["switches"] = report.get("switches", 0) + 1
                if pc == profile.first_irq and "software_irq" not in report["stages"]:
                    report["stages"].append("software_irq")
                    if on_stage:
                        on_stage("rtos_startup")
                if fast_idle:
                    if start == profile.pendsv_entry:
                        start = profile.pendsv_resume
                else:
                    exchange_irq_stack(gdb, regs)
                    stages[profile.ctx_restore_mret] = "context_restore"
                    gdb.require(f"Z0,{profile.ctx_restore_mret:x},4")

            elif pc in stages:
                if pc == profile.lv_disp_buffers:
                    report["lv_buffers"] = dict(addresses=[hex(regs[11]), hex(regs[12])], size=regs[13], mode=regs[14])
                if pc == profile.fb_alloc:
                    width, height, stride, size, bpp = struct.unpack("<5I", gdb.read_memory(regs[8] + 0x74, 20))
                    if width == 480 and height == 272 and bpp == 16 and stride == 960 and size == stride * height:
                        report["guest_fb"] = dict(
                            address=hex(regs[10]), width=width, height=height, stride=stride, bytes=size, bpp=bpp
                        )
                stage_name = stages.pop(pc)
                if stage_name not in report["stages"]:
                    report["stages"].append(stage_name)
                    if on_stage:
                        on_stage(stage_name)
                if pc == profile.ctx_restore_mret:
                    exchange_irq_stack(gdb, regs)
                gdb.require(f"z0,{pc:x},4")
                start = pc

            elif pc in csr_set:
                word = struct.unpack_from("<I", code, pc - base)[0]
                csr = word >> 20
                rd, rs = (word >> 7) & 31, (word >> 15) & 31
                old = shadow.get(csr, 0)
                op = (word >> 12) & 7
                if op == 1:
                    shadow[csr] = regs[rs]
                elif op == 2:
                    shadow[csr] = old | regs[rs]
                else:
                    raise ValueError(f"Unexpected CSR op {op} at {pc:#x}")
                if rd:
                    regs[rd] = old
                    gdb.require("G" + struct.pack("<33I", *regs).hex())
                report["csr_accesses"] += 1
                start = pc + 4

            else:
                report["stop"] = "trap" if pc in (0, profile.trap_entry) else "time slice"
                for name, number in [("mepc", 0x341), ("mcause", 0x342), ("mtval", 0x343)]:
                    value = gdb.command(f"p{number + 66:x}")
                    report[name] = hex(int.from_bytes(bytes.fromhex(value), "little"))
                report["return_pc"] = hex(regs[1])
                break

        if native_irq:
            report["switches"] = report.get("switches", 0) + struct.unpack("<I", gdb.read_memory(LIVE_IRQ_STATE + 0x90, 4))[0]
        report["timer_interrupts"] = count
        if guest_assets:
            report["asset_io"] = guest_assets.stats
        report["de_state"] = read_de_state(gdb)

        # Resolve final framebuffer via guest_fb, DE scanout register, or last LVGL flush
        chosen_pixels = None
        if report.get("guest_fb", {}).get("address", "0x0") != "0x0":
            fb = report["guest_fb"]
            base_addr = int(fb["address"], 16)
            alt_addr = base_addr + fb["bytes"]
            pixels = gdb.read_memory(base_addr, fb["bytes"])
            alternate = gdb.read_memory(alt_addr, fb["bytes"])
            de_addr = int(report["de_state"]["rect0_addr"], 16)
            if de_addr == alt_addr and any(alternate):
                chosen_pixels = alternate
                fb["scanout_address"] = hex(alt_addr)
            elif any(pixels):
                chosen_pixels = pixels
                fb["scanout_address"] = hex(base_addr)
            elif any(alternate):
                chosen_pixels = alternate
                fb["scanout_address"] = hex(alt_addr)
        else:
            de = report["de_state"]
            de_addr = int(de["rect0_addr"], 16)
            if de["ui_enabled"] and de["rect0_size"] == [480, 272] and GUEST_RAM_START <= de_addr <= GUEST_RAM_END - 480 * 272 * 2:
                chosen_pixels = gdb.read_memory(de_addr, 480 * 272 * 2)
                report["guest_fb"] = {
                    "address": hex(de_addr),
                    "scanout_address": hex(de_addr),
                    "width": 480,
                    "height": 272,
                    "stride": 960,
                    "bytes": 480 * 272 * 2,
                    "bpp": 16,
                    "populated": any(chosen_pixels),
                }
            elif last_flush_buf is not None:
                chosen_pixels = last_flush_buf

        if frame_path and chosen_pixels and any(chosen_pixels):
            from PIL import Image
            out_path = Path(frame_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            Image.frombytes("RGB", (480, 272), chosen_pixels, "raw", "BGR;16").save(out_path)
            report.setdefault("guest_fb", {})["saved_png"] = str(out_path)
            report["guest_fb"]["saved_sha256"] = hashlib.sha256(chosen_pixels).hexdigest()

    return report
