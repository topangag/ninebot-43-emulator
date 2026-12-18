"""Universal offline reader for Ninebot 4.3-inch TFT OTA packages.

Supports:
  1. Encrypted NinebotTea OTA containers (.bin) across all 4.3-inch versions.
  2. Already-decrypted Ninebot partition containers.
  3. Raw FIT images (magic 0xD00DFEED).
  4. Raw RV32 flat binaries (loaded directly at 0x40000000).

No firmware files, serial numbers, or version-specific SHA-256 hashes are hardcoded.
"""
from pathlib import Path
import numpy as np

# Public fixed NinebotTea format constant (see JiuJiuyu77/NinebotDebug-iOS NinebotTea.swift)
NINEBOT_TEA_BASE_KEY = bytes.fromhex("FE801CB2D1EF41A6A41731F5A06824F0")
FIT_MAGIC = b"\xd0\x0d\xfe\xed"


def is_partition_container(raw: bytes) -> bool:
    """Heuristically detect an already-decrypted Ninebot partition table."""
    if len(raw) < 0x80:
        return False
    tag = raw[:12].rstrip(b"\x00")
    return tag.startswith(b"RAW") or tag in (b"TFT", b"APP", b"BOOT", b"BL", b"SKIN")


def decode_ninebot_tea(raw: bytes) -> bytes:
    """Decrypt a NinebotTea-encrypted OTA .bin and verify its trailing checksum."""
    if len(raw) < 16 or len(raw) % 8 != 0:
        raise ValueError(f"Invalid NinebotTea container size: {len(raw)} bytes")
    base = np.frombuffer(NINEBOT_TEA_BASE_KEY, dtype=np.uint8)
    pages = np.arange((len(raw) + 1023) // 1024, dtype=np.uint32).astype(np.uint8)
    keys = (base + pages[:, None] * np.arange(16, dtype=np.uint8)).view("<u4")
    a, b, c, d = np.repeat(keys, 128, axis=0)[: len(raw) // 8].T.copy()
    data = np.frombuffer(raw, dtype="<u4").reshape(-1, 2)
    y, z = data.T.copy()
    for step in range(32, 0, -1):
        total = np.uint32((step * 0x9E3779B9) & 0xFFFFFFFF)
        z -= ((y << 4) + c) ^ (y + total) ^ ((y >> 5) + d)
        y -= ((z << 4) + a) ^ (z + total) ^ ((z >> 5) + b)
    plain = np.column_stack((y, z))
    plain[1:] ^= data[:-1]
    words = plain.ravel()
    checksum = int(words[:-1].sum(dtype=np.uint32))
    expected = ~((checksum << 16) | (checksum >> 16)) & 0xFFFFFFFF
    if expected != int(words[-1]):
        raise ValueError("NinebotTea container checksum mismatch")
    return words[:-1].tobytes()


def load_firmware_container(path):
    """Load any supported 4.3-inch firmware file and return (format_kind, payload_bytes).

    Returns:
        ('container', decrypted_partition_table_bytes)
        ('fit', raw_fit_bytes)
        ('raw_rv32', raw_rv32_code_bytes)
    """
    raw = Path(path).read_bytes()
    if len(raw) < 64:
        raise ValueError(f"Firmware file too small: {path}")
    if raw[:4] == FIT_MAGIC:
        return "fit", raw
    if is_partition_container(raw):
        return "container", raw
    if len(raw) % 8 == 0:
        try:
            decrypted = decode_ninebot_tea(raw)
            if decrypted[:4] == FIT_MAGIC:
                return "fit", decrypted
            return "container", decrypted
        except ValueError:
            pass
    return "raw_rv32", raw
