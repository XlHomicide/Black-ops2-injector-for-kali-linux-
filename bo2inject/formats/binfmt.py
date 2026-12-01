"""Executable format identification for PS4 / PS3 payload files.

Facts used (public format documentation, e.g. psdevwiki / OpenOrbis):
  * PS4 SELF (signed/fake-signed ELF) magic: 4F 15 3D 1D, header 32 bytes,
    then num_entries * 32-byte segment entries, then the embedded ELF header.
  * PS4 ELF: ELF64, little-endian, e_machine EM_X86_64 (62), and Sony e_type
    values: 0xFE00 SCE_EXEC, 0xFE10 SCE_DYNEXEC, 0xFE18 SCE_DYNAMIC (PRX).
    Homebrew built with OpenOrbis can also be a plain ET_EXEC/ET_DYN ELF.
  * PS3 SELF/SPRX magic: "SCE\\0" (53 43 45 00), big-endian.
  * PS3 ELF: ELF64, big-endian, e_machine EM_PPC64 (21).
  * Black Ops II (IW/T6 engine) compiled GSC script magic: 80 47 53 43 0D 0A 00 06.
A PS4 .bin payload is raw position-independent x86-64 code with no header, so
it can only be checked negatively (not empty, not a known other format).
"""
from __future__ import annotations

import enum
import struct
from dataclasses import dataclass, field

PS4_SELF_MAGIC = b"\x4f\x15\x3d\x1d"
PS3_SCE_MAGIC = b"SCE\x00"
ELF_MAGIC = b"\x7fELF"
T6_GSC_MAGIC = b"\x80GSC\r\n\x00\x06"

EM_PPC64 = 21
EM_X86_64 = 62
ET_NAMES = {
    1: "ET_REL", 2: "ET_EXEC", 3: "ET_DYN",
    0xFE00: "ET_SCE_EXEC", 0xFE01: "ET_SCE_REPLAY_EXEC", 0xFE04: "ET_SCE_RELEXEC",
    0xFE0C: "ET_SCE_STUBLIB", 0xFE10: "ET_SCE_DYNEXEC", 0xFE18: "ET_SCE_DYNAMIC",
}
PRX_TYPES = {0xFE18}
EXEC_TYPES = {2, 3, 0xFE00, 0xFE10}


class Kind(enum.Enum):
    PS4_SELF = "PS4 SELF (signed/fake-signed)"
    PS4_ELF = "PS4 ELF (x86-64)"
    PS4_BIN = "Raw binary payload (assumed PS4 .bin)"
    PS3_SELF = "PS3 SELF/SPRX (Cell PPU)"
    PS3_ELF = "PS3 ELF (PowerPC64)"
    GSC_T6 = "Black Ops II compiled GSC script"
    OTHER_ELF = "ELF for another architecture"
    INVALID = "Invalid / unrecognised"


@dataclass
class FormatInfo:
    kind: Kind
    size: int
    machine: str = ""
    elf_type: str = ""
    elf_type_raw: int = 0
    is_prx: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def is_ps4(self) -> bool:
        return self.kind in (Kind.PS4_SELF, Kind.PS4_ELF, Kind.PS4_BIN)


def _parse_elf(data: bytes, off: int = 0) -> tuple[int, int, int, int] | None:
    """Return (ei_class, ei_data, e_type, e_machine) or None."""
    if len(data) < off + 20 or data[off:off + 4] != ELF_MAGIC:
        return None
    ei_class, ei_data = data[off + 4], data[off + 5]
    endian = "<" if ei_data == 1 else ">"
    e_type, e_machine = struct.unpack_from(endian + "HH", data, off + 16)
    return ei_class, ei_data, e_type, e_machine


def _classify_elf(data: bytes, off: int, info: FormatInfo, from_self: bool) -> None:
    parsed = _parse_elf(data, off)
    if parsed is None:
        info.kind = Kind.INVALID
        info.notes.append("ELF header not found where expected")
        return
    ei_class, ei_data, e_type, e_machine = parsed
    info.elf_type_raw = e_type
    info.elf_type = ET_NAMES.get(e_type, f"0x{e_type:04X}")
    if e_machine == EM_X86_64 and ei_data == 1 and ei_class == 2:
        info.kind = Kind.PS4_SELF if from_self else Kind.PS4_ELF
        info.machine = "x86-64 (AMD Jaguar)"
        info.is_prx = e_type in PRX_TYPES or e_type == 3
    elif e_machine == EM_PPC64 and ei_data == 2:
        info.kind = Kind.PS3_ELF
        info.machine = "PowerPC64 (Cell PPU)"
    else:
        info.kind = Kind.OTHER_ELF
        info.machine = f"e_machine={e_machine}, class={ei_class}, data={ei_data}"


def identify(data: bytes) -> FormatInfo:
    info = FormatInfo(kind=Kind.INVALID, size=len(data))
    if not data:
        info.notes.append("file is empty")
        return info
    head = data[:8]
    if head.startswith(PS4_SELF_MAGIC):
        if len(data) < 32:
            info.notes.append("truncated SELF header")
            return info
        num_entries = struct.unpack_from("<H", data, 24)[0]
        elf_off = 32 + num_entries * 32
        if _parse_elf(data, elf_off) is None:
            # fall back: search the first 64 KiB (defensive against variants)
            found = data.find(ELF_MAGIC, 32, 65536)
            if found < 0:
                info.notes.append("SELF without embedded ELF header")
                return info
            elf_off = found
            info.notes.append(f"embedded ELF found by scan at 0x{found:X}")
        _classify_elf(data, elf_off, info, from_self=True)
        return info
    if head.startswith(PS3_SCE_MAGIC):
        info.kind = Kind.PS3_SELF
        info.machine = "PowerPC64 (Cell PPU)"
        return info
    if head.startswith(T6_GSC_MAGIC):
        info.kind = Kind.GSC_T6
        return info
    if head.startswith(ELF_MAGIC):
        _classify_elf(data, 0, info, from_self=False)
        return info
    if head.startswith((b"PK\x03\x04", b"7z\xbc\xaf", b"Rar!")):
        info.notes.append("this is an archive; extract it and select the payload inside")
        return info
    if head.startswith(b"\x7fCNT"):
        info.notes.append("this is a PS4 .pkg; install it with GoldHEN's package installer instead")
        return info
    sample = data[:512]
    if all(32 <= b < 127 or b in (9, 10, 13) for b in sample):
        info.notes.append("this is a text file (source code/script?), not a compiled payload")
        return info
    info.kind = Kind.PS4_BIN
    info.machine = "unknown (raw code, no header to verify)"
    info.notes.append("raw .bin payloads carry no header; architecture cannot be verified")
    return info
