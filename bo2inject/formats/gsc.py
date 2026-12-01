"""Black Ops II (T6) compiled GSC ("gscobj") parsing and validation.

Header layout taken from xensik/gsc-tool, src/arc/assembler.cpp
(assembler::assemble) and include/xsk/arc/engine/t6_*.hpp:

  0x00 u64 magic        bytes 80 47 53 43 0D 0A 00 06 on every platform
  0x08 u32 source_crc
  0x0C u32 include_offset
  0x10 u32 animtree_offset
  0x14 u32 cseg_offset
  0x18 u32 stringtablefixup_offset
  0x1C u32 exports_offset
  0x20 u32 imports_offset
  0x24 u32 fixup_offset
  0x28 u32 profile_offset
  0x2C u32 cseg_size
  0x30 u16 name (string pool offset)
  0x32 u16 stringtablefixup_count
  0x34 u16 exports_count
  0x36 u16 imports_count
  0x38 u16 fixup_count
  0x3A u16 profile_count
  0x3C u8  include_count
  0x3D u8  animtree_count
  0x3E u8  flags
  header region = 0x40 bytes

Integers are little-endian on PC (t6 -s pc) and big-endian on PS3
(t6 -s ps3). The PS4 port's byte order is not documented anywhere, so the
injector reads the game's OWN script out of memory and checks which byte
order its header is valid in, then requires the uploaded script to match.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

MAGIC = b"\x80GSC\r\n\x00\x06"
HEADER_SIZE = 0x40
OFFSET_FIELDS = ("include_offset", "animtree_offset", "cseg_offset", "stringtablefixup_offset",
                 "exports_offset", "imports_offset", "fixup_offset", "profile_offset")


@dataclass
class GscHeader:
    endian: str  # "little" | "big"
    source_crc: int
    include_offset: int
    animtree_offset: int
    cseg_offset: int
    stringtablefixup_offset: int
    exports_offset: int
    imports_offset: int
    fixup_offset: int
    profile_offset: int
    cseg_size: int
    name: int
    stringtablefixup_count: int
    exports_count: int
    imports_count: int
    fixup_count: int
    profile_count: int
    include_count: int
    animtree_count: int
    flags: int

    @property
    def min_size(self) -> int:
        """Smallest buffer length consistent with the header's offsets."""
        return max([HEADER_SIZE, self.cseg_offset + self.cseg_size] +
                   [getattr(self, f) for f in OFFSET_FIELDS])


@dataclass
class GscInfo:
    ok: bool
    size: int
    header: GscHeader | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def endian(self) -> str:
        return self.header.endian if self.header else "?"

    def summary(self) -> str:
        if not self.header:
            return "; ".join(self.problems) or "not a T6 GSC"
        h = self.header
        return (f"T6 GSC, {self.size:,} bytes, {h.endian}-endian header, "
                f"{h.exports_count} functions, {h.imports_count} imports, "
                f"{h.include_count} includes, code {h.cseg_size:,} bytes")


def _unpack(data: bytes, endian: str) -> GscHeader:
    e = "<" if endian == "little" else ">"
    vals = struct.unpack_from(e + "10I6H3B", data, 8)
    return GscHeader(endian, *vals)


def _problems(h: GscHeader, size: int | None) -> list[str]:
    out = []
    limit = size if size is not None else 16 * 1024 * 1024
    for f in OFFSET_FIELDS:
        v = getattr(h, f)
        if v and (v < HEADER_SIZE or v > limit):
            out.append(f"{f}=0x{v:X} outside buffer")
    if h.cseg_offset and h.cseg_offset + h.cseg_size > limit:
        out.append("code segment runs past end of buffer")
    if h.exports_count == 0:
        out.append("script exports no functions")
    return out


def parse(data: bytes, size: int | None = None) -> GscInfo:
    """Parse a T6 GSC. `size` is the full buffer length if `data` is only
    the first bytes (e.g. a header read from game memory)."""
    total = size if size is not None else len(data)
    info = GscInfo(ok=False, size=total)
    if len(data) < HEADER_SIZE:
        info.problems.append("shorter than the 64-byte T6 header")
        return info
    if data[:8] != MAGIC:
        info.problems.append("missing T6 GSC magic 80 47 53 43 0D 0A 00 06")
        return info
    candidates = []
    for endian in ("little", "big"):
        h = _unpack(data, endian)
        candidates.append((len(_problems(h, total)), endian, h))
    candidates.sort(key=lambda c: c[0])
    _n, _e, best = candidates[0]
    info.header = best
    info.problems = _problems(best, total)
    if candidates[0][0] == candidates[1][0] and candidates[0][0] == 0:
        info.problems.append("header is valid in both byte orders (ambiguous)")
    info.ok = not info.problems
    return info


def is_compiled(data: bytes) -> bool:
    return data[:8] == MAGIC


def looks_like_source(data: bytes) -> bool:
    if not data or is_compiled(data):
        return False
    sample = data[:4096]
    try:
        text = sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return any(tok in text for tok in ("{", "#include", "init()", "self", "level"))
