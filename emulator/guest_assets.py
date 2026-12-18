"""Dynamic read-only guest filesystem mapper for Ninebot 4.3-inch TFT firmware.

Automatically maps all `RAW TFATFS` partitions using the target paths recorded in each
partition's header (e.g., `/data/romfs/default.rfs`, `/data/Font/*.ttf`, etc.),
making it independent of partition indices or firmware version.
"""
import struct

GUEST_RAM_START = 0x40000000
GUEST_RAM_END = 0x42000000
DATA_START = 0x40300000


class GuestAssets:
    def __init__(self, asset_map: dict, open_addr: int, close_addr: int, read_addr: int, seek_addr: int,
                 overrides=None, extra_assets=None, data_start: int = DATA_START):
        self.open_addr = open_addr
        self.close_addr = close_addr
        self.read_addr = read_addr
        self.seek_addr = seek_addr
        self.data_start = data_start
        self.assets = {}
        for key, value in asset_map.items():
            key_bytes = key.encode("ascii") if isinstance(key, str) else bytes(key)
            self.assets[key_bytes] = value
        if extra_assets:
            for key, value in extra_assets.items():
                key_bytes = key.encode("ascii") if isinstance(key, str) else bytes(key)
                self.assets[key_bytes] = value
        if overrides:
            for key, value in overrides.items():
                key_bytes = key.encode("ascii") if isinstance(key, str) else bytes(key)
                self.assets[key_bytes] = value
        self.handles = {}
        self.stats = dict(opens=0, reads=0, bytes=0, seeks=0, closes=0)

    def handle(self, gdb, regs):
        """Return a POSIX result, or None to fall through to the original DFS path."""
        pc, fd, arg, value = regs[32], regs[10], regs[11], regs[12]
        if pc == self.open_addr:
            # Exact pathname lookup. Guest paths never resolve to host files.
            if arg != 0 or not GUEST_RAM_START <= fd <= GUEST_RAM_END - 128:
                return None
            path = gdb.read_memory(fd, 128).split(b"\x00", 1)[0]
            if path not in self.assets:
                return None
            slot = next((s for s in range(0x6000, 0x6008) if s not in self.handles), None)
            if slot is None:
                return -1
            self.handles[slot] = (self.assets[path], 0)
            self.stats["opens"] += 1
            name = path.rsplit(b"/", 1)[-1].decode("ascii", errors="replace")
            names = self.stats.setdefault("files", {})
            names[name] = names.get(name, 0) + 1
            return slot
        if fd not in self.handles:
            return None
        data, offset = self.handles[fd]
        if pc == self.read_addr:
            block = data[offset : offset + min(value, 128 * 1024)]
            if block and not self.data_start <= arg <= GUEST_RAM_END - len(block):
                return -1
            if block:
                gdb.memory(arg, block)
            self.handles[fd] = (data, offset + len(block))
            self.stats["reads"] += 1
            self.stats["bytes"] += len(block)
            return len(block)
        if pc == self.seek_addr:
            if value not in (0, 1, 2):
                return -1
            signed, = struct.unpack("<i", struct.pack("<I", arg))
            target = (0, offset, len(data))[value] + signed
            if not 0 <= target <= 0x7FFFFFFF:
                return -1
            self.handles[fd] = (data, target)
            self.stats["seeks"] += 1
            return target
        if pc == self.close_addr:
            del self.handles[fd]
            self.stats["closes"] += 1
            return 0
        return -1
