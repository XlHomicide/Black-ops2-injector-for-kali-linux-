import os
import stat
import struct
import sys
import threading
from pathlib import Path

import pytest

from bo2inject import config as config_mod
from bo2inject.formats import gsc
from bo2inject.gsc_compiler import CompileError, compile_source
from bo2inject.gsc_inject import GscInjectError, GscInjector
from bo2inject.history import History
from bo2inject.injector import Injector
from sim_console import ASSET_ADDR, NAME_ADDR, ORIG_BUF, SimConsole, build_t6


@pytest.fixture
def sim():
    s = SimConsole(ps4debug_running=True)
    yield s
    s.close()


@pytest.fixture
def cfg(sim, tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "STATE_DIR", tmp_path / "state")
    c = config_mod.load(config_mod.BUNDLED_CONFIG)
    c.console.host = "127.0.0.1"
    c.console.ftp_port, c.console.binloader_port = sim.ftp_port, sim.binloader_port
    c.console.ps4debug_port, c.console.klog_port = sim.ps4debug_port, sim.klog_port
    c.console.timeout = 3.0
    c.gsc.chunk_kb = 256
    return c


def gi(cfg, tmp_path, cancel=None):
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    return GscInjector(cfg, cfg.games["bo2"], inj._dbg, inj.history, cancel)


def noop(_p, _m):
    pass


# ----------------------------------------------------------------- format --
def test_t6_header_parse():
    info = gsc.parse(build_t6())
    assert info.ok and info.endian == "little" and info.header.exports_count == 3
    big = gsc.parse(build_t6(endian="big"))
    assert big.ok and big.endian == "big"
    assert not gsc.parse(b"\x80GSC\r\n\x00\x06" + b"\xff" * 56).ok
    assert not gsc.parse(b"hello").ok
    assert gsc.looks_like_source(b"init()\n{\n    level thread foo();\n}\n")
    assert not gsc.looks_like_source(build_t6())


# ------------------------------------------------------------------ locate --
def test_find_db_function_decodes_signature(cfg, tmp_path, sim):
    """Unit test for the SPOMEN-derived DB_FindXAssetHeader signature scan
    (GscInjector._find_db_function): place the exact byte pattern (mov
    edi,49 / call rel32 / mov rax,[rax+0x10]) in the sim's real eboot.bin
    backing memory and confirm the computed target address matches the
    rel32 encoded in it - this is pure decode logic, no RPC involved."""
    sig_addr = 0x500000 + 0x1000
    rel = 0x1234
    blob = b"\xBF\x31\x00\x00\x00" + b"\x90" * 10 + b"\xE8" + struct.pack("<i", rel) + b"\x90" * 5 + b"\x48\x8B\x40\x10"
    assert sim.mem.write(sig_addr, blob)
    expected = (sig_addr + 15) + 5 + rel
    g = gi(cfg, tmp_path)
    with g._dbg() as d:
        maps = d.process_maps(sim.game_pid)
        found = g._find_db_function(d, sim.game_pid, maps)
    assert found == expected, f"{found:#x} != {expected:#x}"


def test_locate_uses_db_lookup_when_available(cfg, tmp_path, sim):
    """End-to-end (within what the simulated console can honestly
    exercise): with the signature present and a matching record
    registered in the sim's fake asset database, locate() must resolve
    the asset via the fast DB_FindXAssetHeader RPC path - not fall
    through to the memory scan - and the result must still pass this
    project's own independent validation (real T6 magic + consistent
    length), never trusted from the RPC call alone."""
    target = cfg.gsc.target_script
    sig_addr = 0x500000 + 0x1000
    rel = 0x1234
    blob = b"\xBF\x31\x00\x00\x00" + b"\x90" * 10 + b"\xE8" + struct.pack("<i", rel) + b"\x90" * 5 + b"\x48\x8B\x40\x10"
    assert sim.mem.write(sig_addr, blob)

    # A fresh, independent asset record + buffer (NOT the sim's built-in
    # ASSET_ADDR one), so this only passes if the DB lookup path - not
    # the ordinary scan, which would also find the built-in one - is what
    # actually produced the result.
    record_addr = 0x200000000 + 0x380000
    buf_addr = 0x300000000 + 0x180000
    script = build_t6(seed=41)
    assert sim.mem.write(buf_addr, script)
    assert sim.mem.write(record_addr, struct.pack("<QIIQ", 0, len(script), 0, buf_addr))
    sim.db_records[target.encode() + b"\0"] = record_addr

    g = gi(cfg, tmp_path)
    with g._dbg() as d:
        pid = g._game(d).pid
        a = g.locate(d, pid, target, noop)
    assert a.address == record_addr
    assert a.buffer == buf_addr
    assert a.length == len(script)
    assert any("DB_FindXAssetHeader" in n for n in a.notes), a.notes


def test_inject_succeeds_for_db_lookup_asset_with_no_real_name_pointer(cfg, tmp_path, sim):
    """Regression test for "asset did not validate after patching:
    original pointer restored" when the asset was actually located via
    the DB_FindXAssetHeader RPC path. That path trusts the ENGINE's own
    lookup for identity (exactly like SPOMEN does) and never confirms a
    literal, independently-readable name pointer at offset 0 of the
    record - only the buffer pointer (+16) and size (+8) are ever
    established as real. The old code's post-patch check called the
    full validate_at(), which re-demands a valid name pointer regardless
    of how the asset was found - for a record whose offset-0 field is
    NOT a real pointer (plausible: T6/arc engines resolve assets by hash,
    per gsc-tool's own engine docs, not by a literal name string pointer
    sitting in this record), that check would fail even though the patch
    itself was completely correct, rolling back a successful injection
    and reporting exactly the observed failure.

    This builds such a record (offset 0 = 0xDEADBEEF, NOT a readable
    pointer - deliberately not NULL, so a bug that merely special-cased
    NULL wouldn't be caught either) and confirms inject() now succeeds.
    """
    target = cfg.gsc.target_script
    sig_addr = 0x500000 + 0x1000
    rel = 0x1234
    blob = b"\xBF\x31\x00\x00\x00" + b"\x90" * 10 + b"\xE8" + struct.pack("<i", rel) + b"\x90" * 5 + b"\x48\x8B\x40\x10"
    assert sim.mem.write(sig_addr, blob)

    record_addr = 0x200000000 + 0x390000
    buf_addr = 0x300000000 + 0x190000
    stock = build_t6(seed=42)
    assert sim.mem.write(buf_addr, stock)
    assert sim.mem.write(record_addr, struct.pack("<QIIQ", 0xDEADBEEF, len(stock), 0, buf_addr))
    sim.db_records[target.encode() + b"\0"] = record_addr

    g = gi(cfg, tmp_path)
    mine = build_t6(body_len=0x500, seed=43)
    msg = g.inject(mine, "menu.gsc", noop)
    assert "VERIFIED" in msg, msg
    raw = sim.mem.read(record_addr, 32)
    new_buf = struct.unpack_from("<Q", raw, 16)[0]
    new_size = struct.unpack_from("<I", raw, 8)[0]
    assert new_size == len(mine)
    assert sim.mem.read(new_buf, len(mine)) == mine


def test_locate_falls_back_to_scan_when_db_lookup_unavailable(cfg, tmp_path, sim):
    """With no signature present anywhere (the ordinary case for every
    other test in this file, run with use_db_lookup now defaulting True),
    locate() must fall back to the existing scan and behave exactly as
    before - this is the same assertion as
    test_locate_finds_real_asset_and_skips_decoys, re-run explicitly
    against the new default to prove the new fast path never breaks the
    existing one when it can't engage."""
    assert cfg.gsc.use_db_lookup is True
    g = gi(cfg, tmp_path)
    inj = Injector(cfg, cfg.games["bo2"])
    with inj._dbg() as d:
        a = g.locate(d, sim.game_pid, cfg.gsc.target_script, noop)
    assert a.address == ASSET_ADDR
    assert a.buffer == ORIG_BUF and a.length == len(sim.orig_script)


def test_locate_finds_real_asset_and_skips_decoys(cfg, tmp_path, sim):
    g = gi(cfg, tmp_path)
    inj = Injector(cfg, cfg.games["bo2"])
    with inj._dbg() as d:
        a = g.locate(d, sim.game_pid, cfg.gsc.target_script, noop)
    assert a.address == ASSET_ADDR
    assert (a.name_off, a.len_off, a.buf_off) == (0, 8, 16)
    assert a.buffer == ORIG_BUF and a.length == len(sim.orig_script)
    assert a.header.endian == "little"


def test_locate_auto_detects_nonzero_name_offset(cfg, tmp_path, sim):
    """Regression test for the reported "Found the name ... but no
    pointer to it validated as a script asset" failure with a raised
    max_region_mb that still didn't help: that symptom is consistent with
    the real struct's name pointer NOT being at offset 0, which the code
    used to assume unconditionally (name_offset defaulted to 0, not -1,
    contradicting config.toml's own "-1 = detect automatically" comment -
    buffer_offset/len_offset were already auto-searched, name_offset
    never was). Build a struct here with the name pointer at +8 instead
    of +0, and confirm the new default (name_offset=-1, auto) finds it
    without being told the offset in advance - proving the fix without
    assuming any specific real PS4 offset."""
    assert cfg.gsc.name_offset == -1, "the project default must be auto-detect, not a hardcoded 0"
    # Neutralize the sim's own built-in (offset-0) struct so pass 2 can't
    # early-stop on it instead of the one this test actually checks.
    assert sim.mem.write(ASSET_ADDR, struct.pack("<Q", 0xDEADBEEFDEADBEEF))

    alt_struct_addr = 0x200000000 + 0x340000  # elsewhere in the same 4 MB heap region
    alt_buf_addr = 0x300000000 + 0x140000     # elsewhere in the same 4 MB zone region
    script = build_t6(seed=21)
    assert sim.mem.write(alt_buf_addr, script)
    # Fields spread out and separated by non-zero, non-pointer-looking
    # filler (0xCC repeated - not a valid address, not a plausible
    # length) so no OTHER offset within the struct can coincidentally
    # also look like a valid header: name ptr at +24, buffer ptr at +40,
    # length at +48 - a layout the project has never assumed anywhere.
    blob = bytearray(b"\xCC" * 64)
    struct.pack_into("<Q", blob, 24, NAME_ADDR)
    struct.pack_into("<Q", blob, 40, alt_buf_addr)
    struct.pack_into("<I", blob, 48, len(script))
    assert sim.mem.write(alt_struct_addr, bytes(blob))

    g = gi(cfg, tmp_path)
    with g._dbg() as d:
        a = g.locate(d, sim.game_pid, cfg.gsc.target_script, noop)
    # A brute-force windowed search over a struct whose real name_offset
    # isn't 0 can legitimately resolve to more than one internally
    # consistent (struct_addr, name_off) labeling of the SAME underlying
    # bytes (e.g. base+24/name_off=0 reads identically to base+0/
    # name_off=24 here) - both describe the same real buffer/length, so
    # that's what must be correct, not one specific offset label.
    assert a.name_off != 0 or a.address != alt_struct_addr, \
        "must not have simply fallen back to assuming name_off=0 at the original base"
    assert a.buffer == alt_buf_addr, "must resolve to the real buffer address regardless of labeling"
    assert a.length == len(script), "must resolve to the real length regardless of labeling"
    assert a.header.ok


def test_locate_finds_asset_with_no_name_string_pointer_anywhere(cfg, tmp_path, sim):
    """Regression test for the exact reported, still-unresolved failure:
    "Found the name ... but no pointer to it validated as a script
    asset", unaffected by raising max_region_mb. This models the likely
    real cause - T6/arc-family engines (per xensik/gsc-tool's own engine
    documentation) resolve assets by HASH, not by a literal pointer to a
    name string sitting in some wrapper struct, so the name Pass 1 finds
    may genuinely be only the DATA embedded in the loaded script's own
    buffer (this project's own gsc.py header format already documents
    this field), with no separate pointer to it anywhere to find,
    however exhaustively name_offset/buffer_offset/len_offset are
    brute-forced.

    Set up: the sim's own built-in NAME_ADDR/ASSET_ADDR wrapper is
    neutralized (so the OLD pointer-to-name-string search truly finds
    nothing, not just "finds it late"). A fresh T6 buffer embeds the
    target name as its own string-pool entry 0 (exactly how build_t6()
    already encodes every script it builds - name field 0, matching this
    project's real GscHeader.name parsing) with NO literal pointer to
    that name anywhere. A separate wrapper struct holds a pointer to the
    BUFFER itself (not the name) plus a length field - the one kind of
    pointer the engine must actually have, to run the script at all.
    locate() must still resolve it, via the new direct magic-scan
    fallback, not the name-pointer scan (which has nothing to find)."""
    assert sim.mem.write(ASSET_ADDR, struct.pack("<Q", 0xDEADBEEFDEADBEEF))
    assert sim.mem.write(NAME_ADDR, b"\xCC" * 8)  # the decoys must not resolve to it either

    target = cfg.gsc.target_script
    buf_addr = 0x300000000 + 0x150000  # fresh zone offset, clear of ORIG_BUF
    script = bytearray(build_t6(body_len=0x900, seed=55))
    name_bytes = target.encode() + b"\0"
    assert script[0x40] not in (0,)  # build_t6's body is non-zero filler, not already NUL-prefixed
    script[0x40:0x40 + len(name_bytes)] = name_bytes  # string-pool entry 0, per GscHeader.name == 0
    assert sim.mem.write(buf_addr, bytes(script))

    wrapper_addr = 0x200000000 + 0x350000
    blob = bytearray(b"\xCC" * 64)
    struct.pack_into("<Q", blob, 32, buf_addr)   # the one pointer that must exist: to the buffer
    struct.pack_into("<I", blob, 16, len(script))  # length, well clear of the buffer-pointer span
    assert sim.mem.write(wrapper_addr, bytes(blob))

    g = gi(cfg, tmp_path)
    with g._dbg() as d:
        a = g.locate(d, sim.game_pid, target, noop)
    assert a.buffer == buf_addr
    assert a.length == len(script)
    assert any("magic scan" in n for n in a.notes), a.notes


def test_locate_not_in_memory(cfg, tmp_path, sim):
    cfg.gsc.target_script = "maps/mp/does_not_exist.gsc"
    with pytest.raises(GscInjectError, match="not found in game memory"):
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)


def test_locate_not_found_message_says_budget_was_not_the_cause(cfg, tmp_path, sim):
    """Regression test for the reported case where the scan reached
    114/114 MB (100% of eligible memory) well under the default 4096 MB
    [gsc] max_scan_mb budget, yet the old message always said "Raise
    [gsc] max_scan_mb if it was hit" regardless. That advice is wrong
    whenever the scan actually covered everything eligible - raising the
    budget changes nothing in that case. The message must say so plainly,
    not repeat generic advice that evidence already rules out."""
    cfg.gsc.target_script = "maps/mp/does_not_exist.gsc"
    with pytest.raises(GscInjectError) as exc:
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)
    msg = str(exc.value)
    assert "would not change anything" in msg, msg
    assert "stopped at the [gsc] max_scan_mb budget" not in msg, msg


def test_locate_not_found_message_says_budget_was_hit(cfg, tmp_path, sim):
    """Opposite case: when the eligible memory genuinely exceeds the
    configured budget, the scan stops early and raising the budget IS
    the right advice - the message must say that instead."""
    cfg.gsc.target_script = "maps/mp/does_not_exist.gsc"
    cfg.gsc.max_scan_mb = 0.001  # force region_bytes > budget
    with pytest.raises(GscInjectError) as exc:
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)
    msg = str(exc.value)
    assert "stopped at the [gsc] max_scan_mb budget" in msg, msg
    assert "raising it may help" in msg, msg


def test_locate_not_found_but_present_in_excluded_region(cfg, tmp_path, sim):
    """When the asset name is genuinely absent from the normal scan but
    DOES exist in memory excluded by [gsc] scan_exec=false (sim's
    eboot.bin region is readable+executable, prot=5, and excluded by
    default), the error must report this as a TESTED fact, not a guess -
    this is the "test whether the skipped regions contain the target"
    requirement, not just reporting byte counts and leaving it to the
    user to guess."""
    target = "maps/mp/does_not_exist.gsc"
    cfg.gsc.target_script = target
    # The simulated console reports a 32 MB map span for eboot.bin but
    # only backs the first 64 KB of it with real readable bytes (see
    # sim_console.py) - a chunk read has to fit entirely inside that to
    # succeed, so shrink chunk_kb (only affects how this probe reads,
    # not what the primary scan excludes) to actually reach the needle.
    cfg.gsc.chunk_kb = 32
    needle = target.encode() + b"\0"
    assert sim.mem.write(0x400000 + 0x100, needle), "writing into the sim's eboot.bin region must succeed"
    with pytest.raises(GscInjectError) as exc:
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)
    msg = str(exc.value)
    assert "WAS found inside that excluded memory" in msg, msg
    assert "enable [gsc] scan_exec" in msg, msg


def test_locate_not_found_anywhere_says_so_after_probing_excluded(cfg, tmp_path, sim):
    """Companion case: the asset name isn't in the excluded regions
    either (the common case) - the message must say that was actually
    checked, not just assumed."""
    cfg.gsc.target_script = "maps/mp/does_not_exist.gsc"
    with pytest.raises(GscInjectError) as exc:
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)
    msg = str(exc.value)
    assert "was NOT found in that excluded memory either" in msg, msg


@pytest.mark.parametrize("field,value", [
    ("max_region_mb", 0), ("max_region_mb", -5), ("max_scan_mb", 0), ("max_scan_mb", -1), ("chunk_kb", 0),
])
def test_invalid_scan_settings_rejected_before_scanning(cfg, tmp_path, sim, field, value):
    """A zero/negative [gsc] scan-tuning value must fail fast with a
    specific reason - not silently exclude every region (max_region_mb<=0
    would make _regions()/_excluded_regions() treat all memory as
    "oversized") or behave strangely (max_scan_mb<=0)."""
    setattr(cfg.gsc, field, value)
    with pytest.raises(GscInjectError, match="Invalid GSC scan setting"):
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)


def test_effective_scan_settings_reported_in_progress(cfg, tmp_path, sim):
    """The scan must state which settings (and which profile) it actually
    used, not leave that to be inferred."""
    msgs = []
    gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", lambda pct, m: msgs.append(m))
    joined = "\n".join(msgs)
    assert "Profile 'Call of Duty: Black Ops II'" in joined, joined
    assert f"max_scan_mb={cfg.gsc.max_scan_mb:,.0f}" in joined, joined
    assert f"max_region_mb={cfg.gsc.max_region_mb:,.0f}" in joined, joined
    assert f"scan_exec={cfg.gsc.scan_exec}" in joined, joined


def test_scan_exec_on_finds_asset_in_executable_region(cfg, tmp_path, sim):
    """With [gsc] scan_exec on, the PRIMARY scan (not just the diagnostic
    probe) must include also-executable regions directly."""
    target = "maps/mp/does_not_exist.gsc"
    cfg.gsc.target_script = target
    cfg.gsc.chunk_kb = 32  # see test_locate_not_found_but_present_in_excluded_region for why
    cfg.gsc.scan_exec = True
    needle = target.encode() + b"\0"
    assert sim.mem.write(0x400000 + 0x100, needle)
    msgs = []
    with pytest.raises(GscInjectError):
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", lambda pct, m: msgs.append(m))
    # It's still "not found" overall (no valid ScriptParseTree struct backs
    # this raw needle write), but the NAME must now be found by the
    # primary pass, not the excluded-region probe - proving scan_exec=True
    # actually widens what _regions() includes.
    assert any("Name found at" in m for m in msgs), msgs
    assert "Pass 1b" not in "\n".join(msgs), "scan_exec=True must not need the excluded-region probe at all"


def test_max_region_mb_filtering_excludes_oversized_regions(cfg, tmp_path, sim):
    """A region bigger than [gsc] max_region_mb must be excluded from the
    primary scan, and included once the setting is raised past its size.
    scan_exec is turned on here so eboot.bin's exclusion is isolated to
    the size cap alone, not conflated with the executable-region filter."""
    cfg.gsc.scan_exec = True
    inj = Injector(cfg, cfg.games["bo2"])
    g = GscInjector(cfg, cfg.games["bo2"], inj._dbg, History(tmp_path / "h.jsonl"))
    with g._dbg() as d:
        maps = d.process_maps(g._game(d).pid)

    cfg.gsc.max_region_mb = 16  # smaller than eboot.bin's reported 32 MB span
    assert not any(r.size > 16 * 1024 * 1024 for r in g._regions(maps)) and \
        any(m.size > 16 * 1024 * 1024 for m in maps), "eboot.bin's 32 MB span must exist but be excluded"

    cfg.gsc.max_region_mb = 64  # now bigger than that same 32 MB span
    assert any(r.size > 16 * 1024 * 1024 for r in g._regions(maps)), \
        "raising max_region_mb past a region's size must include it"


def test_bad_configured_address_rejected(cfg, tmp_path, sim):
    cfg.gsc.asset_address = ASSET_ADDR + 8
    with pytest.raises(GscInjectError, match="does not hold a valid"):
        gi(cfg, tmp_path).inject(build_t6(seed=9), "x.gsc", noop)


# ------------------------------------------------------------------ inject --
def test_inject_verify_reinject_restore(cfg, tmp_path, sim):
    g = gi(cfg, tmp_path)
    mine = build_t6(body_len=0x900, seed=7)
    msg = g.inject(mine, "menu.gsc", noop)
    assert "VERIFIED" in msg
    length, ptr = sim.asset_state()
    assert length == len(mine) and ptr != ORIG_BUF
    assert sim.mem.read(ptr, len(mine)) == mine
    assert any("GSC injected" in n for n in sim.notifications)

    # inject again: original must still be what restore puts back
    mine2 = build_t6(body_len=0xA00, seed=8)
    g.inject(mine2, "menu2.gsc", noop)
    assert sim.asset_state()[0] == len(mine2)

    g.restore(noop)
    assert sim.asset_state() == (len(sim.orig_script), ORIG_BUF)
    assert "Nothing to restore" in g.restore(noop)


def test_endian_mismatch_blocked(cfg, tmp_path, sim):
    with pytest.raises(GscInjectError, match="byte-order mismatch"):
        gi(cfg, tmp_path).inject(build_t6(endian="big", seed=3), "ps3.gsc", noop)
    assert sim.asset_state() == (len(sim.orig_script), ORIG_BUF)  # untouched


def test_invalid_script_blocked(cfg, tmp_path, sim):
    with pytest.raises(GscInjectError, match="validation"):
        gi(cfg, tmp_path).inject(b"\x80GSC\r\n\x00\x06" + b"\xff" * 100, "bad.gsc", noop)


def test_game_not_running(cfg, tmp_path, sim):
    sim.set_running(False)
    with pytest.raises(GscInjectError, match="not running"):
        gi(cfg, tmp_path).inject(build_t6(), "x.gsc", noop)


def test_restore_after_game_restart_clears_stale(cfg, tmp_path, sim):
    g = gi(cfg, tmp_path)
    g.inject(build_t6(seed=5), "m.gsc", noop)
    sim.restart_game()
    assert "earlier game session" in g.restore(noop)


def test_cancel(cfg, tmp_path, sim):
    ev = threading.Event()
    ev.set()
    with pytest.raises(GscInjectError, match="cancelled"):
        gi(cfg, tmp_path, ev).inject(build_t6(), "x.gsc", noop)


def test_dump_original(cfg, tmp_path, sim):
    out = tmp_path / "orig.gscbin"
    gi(cfg, tmp_path).dump_original(out, noop)
    assert out.read_bytes() == sim.orig_script


# ---------------------------------------------------------------- compiler --
def test_compile_with_external_tool(tmp_path):
    tool = tmp_path / "fake-gsc-tool"
    tool.write_text(f"""#!{sys.executable}
import sys, pathlib
sys.path.insert(0, {str(Path(__file__).parent)!r}); sys.path.insert(0, {str(Path(__file__).parent.parent)!r})
from sim_console import build_t6
src = pathlib.Path(sys.argv[-1])
if "syntax error" in src.read_text():
    print("error: bad syntax", file=sys.stderr); sys.exit(1)
out = pathlib.Path("compiled/t6"); out.mkdir(parents=True)
(out / (src.stem + ".gscbin")).write_bytes(build_t6(seed=4))
""")
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    src = tmp_path / "menu.gsc"
    src.write_text("init()\n{\n    level thread onPlayerConnect();\n}\n")
    r = compile_source(src, str(tool), ["-m", "comp", "-g", "t6", "-s", "pc", "{input}"])
    assert gsc.parse(r.data).ok and r.output_name == "menu.gscbin"
    src.write_text("syntax error")
    with pytest.raises(CompileError, match="bad syntax"):
        compile_source(src, str(tool), ["{input}"])
    with pytest.raises(CompileError, match="not found"):
        compile_source(src, "definitely-not-installed-gsc-tool", ["{input}"])
