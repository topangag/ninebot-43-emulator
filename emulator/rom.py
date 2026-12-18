"""Universal parser for Ninebot 4.3-inch OTA partitions, FIT/FDT images, and ROMFS archives."""
import hashlib
import struct

FIT_MAGIC = b"\xd0\x0d\xfe\xed"
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9


def partitions_with_headers(image: bytes):
    """Yield (name, raw_header, target_path_bytes, payload_bytes) for each OTA partition."""
    offset = 0
    seen = set()
    while True:
        if offset in seen or offset + 48 > len(image):
            raise ValueError(f"Invalid partition offset {offset:#x}")
        seen.add(offset)
        name = image[offset : offset + 12].rstrip(b"\x00").decode("ascii", errors="replace")
        size, _, following, header = struct.unpack_from("<4I", image, offset + 12)
        if header < 44 or offset + header > len(image):
            raise ValueError(f"Invalid partition header length {header:#x} at {offset:#x}")
        raw_hdr = image[offset : offset + header]
        start = offset + header
        end = start + size
        if end > len(image) or (following and following < end):
            raise ValueError(f"Partition {name!r} bounds exceed image size")
        expected_md5 = image[offset + 28 : offset + 44]
        if hashlib.md5(image[start:end]).digest() != expected_md5:
            raise ValueError(f"Partition {name!r} MD5 mismatch")
        target = b""
        if header >= 0x80 and raw_hdr[48:49] == b"/":
            target = raw_hdr[48:].split(b"\x00", 1)[0]
        yield name, raw_hdr, target, image[start:end]
        if not following:
            return
        offset = following


def partitions(image: bytes):
    """Yield (name, payload_bytes) for each OTA partition."""
    for name, _, _, payload in partitions_with_headers(image):
        yield name, payload


def read_rom(data: bytes) -> dict:
    """Parse a standard big-endian -rom1fs- archive into {rel_path: bytes}."""
    if data[:8] != b"-rom1fs-":
        raise ValueError("Invalid ROMFS magic (expected -rom1fs-)")
    files = {}
    visited = set()

    def visit(node: int, prefix: str):
        while node:
            if node in visited or node + 16 > len(data):
                raise ValueError("Invalid ROMFS node pointer")
            visited.add(node)
            link, info, size = struct.unpack_from(">III", data, node)
            end = data.index(0, node + 16)
            name = data[node + 16 : end].decode("utf-8", errors="replace")
            start = (end + 16) & ~15
            if name not in (".", ".."):
                path = prefix + name
                ftype = link & 7
                if ftype == 1:
                    visit(info, path + "/")
                elif ftype == 2:
                    if start + size > len(data):
                        raise ValueError(f"ROMFS file bounds exceeded for {path}")
                    files[path] = data[start : start + size]
            node = link & ~15

    root_off = (data.index(0, 16) + 16) & ~15
    visit(root_off, "")
    return files


def _parse_fdt_props(fdt: bytes) -> dict:
    """Minimal Flattened Device Tree parser returning {node_path: {prop_name: bytes}}."""
    if len(fdt) < 40 or fdt[:4] != FIT_MAGIC:
        raise ValueError("Not a valid FDT/FIT image")
    (
        _magic,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        _off_mem_rsvmap,
        _version,
        _last_comp_version,
        _boot_cpuid,
        size_dt_strings,
        size_dt_struct,
    ) = struct.unpack_from(">10I", fdt, 0)
    if totalsize > len(fdt) or off_dt_struct + size_dt_struct > len(fdt):
        raise ValueError("Truncated FDT/FIT header")

    strings = fdt[off_dt_strings : off_dt_strings + size_dt_strings]
    pos = off_dt_struct
    end = off_dt_struct + size_dt_struct
    stack = []
    nodes = {}

    while pos + 4 <= end:
        token, = struct.unpack_from(">I", fdt, pos)
        pos += 4
        if token == FDT_BEGIN_NODE:
            nul = fdt.index(0, pos)
            node_name = fdt[pos:nul].decode("ascii", errors="replace")
            pos = (nul + 4) & ~3
            stack.append(node_name)
            path = "/" + "/".join(p for p in stack if p)
            nodes.setdefault(path, {})
        elif token == FDT_END_NODE:
            if stack:
                stack.pop()
        elif token == FDT_PROP:
            prop_len, name_off = struct.unpack_from(">II", fdt, pos)
            pos += 8
            val = fdt[pos : pos + prop_len]
            pos = (pos + prop_len + 3) & ~3
            str_end = strings.index(0, name_off)
            prop_name = strings[name_off:str_end].decode("ascii", errors="replace")
            path = "/" + "/".join(p for p in stack if p)
            nodes.setdefault(path, {})[prop_name] = val
        elif token == FDT_NOP:
            continue
        elif token == FDT_END:
            break
        else:
            raise ValueError(f"Unknown FDT token {token:#x} at {pos - 4:#x}")

    return {"totalsize": totalsize, "nodes": nodes}


def extract_fit_program(part: bytes) -> tuple:
    """Extract (code_bytes, load_addr) from ANY ArtInChip FIT/FDT firmware partition.

    Parses FDT nodes dynamically instead of relying on fixed header offsets.
    """
    if part[:4] != FIT_MAGIC:
        raise ValueError("Expected FIT firmware (magic 0xd00dfeed)")
    parsed = _parse_fdt_props(part)
    totalsize = parsed["totalsize"]
    nodes = parsed["nodes"]

    # Locate the firmware image node (usually /images/firmware-1 or first child under /images/)
    img_node_path = None
    for path, props in nodes.items():
        if path.startswith("/images/") and path.count("/") == 2:
            if "data-size" in props or "data" in props:
                img_node_path = path
                break
    if img_node_path is None:
        raise ValueError("No firmware image node found in FIT header")

    props = nodes[img_node_path]
    load_addr = 0x40000000
    if "load" in props and len(props["load"]) == 4:
        load_addr = int.from_bytes(props["load"], "big")

    if "data" in props:
        code = props["data"]
    else:
        data_size = int.from_bytes(props["data-size"], "big")
        data_pos = int.from_bytes(props["data-position"], "big") if "data-position" in props else None
        data_off = int.from_bytes(props["data-offset"], "big") if "data-offset" in props else 0
        start = data_pos if data_pos is not None else ((totalsize + 3) & ~3) + data_off
        if start + data_size > len(part):
            raise ValueError(f"FIT payload bounds exceeded: {start:#x}+{data_size:#x} > {len(part):#x}")
        code = part[start : start + data_size]

    # Verify hash subnode if present (MD5 / SHA1 / SHA256)
    for sub_path, sub_props in nodes.items():
        if sub_path.startswith(img_node_path + "/hash") and "algo" in sub_props and "value" in sub_props:
            algo = sub_props["algo"].rstrip(b"\x00").decode("ascii", errors="ignore").lower()
            expected = sub_props["value"]
            if algo == "md5" and hashlib.md5(code).digest() != expected:
                raise ValueError("FIT MD5 checksum mismatch")
            elif algo == "sha1" and hashlib.sha1(code).digest() != expected:
                raise ValueError("FIT SHA1 checksum mismatch")
            elif algo == "sha256" and hashlib.sha256(code).digest() != expected:
                raise ValueError("FIT SHA256 checksum mismatch")

    return code, load_addr


def program(part: bytes) -> bytes:
    """Backward-compatible helper returning only the extracted RV32 code bytes."""
    code, _ = extract_fit_program(part)
    return code
