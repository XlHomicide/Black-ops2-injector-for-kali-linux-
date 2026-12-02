"""GSC injection into the running Black Ops II process via ps4debug.

The approach is the one the BO2 modding scene uses on other platforms:
replace the compiled buffer of a script asset the game loads anyway
(by default maps/mp/gametypes/_clientids.gsc) with your own compiled
script, while you are in the menu/lobby, so it runs when the next match
loads. Your script must therefore provide the entry points the replaced
script had (for _clientids: `init()`).

There are no published, verified memory addresses for the PS4 port, so
NOTHING here is hard-coded. The asset is found at runtime and every
assumption is checked against live memory before anything is written:

  1. read the game's readable memory regions (client-side; ps4debug's own
     CMD_PROC_SCAN has upstream bugs, see README) and find the asset NAME
     string, e.g. "maps/mp/gametypes/_clientids.gsc\\0"
  2. find 8-byte-aligned pointers to that string: candidate asset headers
     (ScriptParseTree: name pointer, length, buffer pointer)
  3. a candidate is accepted only if, within the next 64 bytes, there is a
     pointer to memory starting with the T6 GSC magic AND a 32-bit length
     for which that buffer's header is fully valid. This yields the struct
     layout from live data instead of from a guess.
  4. the game's own script tells us the byte order the port uses; the
     uploaded script must have the same byte order.
  5. inject: allocate memory in the game (CMD_PROC_ALLOC), write the script,
     read it back and compare SHA-256, then rewrite length+pointer in ONE
     write, read the struct back and re-validate it.
  6. restore: write the original struct bytes back and verify.
"""
from __future__ import annotations

import hashlib
import json
import logging
import struct
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import config as config_mod
from .formats import gsc
from .game import GameState, detect_process, detect_via_ftp
from .gsc_scripts import find_beacon_nonce
from .net.goldhen import GoldHENError, GoldHENFTP
from .net.ps4debug import PROT_EXEC, PROT_READ, MapEntry, PS4Debug, PS4DebugError

log = logging.getLogger(__name__)
Progress = Callable[[int, str], None]
MAX_SCRIPT = 16 * 1024 * 1024
ALLOC_ALIGN = 0x4000  # PS4 page size


class GscInjectError(Exception):
    pass


class Cancelled(GscInjectError):
    pass


@dataclass
class ScriptAsset:
    address: int
    name: str
    name_ptr: int
    buffer: int
    length: int
    name_off: int
    len_off: int
    buf_off: int
    header: gsc.GscInfo
    notes: list[str] = field(default_factory=list)

    @property
    def span(self) -> tuple[int, int]:
        lo = min(self.len_off, self.buf_off)
        hi = max(self.len_off + 4, self.buf_off + 8)
        return lo, hi

    def describe(self) -> str:
        return (f"{self.name} asset @ {self.address:#x} (layout name+{self.name_off} len+{self.len_off} "
                f"buf+{self.buf_off}); buffer {self.buffer:#x}, {self.length:,} bytes, "
                f"{self.header.endian}-endian")


@dataclass
class RestoreRecord:
    pid: int
    title_id: str
    asset: int
    span_off: int
    original_hex: str
    alloc_addr: int
    alloc_size: int
    script_name: str
    script_sha256: str
    time: str


def _q(b: bytes, off: int) -> int:
    return struct.unpack_from("<Q", b, off)[0]


def _d(b: bytes, off: int) -> int:
    return struct.unpack_from("<I", b, off)[0]


class GscInjector:
    def __init__(self, cfg: config_mod.Config, profile, dbg_factory: Callable[[], PS4Debug], history,
                 cancel: threading.Event | None = None, ftp_factory: Callable[[], GoldHENFTP] | None = None):
        self.cfg = cfg
        self.g = cfg.gsc
        self.profile = profile
        self._dbg = dbg_factory
        self._ftp = ftp_factory
        self.history = history
        self.cancel = cancel or threading.Event()
        self.restore_file = config_mod.STATE_DIR / "gsc_restore.json"

    # ------------------------------------------------------------ helpers --
    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("cancelled by user")

    def _seed_game_state(self) -> GameState:
        """Best-effort FTP seed for detect_process(), mirroring
        Injector._seed_game_state(); never raises. Without ftp_factory (not
        every caller supplies one - see tests), falls back to the old
        blank-state behavior, which detect_process() still handles safely
        via its own on-demand per-Title-ID FTP lookup when ftp_factory is
        also given to it."""
        if self._ftp is None:
            return GameState()
        try:
            ftp = self._ftp()
        except GoldHENError:
            return GameState()
        try:
            return detect_via_ftp(ftp, self.profile)
        except GoldHENError:
            return GameState()
        finally:
            ftp.close()

    def _game(self, d: PS4Debug) -> GameState:
        st = detect_process(d, self.profile, self._seed_game_state(), ftp_factory=self._ftp)
        if not st.running or st.pid is None:
            reason = f" - {st.status_text}: {st.notes[-1]}" if st.title_mismatch and st.notes else ""
            raise GscInjectError(f"Black Ops II is not running (ps4debug sees no confirmed BO2 eboot.bin process){reason}")
        return st

    def _regions(self, maps: list[MapEntry]) -> list[MapEntry]:
        cap = int(self.g.max_region_mb * 1024 * 1024)
        out = []
        for m in maps:
            if not m.prot & PROT_READ or m.size <= 0:
                continue
            if m.prot & PROT_EXEC and not self.g.scan_exec:
                continue
            if m.size > cap:
                continue
            out.append(m)
        return out

    def _excluded_regions(self, maps: list[MapEntry]) -> list[MapEntry]:
        """The readable regions _regions() leaves out (also-executable
        with scan_exec off, or over max_region_mb) - used only by the
        diagnostic probe in locate() below, to test evidence-first whether
        the asset actually lives in memory the normal scan skips, instead
        of guessing from byte counts alone or blindly widening max_scan_mb
        (a different setting that does not affect either exclusion)."""
        cap = int(self.g.max_region_mb * 1024 * 1024)
        out = []
        for m in maps:
            if not m.prot & PROT_READ or m.size <= 0:
                continue
            if (m.prot & PROT_EXEC and not self.g.scan_exec) or m.size > cap:
                out.append(m)
        return out

    # --------------------------------------------------- DB_FindXAssetHeader --
    # Adapted from SPOMEN (github.com/aban-waleed/SPOMEN, a working BO2 PS4
    # injector): src/SPOMEN.Core/InjectorEngine.cs's FindDb()/Inject() call
    # the engine's own DB_FindXAssetHeader(type, name, ...) through a
    # ps4debug RPC call instead of scanning memory for a name string. This
    # is strictly an alternative, faster FIRST attempt - see locate() below,
    # which falls back to the existing scan on ANY failure here, and never
    # trusts this path's result without the same magic/length validation
    # the scan-based path already does.
    #
    # DB_FindXAssetHeader's address is not hard-coded: it is found the same
    # way SPOMEN finds it, by a byte-signature scan of the game's own
    # executable code for a call site that loads TYPE_SCRIPTPARSETREE (49)
    # into the first integer argument register, calls a function, and then
    # dereferences +0x10 of the result (the buffer-pointer field, matching
    # this project's own struct layout evidence). Like any signature scan,
    # it can fail to match on a different game build - that is exactly the
    # "signature not found" case this falls back from, not a crash.
    TYPE_SCRIPTPARSETREE = 49

    @staticmethod
    def _rx_chunks(d: PS4Debug, pid: int, maps: list[MapEntry]):
        """Yields (chunk_bytes, chunk_base_addr) over every readable+
        executable mapping, 256 KB at a time with a 128-byte tail overlap
        so a signature split across a chunk boundary is still found -
        same approach as SPOMEN's RxChunks(). This always reads
        executable memory regardless of [gsc] scan_exec, which only
        governs the separate, configurable asset-data scan: this is a
        one-time, bounded search over CODE, not the user-tunable data
        scan."""
        for m in maps:
            if not (m.prot & PROT_READ) or not (m.prot & PROT_EXEC) or m.size <= 64:
                continue
            tail = b""
            off = 0
            while off + 32 < m.size:
                want = min(262144, m.size - off)
                try:
                    chunk = d.read_memory(pid, m.start + off, want)
                except PS4DebugError:
                    break
                if len(chunk) != want:
                    break
                buf = tail + chunk
                yield buf, m.start + off - len(tail)
                tail = chunk[-128:] if len(chunk) >= 128 else chunk
                off += 262016

    def _find_db_function(self, d: PS4Debug, pid: int, maps: list[MapEntry]) -> int | None:
        """Signature-scan for DB_FindXAssetHeader's address: a call site
        that loads 49 (TYPE_SCRIPTPARSETREE) into edi (x86-64 opcode
        `BF 31 00 00 00`), followed within 64 bytes by a near CALL
        (`E8 <rel32>`), followed within the next 32 bytes by
        `mov rax, [rax+0x10]` (`48 8B 40 10`) - reading the buffer-pointer
        field of the returned asset record. Pattern and offsets taken
        directly from SPOMEN's FindDb(), not invented here."""
        for buf, base in self._rx_chunks(d, pid, maps):
            i = 0
            while i + 5 <= len(buf):
                if buf[i:i + 5] != b"\xBF\x31\x00\x00\x00":
                    i += 1
                    continue
                for c in range(i + 5, min(i + 5 + 64, len(buf) - 5)):
                    if buf[c] != 0xE8:
                        continue
                    for e in range(c + 5, min(c + 5 + 32, len(buf) - 4)):
                        if buf[e:e + 4] == b"\x48\x8B\x40\x10":
                            (rel,) = struct.unpack_from("<i", buf, c + 1)
                            return base + c + 5 + rel
                i += 1
        return None

    def _find_via_db_lookup(self, d: PS4Debug, pid: int, maps: list[MapEntry], target: str,
                            progress: Progress) -> ScriptAsset | None:
        """Try locating `target` via the game's own asset lookup instead of
        scanning memory. Returns None (never raises) on any failure, so
        locate() can fall back to the scan unchanged - this must never be
        the only way to find an asset."""
        try:
            db_addr = self._find_db_function(d, pid, maps)
            if db_addr is None:
                progress(4, "DB_FindXAssetHeader signature not found (falling back to memory scan)")
                return None
            progress(5, f"DB_FindXAssetHeader @ {db_addr:#x} (by signature); installing RPC stub")
            stub = d.install_rpc(pid)
            name_bytes = target.encode() + b"\0"
            name_addr = d.alloc(pid, len(name_bytes))
            d.write_memory(pid, name_addr, name_bytes)
            data = 0
            for _attempt in range(4):
                data = d.call(pid, stub, db_addr, rdi=self.TYPE_SCRIPTPARSETREE, rsi=name_addr,
                              rdx=1, rcx=0xFFFFFFFFFFFFFFFF)
                if data:
                    break
                time.sleep(0.25)
            if not data:
                progress(6, "DB_FindXAssetHeader returned NULL (falling back to memory scan)")
                return None
            # The asset record SPOMEN documents: name ptr (8) + size u32 (4)
            # + pad (4) + buffer ptr (8) = 24 bytes - matching this
            # project's own default struct-layout assumption (name@0,
            # size@8, buffer@16). The lookup itself guarantees `data` is
            # the record for `target`; what's still independently
            # validated here, exactly like the scan-based path, is that
            # the buffer it points to is real, live T6 GSC data of a
            # consistent size - never trusted on the RPC result alone.
            raw = d.read_memory(pid, data, 32)
            buf_addr = _q(raw, 16)
            size = _d(raw, 8)
            if not self._readable(maps, buf_addr, gsc.HEADER_SIZE):
                progress(6, f"DB lookup result buffer {buf_addr:#x} is not readable (falling back to memory scan)")
                return None
            head = d.read_memory(pid, buf_addr, gsc.HEADER_SIZE)
            if not head.startswith(gsc.MAGIC):
                progress(6, "DB lookup result is not GSC data (falling back to memory scan)")
                return None
            if not (gsc.HEADER_SIZE < size <= MAX_SCRIPT and self._readable(maps, buf_addr, size)):
                progress(6, f"DB lookup result size {size} is not valid (falling back to memory scan)")
                return None
            info = gsc.parse(head, size=size)
            if not (info.ok and size >= info.header.min_size):
                progress(6, "DB lookup result failed header validation (falling back to memory scan)")
                return None
            progress(40, f"Validated via DB_FindXAssetHeader: {target} @ {data:#x}, buffer {buf_addr:#x}, "
                        f"{size:,} bytes")
            return ScriptAsset(data, target, data, buf_addr, size, 0, 8, 16, info,
                              ["located via DB_FindXAssetHeader RPC call (SPOMEN-derived), not a memory scan"])
        except PS4DebugError as e:
            progress(6, f"DB lookup failed ({e}); falling back to memory scan")
            return None

    # ------------------------------------------------- direct magic scan --
    # Adapted from SPOMEN's GscSpy.Scan() (src/SPOMEN.Core/GscSpy.cs), which
    # locates loaded scripts for its library browser by scanning memory
    # directly for the T6 GSC magic, then reading the script's OWN embedded
    # name from right after its header - never by searching for a separate
    # wrapper struct that holds a literal pointer to the name string.
    #
    # This is the likely explanation for "found the name but no pointer to
    # it validated": the name Pass 1 finds is genuine, but it is the name
    # EMBEDDED AS DATA inside the loaded script's own buffer (this
    # project's own gsc.py header format already documents this: offset
    # 0x30 is "name (string pool offset)" - the compiled object carries its
    # own canonical name). Nothing need "point to" that embedded string as
    # a separate absolute pointer - xensik/gsc-tool's own documentation of
    # the T6/"arc" engine family states every such engine resolves assets
    # PURELY BY HASH, not by a name-string pointer sitting in the asset
    # record - so Pass 2's search for "a pointer to this exact name
    # string" can legitimately never find anything, no matter how
    # exhaustively name_offset/buffer_offset/len_offset are searched,
    # because no such pointer may exist in that form at all.
    #
    # This method instead finds the live buffer directly (by magic bytes
    # + its own embedded name, read at the EXACT offset this project's own
    # header parser reports - GscHeader.name - rather than SPOMEN's rougher
    # flat "+64" assumption, which only holds when that field is 0), then
    # searches for pointers to THAT BUFFER's address instead of to the name
    # string - something the game must genuinely dereference to run the
    # script, and so far more likely to exist as a literal pointer than a
    # name reference is.
    def _find_via_magic_scan(self, d: PS4Debug, pid: int, maps: list[MapEntry], target: str,
                             progress: Progress) -> ScriptAsset | None:
        regions = self._regions(maps)
        progress(4, f"Also scanning {len(regions)} regions for live T6 GSC data directly (no name pointer "
                    "assumed)")
        want = target.encode()
        try:
            hits = self._scan(d, pid, regions, [gsc.MAGIC], 1, progress, 4, 8, "Pass 0 (direct magic scan)")[gsc.MAGIC]
        except PS4DebugError:
            return None
        for buf_addr in hits:
            self._check_cancel()
            try:
                head = d.read_memory(pid, buf_addr, gsc.HEADER_SIZE)
            except PS4DebugError:
                continue
            info = gsc.parse(head)
            if not info.header:
                continue
            pool_addr = buf_addr + gsc.HEADER_SIZE + info.header.name
            if not self._readable(maps, pool_addr, len(want) + 1):
                continue
            try:
                raw_name = d.read_memory(pid, pool_addr, min(len(want) + 1, 4096))
            except PS4DebugError:
                continue
            z = raw_name.find(b"\0")
            name = raw_name[:z if z >= 0 else len(raw_name)]
            if name != want:
                continue
            progress(10, f"Found live buffer by magic scan: {target} @ {buf_addr:#x} (embedded name confirmed)")
            wrapper = self._find_pointer_to_buffer(d, pid, maps, regions, buf_addr, head, target, progress)
            if wrapper:
                return wrapper
        return None

    def _find_pointer_to_buffer(self, d: PS4Debug, pid: int, maps: list[MapEntry], regions: list[MapEntry],
                                buf_addr: int, head: bytes, target: str, progress: Progress) -> ScriptAsset | None:
        """Given a buffer address already confirmed to hold `target`'s live
        T6 GSC data (by _find_via_magic_scan() above), find the wrapper
        struct that actually references it: search for 8-byte-aligned
        pointers equal to `buf_addr` itself, then - exactly like
        validate_at() already does for buffer_offset/len_offset, just
        seeded with a known buffer address instead of a known name address
        - try every plausible struct base and length-field offset in the
        same bounded window, accepting one only if it produces a
        consistent, in-range length whose header re-validates. The name
        field is never required here, unlike validate_at()."""
        ptr_needle = struct.pack("<Q", buf_addr)
        found: list[ScriptAsset] = []

        def check(p: int, _nd: bytes) -> bool:
            for bo in range(0, 57, 8):
                struct_addr = p - bo
                try:
                    raw = d.read_memory(pid, struct_addr, 64)
                except PS4DebugError:
                    continue
                if _q(raw, bo) != buf_addr:
                    continue
                buf_span = set(range(bo, bo + 8))
                for lo in (o for o in range(0, 61, 4) if not buf_span & set(range(o, o + 4))):
                    v = _d(raw, lo)
                    if gsc.HEADER_SIZE < v <= MAX_SCRIPT and self._readable(maps, buf_addr, v):
                        info = gsc.parse(head, size=v)
                        if info.ok and v >= info.header.min_size:
                            found.append(ScriptAsset(struct_addr, target, buf_addr, buf_addr, v, 0, lo, bo, info,
                                                     ["located via direct magic scan + buffer-pointer search "
                                                      "(SPOMEN-derived), not a name-string pointer"]))
                            return True
            return False

        self._scan(d, pid, regions, [ptr_needle], 8, progress, 10, 40, "Pass 0b (wrapper for buffer)", check)
        return found[0] if found else None

    @staticmethod
    def _readable(maps: list[MapEntry], addr: int, n: int = 1) -> bool:
        return any(m.start <= addr and addr + n <= m.end and m.prot & PROT_READ for m in maps)

    def _scan(self, d: PS4Debug, pid: int, regions: list[MapEntry], needles: list[bytes],
              align: int, progress: Progress, p0: int, p1: int, label: str,
              stop_after: Callable[[int, bytes], bool] | None = None) -> dict[bytes, list[int]]:
        """Read regions chunk by chunk, return {needle: [addresses]}."""
        chunk = max(64 * 1024, int(self.g.chunk_kb * 1024))
        budget = int(self.g.max_scan_mb * 1024 * 1024)
        overlap = max(len(n) for n in needles) - 1
        total = min(budget, sum(r.size for r in regions)) or 1
        done = 0
        hits: dict[bytes, list[int]] = {n: [] for n in needles}
        seen: set[tuple[bytes, int]] = set()
        t0 = time.monotonic()
        for r in regions:
            addr, carry = r.start, b""
            while addr < r.end and done < budget:
                self._check_cancel()
                n = min(chunk, r.end - addr)
                try:
                    data = d.read_memory(pid, addr, n)
                except PS4DebugError:
                    if not d.connected:
                        raise
                    carry, addr, done = b"", addr + n, done + n  # unreadable page range
                    continue
                buf, base = carry + data, addr - len(carry)
                for nd in needles:
                    pos = buf.find(nd)
                    while pos >= 0:
                        a = base + pos
                        if a % align == 0 and (nd, a) not in seen:
                            seen.add((nd, a))
                            hits[nd].append(a)
                            if stop_after and stop_after(a, nd):
                                return hits
                        pos = buf.find(nd, pos + 1)
                carry = buf[-overlap:] if overlap > 0 else b""
                addr += n
                done += n
                pct = p0 + int((p1 - p0) * min(done, total) / total)
                rate = done / max(time.monotonic() - t0, 1e-3) / 1e6
                progress(pct, f"{label}: {done / 1e6:,.0f}/{total / 1e6:,.0f} MB ({rate:.1f} MB/s)")
        return hits

    def _not_found_detail(self, target: str, maps: list[MapEntry], region_bytes: int,
                          probed_excluded: bool, found_in_excluded: bool) -> str:
        """Build an evidence-based explanation for why the asset-name scan
        found nothing - instead of always telling the user to raise
        [gsc] max_scan_mb, which is only the right advice if the scan
        actually stopped at that budget. If the scan instead covered every
        eligible byte (region_bytes <= the budget - the common case), that
        advice is actively wrong: raising the budget would change nothing,
        since nothing was left unscanned. When memory was excluded by
        [gsc] scan_exec=false (also-executable regions) or
        [gsc] max_region_mb (oversized regions), locate() actually tests
        whether the asset name is sitting in there (see below) instead of
        just reporting byte counts and leaving it to guesswork - this
        reports that tested result, not a guess.
        """
        budget_bytes = int(self.g.max_scan_mb * 1024 * 1024)
        if region_bytes > budget_bytes:
            extent = (f"the scan stopped at the [gsc] max_scan_mb budget ({self.g.max_scan_mb:,.0f} MB) "
                     f"before covering all {region_bytes / 1e6:,.0f} MB of eligible memory - raising it "
                     "may help")
        else:
            extent = (f"the scan covered all {region_bytes / 1e6:,.0f} MB of eligible memory, which is "
                      f"already under the {self.g.max_scan_mb:,.0f} MB [gsc] max_scan_mb budget, so "
                      "raising that budget would not change anything")
        readable = [m for m in maps if (m.prot & PROT_READ) and m.size > 0]
        cap = int(self.g.max_region_mb * 1024 * 1024)
        exec_excluded = sum(m.size for m in readable if (m.prot & PROT_EXEC) and not self.g.scan_exec)
        oversized_excluded = sum(m.size for m in readable
                                 if not ((m.prot & PROT_EXEC) and not self.g.scan_exec) and m.size > cap)
        extra = ""
        # Only mention these if they would round to at least 1 MB -
        # otherwise "0 MB of memory was skipped" reads as noise, not
        # actionable evidence.
        if exec_excluded >= 1_000_000:
            extra += (f" {exec_excluded / 1e6:,.0f} MB of readable memory is also marked executable and "
                      "excluded because [gsc] scan_exec is off.")
        if oversized_excluded >= 1_000_000:
            extra += (f" {oversized_excluded / 1e6:,.0f} MB was excluded for exceeding [gsc] max_region_mb "
                      f"({self.g.max_region_mb:,.0f} MB per region).")
        if probed_excluded:
            if found_in_excluded:
                extra += (" The asset name WAS found inside that excluded memory when checked just now - "
                          "enable [gsc] scan_exec and/or raise [gsc] max_region_mb (GSC tab) to include it, "
                          "then retry. This will make the scan slower.")
            else:
                extra += (" The asset name was NOT found in that excluded memory either (checked just now), "
                          "so enabling [gsc] scan_exec or raising [gsc] max_region_mb would not help.")
        return (f"'{target}' not found in game memory for profile '{self.profile.name}': {extent}.{extra} "
                "Possible cause (not confirmed by this app): a multiplayer map/lobby is not currently "
                "loaded on the console - script assets only exist in memory while their fastfile is "
                "loaded, and this tool has no way to check that directly.")

    # ------------------------------------------------------------- locate --
    def validate_at(self, d: PS4Debug, pid: int, maps: list[MapEntry], struct_addr: int,
                    target: str) -> ScriptAsset | None:
        """Check whether `struct_addr` is the base of a ScriptParseTree-like
        struct for `target`: a name pointer, a length, and a buffer pointer
        (live T6 GSC magic). Nothing about the real PS4 layout is assumed:
        for each of name_offset/buffer_offset/len_offset left at -1 ("auto"
        - see config.toml), every offset in the same bounded window
        (0, 8, ..., 56 for pointers; 0, 4, ..., 60 for the length) is tried,
        and a candidate is only accepted once ALL of it is independently
        confirmed against live memory: the name pointer must point to the
        exact asset path string, the buffer pointer must point to live
        bytes starting with the T6 GSC magic, and the length must produce a
        structurally valid, in-range header. A struct_addr that doesn't
        actually hold a valid header at ANY offset combination returns
        None - this never fabricates a match.
        """
        name_offs = [int(self.g.name_offset)] if self.g.name_offset >= 0 else list(range(0, 57, 8))
        want = target.encode() + b"\0"
        try:
            raw = d.read_memory(pid, struct_addr, 64)
        except PS4DebugError:
            return None
        candidates: list[ScriptAsset] = []
        for no in name_offs:
            name_ptr = _q(raw, no)
            if not self._readable(maps, name_ptr, len(want)):
                continue
            try:
                if d.read_memory(pid, name_ptr, len(want)) != want:
                    continue
            except PS4DebugError:
                continue

            name_span = set(range(no, no + 8))
            buf_offs = [int(self.g.buffer_offset)] if self.g.buffer_offset >= 0 else \
                [o for o in range(0, 57, 8) if o not in name_span]
            buffers = []
            for bo in buf_offs:
                p = _q(raw, bo)
                if not self._readable(maps, p, gsc.HEADER_SIZE):
                    continue
                try:
                    head = d.read_memory(pid, p, gsc.HEADER_SIZE)
                except PS4DebugError:
                    continue
                if head.startswith(gsc.MAGIC):
                    buffers.append((bo, p, head))
            if len(buffers) != 1:
                continue
            bo, buf, head = buffers[0]
            used = name_span | set(range(bo, bo + 8))
            len_offs = [int(self.g.len_offset)] if self.g.len_offset >= 0 else \
                [o for o in range(0, 61, 4) if not used & set(range(o, o + 4))]
            lens = []
            for lo in len_offs:
                v = _d(raw, lo)
                if gsc.HEADER_SIZE < v <= MAX_SCRIPT and self._readable(maps, buf, v):
                    info = gsc.parse(head, size=v)
                    if info.ok and v >= info.header.min_size:
                        lens.append((lo, v, info))
            if not lens:
                continue
            notes = []
            if len(lens) > 1:
                # prefer the field between the name and buffer pointers (ScriptParseTree order)
                between = [x for x in lens if min(no, bo) < x[0] < max(no, bo)]
                lens = between or sorted(lens, key=lambda x: x[0])
                notes.append(f"several length candidates; chose +{lens[0][0]} (set [gsc] len_offset to override)")
            lo, v, info = lens[0]
            candidates.append(ScriptAsset(struct_addr, target, name_ptr, buf, v, no, lo, bo, info, notes))
        if len(candidates) != 1:
            # Zero: nothing validated at this address. More than one: ambiguous
            # (more than one name_offset guess happened to produce a fully
            # valid struct here) - refuse to pick one rather than guess.
            return None
        return candidates[0]

    def _check_scan_settings(self) -> None:
        """Validate [gsc] scan-tuning values before a scan starts, so a
        bad one (zero/negative, or non-finite from a hand-edited
        config.toml) fails with a clear, specific reason instead of
        silently excluding everything (max_region_mb<=0 would make every
        region "oversized") or looping strangely (max_scan_mb<=0)."""
        bad: list[str] = []
        if not (self.g.max_region_mb > 0):
            bad.append(f"[gsc] max_region_mb must be greater than 0 (currently {self.g.max_region_mb!r})")
        if not (self.g.max_scan_mb > 0):
            bad.append(f"[gsc] max_scan_mb must be greater than 0 (currently {self.g.max_scan_mb!r})")
        if not (self.g.chunk_kb > 0):
            bad.append(f"[gsc] chunk_kb must be greater than 0 (currently {self.g.chunk_kb!r})")
        if bad:
            raise GscInjectError("Invalid GSC scan setting(s): " + "; ".join(bad) + ". Fix these in the "
                                 "GSC tab or config.toml before scanning.")

    def locate(self, d: PS4Debug, pid: int, target: str, progress: Progress) -> ScriptAsset:
        self._check_scan_settings()
        maps = d.process_maps(pid)
        if self.g.asset_address:
            a = self.validate_at(d, pid, maps, int(self.g.asset_address), target)
            if a:
                progress(40, f"Configured asset address validated: {a.describe()}")
                return a
            raise GscInjectError(f"[gsc] asset_address {int(self.g.asset_address):#x} does not hold a valid "
                                 f"'{target}' asset in this process. Clear it to use automatic search.")
        if self.g.use_db_lookup:
            a = self._find_via_db_lookup(d, pid, maps, target, progress)
            if a:
                return a
        if self.g.use_magic_scan:
            a = self._find_via_magic_scan(d, pid, maps, target, progress)
            if a:
                return a
        regions = self._regions(maps)
        region_bytes = sum(r.size for r in regions)
        progress(2, f"Profile '{self.profile.name}'; effective scan settings: max_scan_mb={self.g.max_scan_mb:,.0f}, "
                    f"max_region_mb={self.g.max_region_mb:,.0f}, scan_exec={self.g.scan_exec}, "
                    f"chunk_kb={self.g.chunk_kb:,.0f}")
        progress(3, f"Searching {len(regions)} readable regions ({region_bytes / 1e6:,.0f} MB) for '{target}'")
        needle = target.encode() + b"\0"
        names = self._scan(d, pid, regions, [needle], 1, progress, 3, 45, "Pass 1/2 (asset name)")[needle]
        if not names:
            excluded = self._excluded_regions(maps)
            probed_excluded = bool(excluded)
            found_in_excluded = False
            if probed_excluded:
                excluded_bytes = sum(r.size for r in excluded)
                progress(45, f"Not found in {region_bytes / 1e6:,.0f} MB of eligible memory; testing "
                            f"{excluded_bytes / 1e6:,.0f} MB normally excluded by scan_exec/max_region_mb "
                            "for the asset name, instead of guessing")
                probe_hits = self._scan(d, pid, excluded, [needle], 1, progress, 45, 46,
                                        "Pass 1b (checking excluded regions)")[needle]
                found_in_excluded = bool(probe_hits)
            raise GscInjectError(self._not_found_detail(target, maps, region_bytes, probed_excluded,
                                                        found_in_excluded))
        progress(46, f"Name found at {len(names)} address(es): " + ", ".join(f"{a:#x}" for a in names[:6]))
        # Candidate struct base addresses: for each place a pointer-to-the-
        # name was found, try every name_offset this struct's name pointer
        # could plausibly sit at (same auto-search as validate_at() itself
        # uses for buffer_offset/len_offset) - a wrong guess here will
        # essentially never also validate a real buffer pointer + magic +
        # consistent length at that address, so this doesn't need to be
        # exact up front, only exhaustive within the same bounded window.
        name_offs = [int(self.g.name_offset)] if self.g.name_offset >= 0 else list(range(0, 57, 8))
        ptr_needles = {struct.pack("<Q", a): a for a in names}
        found: list[ScriptAsset] = []

        def check(addr: int, _nd: bytes) -> bool:
            for no in name_offs:
                a = self.validate_at(d, pid, maps, addr - no, target)
                if a:
                    found.append(a)
                    return True
            return False

        self._scan(d, pid, regions, list(ptr_needles), 8, progress, 46, 92, "Pass 2/2 (asset header)", check)
        if not found:
            raise GscInjectError(
                f"Found the name '{target}' but no pointer to it validated as a script asset (pointer to a "
                "T6 GSC buffer + consistent length). The PS4 port may use a different layout: set "
                "[gsc] name_offset/buffer_offset/len_offset, or asset_address from a verified source.")
        a = found[0]
        progress(94, f"Validated: {a.describe()}")
        for n in a.notes:
            log.warning(n)
        return a

    # ------------------------------------------------------------- inject --
    def _load_records(self) -> list[RestoreRecord]:
        try:
            return [RestoreRecord(**r) for r in json.loads(self.restore_file.read_text())]
        except (OSError, ValueError, TypeError):
            return []

    def _save_records(self, recs: list[RestoreRecord]) -> None:
        try:
            self.restore_file.parent.mkdir(parents=True, exist_ok=True)
            self.restore_file.write_text(json.dumps([asdict(r) for r in recs], indent=2))
        except OSError as e:
            log.warning("could not save restore record: %s", e)

    def _verify_patched(self, d: PS4Debug, pid: int, maps: list[MapEntry], asset: ScriptAsset,
                       new_buffer: int, new_size: int) -> bool:
        """Confirm a patch actually took effect by re-reading exactly the
        two fields it touched (buf_off, len_off) and confirming the new
        buffer is still live T6 GSC data - WITHOUT re-running the full
        discovery algorithm's name-pointer check.

        That check is appropriate during locate()'s own scan-based
        search (name_off there is literally what was just found and
        validated), but asset.address/name_off hasn't moved and nothing
        this method touches could change it, so re-deriving it here adds
        no real safety - and for an asset found via the DB_FindXAssetHeader
        RPC path (_find_via_db_lookup()), it actively breaks correct
        patches: that path trusts the ENGINE's own lookup for identity by
        design (exactly like SPOMEN does) and never independently confirms
        a literal name pointer at offset 0, so insisting on one here could
        reject a successful, correct patch and roll it back for no real
        reason. SPOMEN's own post-patch check (InjectorEngine.cs's Inject())
        is even lighter - it only re-reads the size field it just wrote;
        this also re-confirms the buffer pointer and live magic, which is
        strictly more evidence, without that unrelated assumption bundled
        into it.
        """
        try:
            raw = d.read_memory(pid, asset.address, 64)
        except PS4DebugError:
            return False
        buf = _q(raw, asset.buf_off)
        size = _d(raw, asset.len_off)
        if buf != new_buffer or size != new_size:
            return False
        if not self._readable(maps, buf, gsc.HEADER_SIZE):
            return False
        try:
            head = d.read_memory(pid, buf, gsc.HEADER_SIZE)
        except PS4DebugError:
            return False
        return head.startswith(gsc.MAGIC)

    def inject(self, script: bytes, script_name: str, progress: Progress) -> str:
        info = gsc.parse(script)
        if not info.ok:
            raise GscInjectError("script failed validation: " + "; ".join(info.problems))
        if len(script) > MAX_SCRIPT:
            raise GscInjectError("script too large")
        target = self.g.target_script
        try:
            with self._dbg() as d:
                game = self._game(d)
                pid = game.pid
                progress(2, f"Game PID {pid} ({game.title_id})")
                asset = self.locate(d, pid, target, progress)
                recs = [r for r in self._load_records() if r.pid == pid]
                previous = next((r for r in recs if r.asset == asset.address), None)
                if previous is None and asset.length == 0:
                    raise GscInjectError("asset has zero length; refusing")
                if info.endian != asset.header.endian:
                    raise GscInjectError(
                        f"byte-order mismatch: the game's own script is {asset.header.endian}-endian, your script "
                        f"is {info.endian}-endian. Recompile for the matching platform "
                        f"({'-s pc' if asset.header.endian == 'little' else '-s ps3'}).")
                progress(95, f"Script OK ({info.summary()}); byte order matches the game")

                lo, hi = asset.span
                original_span = d.read_memory(pid, asset.address + lo, hi - lo)
                size = len(script)
                alloc_size = (size + ALLOC_ALIGN - 1) // ALLOC_ALIGN * ALLOC_ALIGN
                addr = d.alloc(pid, alloc_size)
                d.write_memory(pid, addr, script)
                back = d.read_memory(pid, addr, size)
                if hashlib.sha256(back).digest() != hashlib.sha256(script).digest():
                    raise GscInjectError(f"read-back of script at {addr:#x} does not match what was written")
                progress(97, f"Script written to {addr:#x} ({alloc_size:#x} bytes allocated) and verified")

                new_span = bytearray(original_span)
                struct.pack_into("<I", new_span, asset.len_off - lo, size)
                struct.pack_into("<Q", new_span, asset.buf_off - lo, addr)
                d.write_memory(pid, asset.address + lo, bytes(new_span))
                check_maps = d.process_maps(pid)
                if not self._verify_patched(d, pid, check_maps, asset, addr, size):
                    d.write_memory(pid, asset.address + lo, original_span)  # roll back
                    raise GscInjectError("asset did not validate after patching; original pointer restored")
                if previous is not None:
                    original_hex = previous.original_hex  # keep the game's true original
                    recs.remove(previous)
                else:
                    original_hex = original_span.hex()
                recs.append(RestoreRecord(pid, game.title_id, asset.address, lo, original_hex, addr,
                                          alloc_size, script_name, hashlib.sha256(script).hexdigest(),
                                          time.strftime("%Y-%m-%dT%H:%M:%S")))
                self._save_records(recs)
                try:
                    if self.cfg.ps4debug.notify:
                        d.notify(f"GSC injected: {script_name}", self.cfg.ps4debug.notify_type)
                except PS4DebugError:
                    pass
        except PS4DebugError as e:
            self.history.add("inject_gsc", script_name, False, str(e))
            raise GscInjectError(f"ps4debug: {e}") from e
        except GscInjectError as e:
            self.history.add("inject_gsc", script_name, False, str(e))
            raise
        msg = (f"VERIFIED: {target} now points to your script ({size:,} bytes @ {addr:#x}). "
               "It runs the next time the game loads this script: start a private match / custom game "
               "(or restart the map) from the lobby.")
        self.history.add("inject_gsc", script_name, True, msg, game.title_id, hashlib.sha256(script).hexdigest())
        progress(100, msg)
        return msg

    def restore(self, progress: Progress) -> str:
        recs = self._load_records()
        if not recs:
            return "Nothing to restore (no GSC injection recorded)."
        try:
            with self._dbg() as d:
                game = self._game(d)
                live = [r for r in recs if r.pid == game.pid]
                stale = len(recs) - len(live)
                if not live:
                    self._save_records([])
                    return (f"The recorded injection(s) belong to an earlier game session ({stale}); the game has "
                            "restarted, so its scripts are already original. Records cleared.")
                for r in live:
                    orig = bytes.fromhex(r.original_hex)
                    d.write_memory(game.pid, r.asset + r.span_off, orig)
                    if d.read_memory(game.pid, r.asset + r.span_off, len(orig)) != orig:
                        raise GscInjectError(f"restore of asset {r.asset:#x} did not read back correctly")
                    progress(60, f"Asset {r.asset:#x} restored to its original buffer")
                    # The allocation is intentionally NOT freed: the script VM may still reference code
                    # it already linked from it, and freeing it could crash the game. It is a few KB.
        except PS4DebugError as e:
            raise GscInjectError(f"ps4debug: {e}") from e
        self._save_records([])
        msg = ("Original script pointer restored and verified. Already-running script code stays active until "
               "the map/match reloads.")
        self.history.add("restore_gsc", "", True, msg)
        progress(100, msg)
        return msg

    def verify_beacon(self, nonce: str, progress: Progress) -> tuple[bool, str]:
        """Search the running game's memory for a joined beacon marker
        (see gsc_scripts.make_beacon). A hit is strong evidence the VM
        executed the spliced line; a miss is reported as "not observed",
        since whether the PS4 port keeps script strings as plain
        NUL-terminated ASCII in a readable region is not documented."""
        needle = b"BO2IX"
        try:
            with self._dbg() as d:
                game = self._game(d)
                maps = d.process_maps(game.pid)
                regions = self._regions(maps)
                progress(5, f"Searching {len(regions)} regions for beacon marker (nonce {nonce})")
                hits = self._scan(d, game.pid, regions, [needle], 1, progress, 5, 95, "Beacon scan")[needle]
                for addr in hits:
                    try:
                        blob = d.read_memory(game.pid, addr, 128)
                    except PS4DebugError:
                        continue
                    found_nonce = find_beacon_nonce(blob)
                    if found_nonce == nonce:
                        msg = f"VERIFIED: beacon {nonce} found in game memory at {addr:#x} - the script executed"
                        progress(100, msg)
                        self.history.add("verify_beacon", "", True, msg, game.title_id)
                        return True, msg
        except PS4DebugError as e:
            raise GscInjectError(f"ps4debug: {e}") from e
        msg = (f"Beacon {nonce} not observed in game memory. This does not prove the script did not run - it "
               "proves only that this specific string could not be found in the regions searched (the "
               "function that contains it may not have executed yet, or script strings may not be stored "
               "as plain readable bytes on this build).")
        progress(100, msg)
        self.history.add("verify_beacon", "", False, msg)
        return False, msg

    def dump_original(self, out: Path, progress: Progress) -> str:
        with self._dbg() as d:
            game = self._game(d)
            asset = self.locate(d, game.pid, self.g.target_script, progress)
            data = d.read_memory(game.pid, asset.buffer, asset.length)
        out.write_bytes(data)
        msg = f"Dumped {asset.length:,} bytes of {asset.name} to {out} ({asset.header.endian}-endian)"
        progress(100, msg)
        return msg
