"""PARAM.SFO reader/writer (format shared by PS3/PS4/PSV, little-endian).

header: magic "\\0PSF", u32 version, u32 key_table_start, u32 data_table_start,
        u32 entry_count
index entry (16 bytes): u16 key_offset, u16 data_fmt, u32 data_len,
        u32 data_max_len, u32 data_offset
data_fmt: 0x0004 utf8-special, 0x0204 utf8 (NUL terminated), 0x0404 u32
"""
from __future__ import annotations

import struct

MAGIC = b"\x00PSF"


class SFOError(ValueError):
    pass


def parse(data: bytes) -> dict[str, str | int]:
    if len(data) < 20 or data[:4] != MAGIC:
        raise SFOError("not a PARAM.SFO file")
    _ver, key_start, data_start, count = struct.unpack_from("<IIII", data, 4)
    if count > 1024 or key_start > len(data) or data_start > len(data):
        raise SFOError("corrupt PARAM.SFO header")
    out: dict[str, str | int] = {}
    for i in range(count):
        off = 20 + i * 16
        if off + 16 > len(data):
            raise SFOError("truncated PARAM.SFO index")
        k_off, fmt, d_len, _d_max, d_off = struct.unpack_from("<HHIII", data, off)
        k_pos = key_start + k_off
        k_end = data.find(b"\0", k_pos)
        if k_end < 0:
            raise SFOError("unterminated key")
        key = data[k_pos:k_end].decode("utf-8", errors="replace")
        d_pos = data_start + d_off
        raw = data[d_pos:d_pos + d_len]
        if fmt == 0x0404 and len(raw) >= 4:
            out[key] = struct.unpack("<I", raw[:4])[0]
        else:
            out[key] = raw.split(b"\0", 1)[0].decode("utf-8", errors="replace")
    return out


def build(entries: dict[str, str | int]) -> bytes:
    """Build a PARAM.SFO (used by the test-suite's simulated console)."""
    keys = sorted(entries)
    key_table = b""
    data_table = b""
    index = b""
    for k in keys:
        v = entries[k]
        if isinstance(v, int):
            fmt, raw, mx = 0x0404, struct.pack("<I", v), 4
        else:
            raw = v.encode() + b"\0"
            fmt, mx = 0x0204, (len(raw) + 3) & ~3
        index += struct.pack("<HHIII", len(key_table), fmt, len(raw), mx, len(data_table))
        key_table += k.encode() + b"\0"
        data_table += raw.ljust(mx, b"\0")
    while len(key_table) % 4:
        key_table += b"\0"
    key_start = 20 + len(index)
    data_start = key_start + len(key_table)
    return MAGIC + struct.pack("<IIII", 0x0101, key_start, data_start, len(keys)) + index + key_table + data_table


def normalize_version(v: str) -> str:
    """'1.11' -> '01.11', '01.11' -> '01.11'. Unknown shapes returned stripped."""
    v = (v or "").strip()
    parts = v.split(".")
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return f"{int(parts[0]):02d}.{int(parts[1]):02d}"
    return v
