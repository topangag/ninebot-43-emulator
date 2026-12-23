"""In-RAM custom theme builder for Ninebot 4.3-inch SKIN / -rom1fs- archives.

Never modifies original OTA binaries on disk.
"""
import hashlib
import io
import struct
from pathlib import Path

from .rom import read_rom


def _pad16(data: bytes) -> bytes:
    rem = len(data) & 15
    return data if rem == 0 else data + bytes(16 - rem)


def _romfs_checksum(data: bytes) -> int:
    """Return the big-endian 32-bit checksum making sum(u32_be) == 0 mod 2^32."""
    total = sum(struct.unpack_from(f">{len(data) // 4}I", data, 0))
    return (-total) & 0xFFFFFFFF


def build_romfs(files: dict, volume_name: bytes = b"default") -> bytes:
    """Build a standard big-endian -rom1fs- image matching rom.read_rom()."""
    root = {}
    for rel_path, content in sorted(files.items()):
        parts = [p for p in rel_path.strip("/").split("/") if p]
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = content

    vol_padded = _pad16(volume_name + b"\x00")
    buf = bytearray(16 + len(vol_padded))
    buf[0:8] = b"-rom1fs-"
    buf[16 : 16 + len(vol_padded)] = vol_padded

    def emit_dir(tree):
        entries = sorted(tree.items())
        first_offset = 0
        prev_header_off = None
        child_dirs = []
        for idx, (name, value) in enumerate(entries):
            hdr_off = len(buf)
            if idx == 0:
                first_offset = hdr_off
            if prev_header_off is not None:
                prev_link, = struct.unpack_from(">I", buf, prev_header_off)
                struct.pack_into(">I", buf, prev_header_off, (prev_link & 15) | hdr_off)
            prev_header_off = hdr_off

            name_bytes = _pad16(name.encode("ascii") + b"\x00")
            if isinstance(value, dict):
                buf.extend(struct.pack(">IIII", 1, 0, 0, 0))
                buf.extend(name_bytes)
                child_dirs.append((hdr_off, value))
            else:
                buf.extend(struct.pack(">IIII", 2, 0, len(value), 0))
                buf.extend(name_bytes)
                buf.extend(_pad16(value))
                hdr_slice = buf[hdr_off : hdr_off + 16 + len(name_bytes)]
                struct.pack_into(">I", buf, hdr_off + 12, _romfs_checksum(hdr_slice))
        for hdr_off, subtree in child_dirs:
            sub_off = emit_dir(subtree)
            struct.pack_into(">I", buf, hdr_off + 4, sub_off)
            end = buf.index(0, hdr_off + 16)
            hdr_end = (end + 16) & ~15
            struct.pack_into(">I", buf, hdr_off + 12, _romfs_checksum(buf[hdr_off:hdr_end]))
        return first_offset

    emit_dir(root)
    rem = len(buf) % 1024
    if rem:
        buf.extend(bytes(1024 - rem))
    struct.pack_into(">I", buf, 8, len(buf))
    struct.pack_into(">I", buf, 12, 0)
    struct.pack_into(">I", buf, 12, _romfs_checksum(buf[: min(512, len(buf))]))
    return bytes(buf)


def build_skin_rfs(template_rfs: bytes, files: dict) -> bytes:
    """Wrap a ROMFS payload with a valid 128-byte Ninebot SKIN header."""
    if len(template_rfs) < 128 or not template_rfs.startswith(b"SKIN"):
        raise ValueError("Invalid SKIN template (expected 128-byte SKIN header)")
    payload = build_romfs(files)
    parsed = read_rom(payload)
    if len(parsed) != len(files):
        raise ValueError(f"ROMFS round-trip count mismatch: {len(parsed)} != {len(files)}")
    header = bytearray(template_rfs[:128])
    struct.pack_into("<I", header, 24, len(payload))
    header[28:44] = hashlib.md5(payload).digest()
    return bytes(header) + payload


def _recolor_png_accent(png_bytes: bytes, mode: str = "cyber_blue") -> bytes:
    """Shift accent colors of a PNG while preserving alpha transparency."""
    import numpy as np
    from PIL import Image

    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    arr = np.asarray(img, dtype=np.uint8).copy()
    r, g, b, a = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2], arr[:, :, 3]
    if mode == "cyber_blue":
        out = arr.copy()
        out[:, :, 0] = (b.astype(np.uint16) * 180 // 255 + r.astype(np.uint16) * 40 // 255).clip(0, 255).astype(np.uint8)
        out[:, :, 1] = np.maximum(g, r // 2)
        out[:, :, 2] = np.maximum(g, b)
        white = (r > 210) & (g > 210) & (b > 210)
        out[white, 0] = 220
        out[white, 1] = 248
        out[white, 2] = 255
        out[:, :, 3] = a
        arr = out
    buf = io.BytesIO()
    Image.fromarray(arr, "RGBA").save(buf, format="PNG")
    return buf.getvalue()


def build_demo_custom_theme(default_rfs_bytes: bytes, overlay_dir=None) -> tuple:
    """Build a custom theme .rfs in RAM from a firmware's default.rfs."""
    rom_off = default_rfs_bytes.find(b"-rom1fs-", 0, 256)
    if rom_off < 0:
        raise ValueError("default.rfs does not contain a -rom1fs- payload")
    files = read_rom(default_rfs_bytes[rom_off:])
    modified = []
    if overlay_dir is not None:
        base = Path(overlay_dir)
        for path in sorted(base.rglob("*")):
            if path.is_file():
                rel = path.relative_to(base).as_posix()
                files[rel] = path.read_bytes()
                modified.append(rel)
    else:
        for rel, data in list(files.items()):
            if rel.startswith("skin/image/") and rel.endswith(".png"):
                files[rel] = _recolor_png_accent(data, mode="cyber_blue")
                modified.append(rel)
    if rom_off == 128 and default_rfs_bytes.startswith(b"SKIN"):
        rfs_bytes = build_skin_rfs(default_rfs_bytes, files)
    else:
        rfs_bytes = default_rfs_bytes[:rom_off] + build_romfs(files)
    return rfs_bytes, {
        "theme_name": Path(overlay_dir).name if overlay_dir else "demo_cyber_blue",
        "modified_files": len(modified),
        "rfs_bytes": len(rfs_bytes),
        "rfs_sha256": hashlib.sha256(rfs_bytes).hexdigest(),
    }


NBTHEME_GUEST_PATH = b"/data/themes/active.rfs"
NBTHEME_MAX_RFS_BYTES = 2 * 1024 * 1024


def load_nbtheme(path) -> tuple:
    """Load a user wallpaper/theme package for /data/themes/active.rfs.

    Accepts a `.nbtheme` ZIP (uses its `compiled/active.rfs` member) or a raw `active.rfs`.
    Returns (rfs_bytes, meta). The file on disk is only read, never modified.
    """
    import json
    import zipfile
    import zlib

    path = Path(path)
    raw = path.read_bytes()
    manifest = {}
    if raw.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = set(zf.namelist())
            if "compiled/active.rfs" not in names:
                raise ValueError(f"{path.name}: .nbtheme 缺少 compiled/active.rfs")
            rfs = zf.read("compiled/active.rfs")
            if "manifest.json" in names:
                try:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                except ValueError:
                    manifest = {}
        want = manifest.get("rfs_crc32")
        if want is not None:
            want = int(want, 16) if isinstance(want, str) else int(want)
            if want != zlib.crc32(rfs):
                raise ValueError(f"{path.name}: manifest rfs_crc32 与 active.rfs 不一致")
    else:
        rfs = raw
    if len(rfs) < 4096:
        raise ValueError(f"{path.name}: active.rfs 只有 {len(rfs)} B，不足 4096 B 头")
    if len(rfs) > NBTHEME_MAX_RFS_BYTES:
        raise ValueError(f"{path.name}: active.rfs {len(rfs)} B 超过 2 MiB 车机上限")
    if rfs.find(b"-rom1fs-", 4096, 4096 + 16) < 0:
        raise ValueError(f"{path.name}: active.rfs 在 4096 偏移处缺少 -rom1fs- 头")
    return rfs, {
        "theme_name": manifest.get("name") or path.stem,
        "source": str(path),
        "guest_path": NBTHEME_GUEST_PATH.decode("ascii"),
        "rfs_bytes": len(rfs),
        "rfs_sha256": hashlib.sha256(rfs).hexdigest(),
    }
