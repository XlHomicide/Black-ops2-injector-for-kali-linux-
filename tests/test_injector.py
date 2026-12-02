import json
import struct
import time
from pathlib import Path

import pytest

from bo2inject import config as config_mod
from bo2inject.compat import Method, Status, analyze, write_manifest
from bo2inject.formats import binfmt, sfo
from bo2inject.history import History
from bo2inject.injector import InjectError, Injector
from bo2inject.net.goldhen import PluginsIni
from bo2inject.net.ps4debug import PS4Debug, PS4DebugError
from sim_console import TID, SimConsole


def elf(e_type=0xFE18, machine=62, data=1, cls=2, size=256):
    hdr = b"\x7fELF" + bytes([cls, data, 1, 9]) + b"\0" * 8
    hdr += struct.pack("<HH" if data == 1 else ">HH", e_type, machine)
    return hdr.ljust(size, b"\0")


def self_file(inner: bytes):
    hdr = b"\x4f\x15\x3d\x1d" + bytes([0, 1, 1, 0x12]) + struct.pack("<IHHQHHI", 0x101, 0x40, 0, 0, 1, 0x22, 0)
    return hdr + b"\0" * 32 + inner


@pytest.fixture
def sim():
    s = SimConsole()
    yield s
    s.close()


@pytest.fixture
def cfg(sim, tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "STATE_DIR", tmp_path / "state")
    c = config_mod.load(config_mod.BUNDLED_CONFIG)
    c.console.host = "127.0.0.1"
    c.console.ftp_port = sim.ftp_port
    c.console.binloader_port = sim.binloader_port
    c.console.ps4debug_port = sim.ps4debug_port
    c.console.klog_port = sim.klog_port
    c.console.timeout = 3.0
    c.ps4debug.wait_seconds = 5
    return c


def inj(cfg, tmp_path):
    return Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))


# ---------------------------------------------------------------- formats --
def test_format_detection():
    assert binfmt.identify(elf()).kind is binfmt.Kind.PS4_ELF
    assert binfmt.identify(elf()).is_prx
    assert binfmt.identify(self_file(elf())).kind is binfmt.Kind.PS4_SELF
    assert binfmt.identify(b"SCE\0" + b"\0" * 64).kind is binfmt.Kind.PS3_SELF
    assert binfmt.identify(elf(e_type=2, machine=21, data=2)).kind is binfmt.Kind.PS3_ELF
    assert binfmt.identify(b"\x80GSC\r\n\x00\x06rest").kind is binfmt.Kind.GSC_T6
    assert binfmt.identify(b"").kind is binfmt.Kind.INVALID
    assert binfmt.identify(b"PK\x03\x04zip").kind is binfmt.Kind.INVALID
    assert binfmt.identify(elf(machine=40)).kind is binfmt.Kind.OTHER_ELF


def test_sfo_roundtrip():
    d = sfo.parse(sfo.build({"TITLE": "Black Ops II", "APP_VER": "01.11", "PARENTAL_LEVEL": 5}))
    assert d == {"TITLE": "Black Ops II", "APP_VER": "01.11", "PARENTAL_LEVEL": 5}
    assert sfo.normalize_version("1.11") == "01.11"
    with pytest.raises(sfo.SFOError):
        sfo.parse(b"garbage")


def test_plugins_ini_preserves_user_content():
    ini = PluginsIni.parse("; mine\n[default]\n/data/GoldHEN/plugins/a.prx\n\n[CUSA1]\n/x.prx\n")
    assert ini.add_entry("CUSA57548", "/data/GoldHEN/plugins/m.prx")
    assert not ini.add_entry("CUSA57548", "/data/GoldHEN/plugins/m.prx")
    assert ini.add_entry("default", "/b.prx")
    s = ini.sections()
    assert s["default"] == ["/data/GoldHEN/plugins/a.prx", "/b.prx"]
    assert s["CUSA57548"] == ["/data/GoldHEN/plugins/m.prx"]
    assert "; mine" in ini.render()
    assert ini.remove_entry("CUSA57548", "/data/GoldHEN/plugins/m.prx")
    assert PluginsIni.parse(ini.render()).sections()["CUSA57548"] == []


# ----------------------------------------------------------------- compat --
def test_ps3_menu_rejected(cfg, tmp_path):
    p = tmp_path / "menu.sprx"
    p.write_bytes(b"SCE\0" + b"\0" * 100)
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], None)
    assert r.blocked
    assert any("PS3" in c.detail for c in r.checks if c.status is Status.FAIL)


def test_gsc_and_bin_rejected(cfg, tmp_path):
    for name, data in (("m.gsc", b"\x80GSC\r\n\x00\x06" + b"\0" * 50), ("x.bin", b"\x90" * 500)):
        p = tmp_path / name
        p.write_bytes(data)
        assert analyze(p, data, cfg, cfg.games["bo2"], None).blocked


def test_manifest_version_and_tid(cfg, tmp_path, sim):
    st = inj(cfg, tmp_path).probe()
    p = tmp_path / "menu.prx"
    p.write_bytes(elf())
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], st.game, goldhen_ok=True)
    assert not r.blocked and r.needs_override  # no manifest yet
    write_manifest(p, p.read_bytes(), Method.GOLDHEN_PLUGIN, [TID], ["01.11"])
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], st.game, goldhen_ok=True)
    assert r.verdict == "COMPATIBLE", r.summary()
    # wrong version
    m = json.loads((tmp_path / "menu.prx.manifest.json").read_text())
    m["game_versions"] = ["01.10"]
    (tmp_path / "menu.prx.manifest.json").write_text(json.dumps(m))
    assert analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], st.game, goldhen_ok=True).blocked
    # tampered file
    m["game_versions"] = ["01.11"]
    (tmp_path / "menu.prx.manifest.json").write_text(json.dumps(m))
    p.write_bytes(elf(size=300))
    assert analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], st.game, goldhen_ok=True).blocked


def test_exec_elf_not_allowed_as_plugin(cfg, tmp_path):
    p = tmp_path / "x.prx"
    p.write_bytes(elf(e_type=0xFE10))
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], None, method=Method.GOLDHEN_PLUGIN)
    assert r.blocked


# ------------------------------------------------------------------ probe --
def test_probe_detects_goldhen_and_game(cfg, tmp_path, sim):
    st = inj(cfg, tmp_path).probe()
    assert st.reachable and st.goldhen
    assert st.game.title_id == TID
    assert st.game.version == "01.11"
    assert "patch0" in st.game.version_source
    assert st.game.mounted and st.game.running is None  # no ps4debug -> not claimed
    assert not st.ps4debug


def test_probe_game_not_running(cfg, tmp_path, sim):
    sim.set_running(False)
    st = inj(cfg, tmp_path).probe()
    assert st.game.installed and not st.game.mounted
    assert st.game.title_id == TID


def test_probe_unreachable(cfg, tmp_path, sim):
    sim.close()
    st = inj(cfg, tmp_path).probe()
    assert not st.reachable and st.errors


def test_probe_never_connects_to_binloader_port(cfg, tmp_path, sim):
    """Regression test: probe() (run on every Connect/Refresh click and on
    every auto-refresh timer tick) must not open a TCP connection to the
    BinLoader port. BinLoader's protocol is one-shot and unacknowledged
    (see net/goldhen.send_payload's docstring); treating it like an
    ordinary, repeatedly-pollable service can consume or disrupt the one
    exchange the console is waiting for, so that a real
    load_ps4debug()/send_payload() moments later - or the very next poll -
    gets "Connection refused" even though BinLoader is enabled.

    Points the configured binloader_port at a genuinely free port that
    nothing is listening on (modelling BinLoader being momentarily
    unavailable between its one-shot exchanges), and asserts probe() still
    succeeds via FTP alone, with no attempt, error, or key related to the
    binloader port at all.
    """
    import socket as socket_mod
    with socket_mod.socket() as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        free_port = probe_sock.getsockname()[1]
    cfg.console.binloader_port = free_port
    st = inj(cfg, tmp_path).probe()
    assert st.reachable and st.goldhen
    assert "binloader" not in st.open_ports
    assert not any("binloader" in e.lower() or "9090" in e for e in st.errors)
    assert "not probed" in st.goldhen_detail


def test_probe_no_goldhen(tmp_path, monkeypatch):
    s = SimConsole(goldhen=False)
    try:
        monkeypatch.setattr(config_mod, "STATE_DIR", tmp_path)
        c = config_mod.load(config_mod.BUNDLED_CONFIG)
        c.console.host, c.console.ftp_port = "127.0.0.1", s.ftp_port
        c.console.binloader_port, c.console.ps4debug_port, c.console.klog_port = s.binloader_port, s.ps4debug_port, s.klog_port
        st = inj(c, tmp_path).probe()
        assert st.reachable and not st.goldhen
    finally:
        s.close()


# --------------------------------------------------------------- ps4debug --
def test_load_ps4debug_verified(cfg, tmp_path, sim):
    p = tmp_path / "ps4debug.bin"
    p.write_bytes(b"SIMPS4DBG" + b"\0" * 1000)
    v = inj(cfg, tmp_path).load_ps4debug(p)
    assert v == "1.3.4-sim"
    st = inj(cfg, tmp_path).probe()
    assert st.ps4debug and st.game.running and st.game.pid == 77


def test_load_wrong_payload_not_reported_as_success(cfg, tmp_path, sim):
    p = tmp_path / "junk.bin"
    p.write_bytes(b"not ps4debug")
    cfg.ps4debug.wait_seconds = 2
    with pytest.raises(InjectError, match="never answered"):
        inj(cfg, tmp_path).load_ps4debug(p)


def test_ps4debug_disconnect_is_clean_error(sim):
    sim.start_ps4debug()
    d = PS4Debug("127.0.0.1", sim.ps4debug_port, timeout=2)
    d.connect()
    assert d.version()
    sim.stop_ps4debug()
    d._sock.close()  # simulate link drop
    with pytest.raises(PS4DebugError):
        d.process_list()


# ----------------------------------------------------------------- plugin --
def test_plugin_install_restart_verify_uninstall(cfg, tmp_path, sim):
    sim.start_ps4debug()
    i = inj(cfg, tmp_path)
    st = i.probe()
    p = tmp_path / "bo2_menu.prx"
    p.write_bytes(self_file(elf()))
    write_manifest(p, p.read_bytes(), Method.GOLDHEN_PLUGIN, [TID], ["01.11"])
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], st.game, goldhen_ok=True, ps4debug_ok=True)
    assert r.verdict == "COMPATIBLE", r.summary()

    i.install_plugin(p, p.read_bytes(), st.game.title_id, r)
    assert (sim.root / "data/GoldHEN/plugins/bo2_menu.prx").read_bytes() == p.read_bytes()
    ini = (sim.root / "data/GoldHEN/plugins.ini").read_text()
    assert f"[{TID}]" in ini and "game_patch.prx" in ini  # user content preserved
    assert list((sim.root / "data/GoldHEN").glob("plugins.ini.bak-*"))

    ok, msg = i.verify_plugin_loaded("bo2_menu.prx")
    assert not ok and "NOT mapped" in msg  # game not restarted yet: must not claim success

    sim.restart_game()
    ok, msg = i.verify_plugin_loaded("bo2_menu.prx")
    assert ok, msg

    i.uninstall_plugin("bo2_menu.prx", TID, delete_file=True)
    assert "bo2_menu.prx" not in (sim.root / "data/GoldHEN/plugins.ini").read_text()
    assert not (sim.root / "data/GoldHEN/plugins/bo2_menu.prx").exists()
    hist = History(tmp_path / "h.jsonl").load()
    assert [h.action for h in hist][:2] == ["install_plugin", "verify_plugin"]


def test_install_refuses_blocked(cfg, tmp_path, sim):
    p = tmp_path / "ps3.sprx"
    p.write_bytes(b"SCE\0" + b"\0" * 64)
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], None)
    with pytest.raises(InjectError, match="compatibility"):
        inj(cfg, tmp_path).install_plugin(p, p.read_bytes(), TID, r)


# -------------------------------------------------------------------- elf --
def test_elf_injection_verified_by_maps(cfg, tmp_path, sim):
    sim.start_ps4debug()
    i = inj(cfg, tmp_path)
    st = i.probe()
    p = tmp_path / "menu.elf"
    p.write_bytes(elf(e_type=2))
    write_manifest(p, p.read_bytes(), Method.PS4DEBUG_ELF, [TID], ["01.11"])
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], st.game, goldhen_ok=True, ps4debug_ok=True)
    assert r.method is Method.PS4DEBUG_ELF and r.verdict == "COMPATIBLE", r.summary()
    msg = i.inject_elf(p, p.read_bytes(), r)
    assert "VERIFIED" in msg and sim.injected_regions


def test_elf_injection_game_closed(cfg, tmp_path, sim):
    sim.start_ps4debug()
    sim.set_running(False)
    p = tmp_path / "menu.elf"
    p.write_bytes(elf(e_type=2))
    r = analyze(p, p.read_bytes(), cfg, cfg.games["bo2"], None, method=Method.PS4DEBUG_ELF)
    with pytest.raises(InjectError, match="not running"):
        inj(cfg, tmp_path).inject_elf(p, p.read_bytes(), r)


def test_config_roundtrip(tmp_path):
    c = config_mod.load(config_mod.BUNDLED_CONFIG)
    c.console.host = "10.0.0.5"
    out = config_mod.save(c, tmp_path / "c.toml")
    c2 = config_mod.load(out)
    assert c2.console.host == "10.0.0.5"
    assert c2.games["bo2"].title_ids == c.games["bo2"].title_ids


def test_stale_empty_menu_library_in_saved_config_still_resolves_to_bundled(tmp_path):
    """Regression test: a config.toml saved by a version of this app from
    before the library was bundled always wrote an explicit
    menu_library = "" into [paths] (config.save()'s [paths] table always
    writes every field). Loading such a file must not let that stale,
    explicit empty string permanently override the bundled-library
    default - it reproduced exactly as reported: the Menu library tab
    showed "no library root set" and the pre-bundling note text, on a
    fully pulled, up-to-date checkout, because the user's own saved
    ~/.config/bo2-injector/config.toml predated the bundling change."""
    stale = tmp_path / "config.toml"
    stale.write_text('[paths]\npayload_dir = "~/bo2-payloads"\nmenu_library = ""\n')
    cfg = config_mod.load(stale)
    assert cfg.menu_library, "must not stay empty when the bundled library/ folder actually exists"
    assert cfg.menu_library == str(config_mod.PROJECT_ROOT / "library")
