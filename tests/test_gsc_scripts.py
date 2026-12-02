"""Tests for the multi-file GSC manager, compatibility reports, the
execution beacon, and the DeadOps file-drop loader.

IMPORTANT: everything here runs against `sim_console.SimConsole`, the same
simulated-filesystem/simulated-ps4debug test double used by test_gsc.py and
test_injector.py (see tests/sim_console.py's own module docstring: "NOT a
real console"). These tests prove the injector's own logic - file
inspection, report construction, FTP upload + read-back, log-line parsing,
timeout handling - behaves correctly against a known, hand-built fixture.
They do NOT exercise ps4debug-NG, GoldHEN, or DeadOps on real hardware, and
they must never be read as evidence that GSC scripts actually execute on a
real PS4. No such hardware verification has been performed for this
feature; see README.md's GSC injector section for the explicit limitation.
"""
from __future__ import annotations

import re
import struct
from pathlib import Path

import pytest

from bo2inject import config as config_mod
from bo2inject.compat import Status
from bo2inject.formats import gsc
from bo2inject.gsc_inject import GscInjector
from bo2inject.gsc_loaders import DeadOpsError, DeadOpsTransfer
from bo2inject.gsc_scripts import (
    Kind, ScriptCollection, analyze, find_beacon_nonce, inspect_file, make_beacon, splice_beacon,
)
from bo2inject.history import History
from bo2inject.injector import Injector
from sim_console import SimConsole, build_t6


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
    c.deadops.poll_seconds = 3.0
    c.deadops.poll_interval = 0.2
    return c


def noop(_p, _m):
    pass


# ----------------------------------------------------------- file manager --
def test_inspect_compiled_source_and_invalid(tmp_path):
    good = tmp_path / "menu.gscbin"
    good.write_bytes(build_t6(seed=2))
    src = tmp_path / "menu.gsc"
    src.write_text('init()\n{\n\tlevel thread onPlayerConnect();\n}\n')
    bad = tmp_path / "junk.bin"
    bad.write_bytes(b"\x00\x01\x02not a script")

    gf_good = inspect_file(good)
    assert gf_good.kind == Kind.COMPILED and gf_good.is_usable
    assert len(gf_good.sha256) == 64
    assert gf_good.size == good.stat().st_size
    assert "little-endian" in gf_good.format_label()

    gf_src = inspect_file(src)
    assert gf_src.kind == Kind.SOURCE and gf_src.is_usable
    assert "onPlayerConnect" in gf_src.source_preview

    gf_bad = inspect_file(bad)
    assert gf_bad.kind == Kind.INVALID and not gf_bad.is_usable
    assert gf_bad.error


def test_inspect_corrupt_compiled_is_invalid(tmp_path):
    p = tmp_path / "broken.gscbin"
    p.write_bytes(b"\x80GSC\r\n\x00\x06" + b"\xff" * 80)
    gf = inspect_file(p)
    assert gf.kind == Kind.INVALID
    assert gf.error


def test_script_collection_multi_select(tmp_path):
    coll = ScriptCollection()
    paths = []
    for i in range(3):
        p = tmp_path / f"m{i}.gscbin"
        p.write_bytes(build_t6(seed=i + 1))
        paths.append(p)
        coll.add(p)
    assert len(coll) == 3
    names = {gf.name for gf in coll.all()}
    assert names == {"m0.gscbin", "m1.gscbin", "m2.gscbin"}

    coll.remove(paths[0])
    assert len(coll) == 2
    assert coll.get(paths[0]) is None
    assert coll.get(paths[1]) is not None

    # re-adding the same path updates it in place rather than duplicating
    paths[1].write_bytes(build_t6(seed=99))
    coll.add(paths[1])
    assert len(coll) == 2


def test_script_collection_update_registers_compiled_bytes_without_disk_reread(tmp_path):
    """Regression test for the root cause of the GSC tab's 'Verify
    execution'/'Inject GSC' buttons not enabling after a compile: the
    source .gsc file on disk is never overwritten by compiling it, so
    re-reading it (add()/inspect_file()) after a compile just sees the
    same uncompiled source text again - it would never report
    Kind.COMPILED no matter how successful the compile was. update() must
    register the actual compiled bytes under that path instead, without
    touching disk at all."""
    coll = ScriptCollection()
    src = tmp_path / "menu.gsc"
    src.write_text("init() {\n\tlevel thread foo();\n}\n")

    gf = coll.add(src)
    assert gf.kind == Kind.SOURCE

    compiled_bytes = build_t6(seed=42)
    gf2 = coll.update(src, compiled_bytes)
    assert gf2.kind == Kind.COMPILED
    assert gf2.data == compiled_bytes
    assert gf2.is_usable

    # the collection itself must reflect the update, not just the return value
    assert coll.get(src).kind == Kind.COMPILED
    assert coll.get(src).data == compiled_bytes

    # the source file on disk is genuinely untouched - proving add() alone
    # could never have produced this result for this path
    assert "init()" in src.read_text()


# ---------------------------------------------------------------- analyze --
def test_analyze_compiled_little_endian_ready(tmp_path):
    p = tmp_path / "_clientids.gsc"
    p.write_bytes(build_t6(seed=3))
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", title_id="CUSA57548", game_version="01.11",
               game_endian="little", goldhen_ok=True, ps4debug_ok=True)
    assert r.verdict == "COMPATIBLE", r.summary()
    assert any(c.name == "Entry point" and c.status is Status.PASS for c in r.checks)


def test_analyze_target_asset_matches_selected_file(tmp_path):
    p = tmp_path / "_clientids.gsc"
    p.write_bytes(build_t6(seed=30))
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", goldhen_ok=True, ps4debug_ok=True,
               target_script="maps/mp/gametypes/_clientids.gsc")
    assert not r.blocked
    assert any(c.name == "Target asset" and c.status is Status.PASS for c in r.checks)


def test_analyze_target_asset_mismatch_warns_not_blocks(tmp_path):
    """Regression test for the reported '<target> not found in game
    memory' failure where the game WAS confirmed running: the configured
    Replace-asset value ('maps/mp/gamemaps/ps_clientids.gsc') didn't
    correspond to the selected/compiled file at all. This must be
    reported as an advisory WARN (not a hard FAIL/block - the field is
    legitimately independent of the file name) so the user can catch a
    stale/mistyped target before injecting, instead of only learning
    about it from a live memory-scan failure."""
    p = tmp_path / "_clientids.gsc"
    p.write_bytes(build_t6(seed=31))
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", goldhen_ok=True, ps4debug_ok=True,
               target_script="maps/mp/gamemaps/ps_clientids.gsc")
    assert not r.blocked, "a mismatched target must not hard-block Inject GSC"
    check = next(c for c in r.checks if c.name == "Target asset")
    assert check.status is Status.WARN
    assert "ps_clientids.gsc" in check.detail and "_clientids.gsc" in check.detail


def test_analyze_no_target_asset_check_without_a_configured_target(tmp_path):
    p = tmp_path / "_clientids.gsc"
    p.write_bytes(build_t6(seed=32))
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", goldhen_ok=True, ps4debug_ok=True)
    assert not any(c.name == "Target asset" for c in r.checks)


def test_analyze_big_endian_blocked(tmp_path):
    p = tmp_path / "menu.gscbin"
    p.write_bytes(build_t6(endian="big", seed=4))
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", goldhen_ok=True, ps4debug_ok=True)
    assert r.blocked
    assert any("big-endian" in c.detail for c in r.checks if c.status is Status.FAIL)


def test_analyze_endian_mismatch_vs_live_game(tmp_path):
    p = tmp_path / "menu.gscbin"
    p.write_bytes(build_t6(endian="little", seed=5))
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", game_endian="big")
    assert r.blocked


def test_analyze_source_needs_compiling(tmp_path):
    p = tmp_path / "menu.gsc"
    p.write_text("init() {\n\tlevel thread foo();\n}\n")
    gf = inspect_file(p)
    r = analyze(gf, "ps4debug_patch", goldhen_ok=True, ps4debug_ok=True)
    assert not r.blocked  # source isn't a hard failure...
    assert any(c.name == "Method" and c.status is Status.WARN for c in r.checks)  # ...but flagged


def test_analyze_invalid_blocked(tmp_path):
    p = tmp_path / "junk.gscbin"
    p.write_bytes(b"\x80GSC\r\n\x00\x06" + b"\xff" * 80)
    gf = inspect_file(p)
    assert analyze(gf, "ps4debug_patch").blocked


def test_analyze_deadops_dependency_states(tmp_path):
    p = tmp_path / "_clientids.gsc"
    p.write_bytes(build_t6(seed=6))
    gf = inspect_file(p)
    r_yes = analyze(gf, "deadops_sprx", deadops_ok=True, goldhen_ok=True)
    r_no = analyze(gf, "deadops_sprx", deadops_ok=False, goldhen_ok=True)
    r_unknown = analyze(gf, "deadops_sprx", deadops_ok=None, goldhen_ok=True)
    assert not r_yes.blocked
    assert not r_no.blocked  # advisory, not a hard block - user may install it before injecting
    assert any("install" in c.detail for c in r_no.checks if c.name == "Dependency: DeadOps plugin")
    assert any(c.status is Status.UNKNOWN for c in r_unknown.checks if c.name == "Dependency: DeadOps plugin")
    # DeadOps compatibility with this exact firmware/game is never claimed
    assert any(c.status is Status.UNKNOWN and "does not document" in c.detail for c in r_yes.checks)


# ----------------------------------------------------------------- beacon --
def test_beacon_nonce_unique_and_splice():
    b1, b2 = make_beacon(), make_beacon()
    assert b1.nonce != b2.nonce
    assert len(b1.nonce) == 16

    src = "init()\n{\n\tlevel thread foo();\n}\n"
    spliced = splice_beacon(src, b1)
    assert "foo()" in spliced
    assert b1.nonce in spliced
    assert "BO2IX" in spliced


def test_splice_beacon_missing_function_raises():
    with pytest.raises(ValueError, match="could not find"):
        splice_beacon("somethingElse() {}\n", make_beacon(), function="init")


def test_find_beacon_nonce_in_blob():
    b = make_beacon()
    joined = f"BO2IX1700000000_{b.nonce}".encode()
    blob = b"garbage before " + joined + b" garbage after"
    assert find_beacon_nonce(blob) == b.nonce
    assert find_beacon_nonce(b"no beacon here") is None
    # a different nonce must not match
    other = make_beacon()
    assert find_beacon_nonce(f"BO2IX123_{other.nonce}".encode()) != b.nonce


def test_beacon_verification_against_simulated_memory(cfg, tmp_path, sim):
    """The scan/match logic is exercised against the simulated process
    memory model already used by test_gsc.py. This proves the scanning and
    nonce-matching code works; it is not a real-hardware execution test."""
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    gi = GscInjector(cfg, cfg.games["bo2"], inj._dbg, inj.history)
    beacon = make_beacon()

    found, msg = gi.verify_beacon(beacon.nonce, noop)
    assert not found and "not observed" in msg

    # plant the joined marker in the simulated heap, as if the VM had run it
    joined = f"BO2IX1700000000_{beacon.nonce}".encode() + b"\0"
    heap = next(r for r in sim.mem.regions if r[0] == "heap")
    heap[2][100:100 + len(joined)] = joined

    found, msg = gi.verify_beacon(beacon.nonce, noop)
    assert found and "VERIFIED" in msg


# ------------------------------------------------------------- DeadOps I/O --
def test_deadops_folder_absent_by_default(cfg, tmp_path, sim):
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    d = DeadOpsTransfer(cfg, inj._ftp)
    assert d.folder_present() is False


def test_deadops_folder_present_when_installed(cfg, tmp_path, sim):
    (sim.root / "data/DeadOps/t6_mp").mkdir(parents=True)
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    d = DeadOpsTransfer(cfg, inj._ftp)
    assert d.folder_present() is True


def test_deadops_transfer_requires_folder(cfg, tmp_path, sim):
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    d = DeadOpsTransfer(cfg, inj._ftp)
    p = tmp_path / "_clientids.gsc"
    data = build_t6(seed=7)
    p.write_bytes(data)
    with pytest.raises(DeadOpsError, match="does not exist"):
        d.transfer(p, data, noop)


def test_deadops_transfer_verified_by_log(cfg, tmp_path, sim):
    (sim.root / "data/DeadOps/t6_mp").mkdir(parents=True)
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    d = DeadOpsTransfer(cfg, inj._ftp)
    p = tmp_path / "_clientids.gsc"
    data = build_t6(seed=8)
    p.write_bytes(data)

    import threading
    def write_log_soon():
        import time
        time.sleep(0.5)
        (sim.root / "data/DeadOps/log.txt").write_text(
            f"[T6] loaded _clientids.gsc from t6_mp (8 bytes)\n[T6] loaded {p.name} from t6_mp ({len(data)} bytes)\n")
    threading.Thread(target=write_log_soon, daemon=True).start()

    result = d.transfer(p, data, noop)
    assert result.verified, result.detail
    assert result.sha256 == __import__("hashlib").sha256(data).hexdigest()
    uploaded = (sim.root / "data/DeadOps/t6_mp" / p.name).read_bytes()
    assert uploaded == data


def test_deadops_transfer_compile_failure_reported(cfg, tmp_path, sim):
    (sim.root / "data/DeadOps/t6_mp").mkdir(parents=True)
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    d = DeadOpsTransfer(cfg, inj._ftp)
    p = tmp_path / "menu.gsc"
    data = b"init() { broken syntax here"
    p.write_bytes(data)

    import threading
    def write_log_soon():
        import time
        time.sleep(0.3)
        (sim.root / "data/DeadOps/log.txt").write_text(f"[T6] compile FAILED {p.name}: unexpected token\n")
    threading.Thread(target=write_log_soon, daemon=True).start()

    result = d.transfer(p, data, noop)
    assert not result.verified
    assert "compile failure" in result.detail


def test_deadops_transfer_timeout_not_verified(cfg, tmp_path, sim):
    (sim.root / "data/DeadOps/t6_mp").mkdir(parents=True)
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    cfg.deadops.poll_seconds = 1.0
    cfg.deadops.poll_interval = 0.2
    d = DeadOpsTransfer(cfg, inj._ftp)
    p = tmp_path / "menu.gsc"
    data = build_t6(seed=9)
    p.write_bytes(data)

    result = d.transfer(p, data, noop)  # no log ever appears
    assert not result.verified
    assert "not observed" in result.detail
    # the upload itself must still have happened and been verified
    assert (sim.root / "data/DeadOps/t6_mp" / p.name).read_bytes() == data


def test_deadops_transfer_disconnect_reported(cfg, tmp_path, sim):
    (sim.root / "data/DeadOps/t6_mp").mkdir(parents=True)
    inj = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    cfg.deadops.poll_seconds = 5.0
    cfg.deadops.poll_interval = 0.2
    d = DeadOpsTransfer(cfg, inj._ftp)
    p = tmp_path / "menu.gsc"
    data = build_t6(seed=10)
    p.write_bytes(data)

    import threading
    def kill_soon():
        import time
        time.sleep(0.3)
        sim.close()
    threading.Thread(target=kill_soon, daemon=True).start()

    result = d.transfer(p, data, noop)
    assert not result.verified
    assert "lost connection" in result.detail or "not observed" in result.detail
