"""Direct tests of the ps4debug client's own safety bounds and config's
TOML load/save correctness. These complement test_gsc.py/test_injector.py,
which already exercise the client end-to-end through the simulated console;
here the focus is the client-side guards themselves.
"""
from __future__ import annotations

import pytest

from bo2inject import config as config_mod
from bo2inject.net.ps4debug import MAX_RW_LENGTH, PS4Debug, PS4DebugError
from sim_console import SimConsole


@pytest.fixture
def sim():
    s = SimConsole(ps4debug_running=True)
    yield s
    s.close()


def test_read_memory_rejects_oversized_length(sim):
    d = PS4Debug("127.0.0.1", sim.ps4debug_port, timeout=3)
    d.connect()
    try:
        with pytest.raises(PS4DebugError, match="refusing"):
            d.read_memory(sim.game_pid, 0x200000000, MAX_RW_LENGTH + 1)
        with pytest.raises(PS4DebugError, match="refusing"):
            d.read_memory(sim.game_pid, 0x200000000, 0)
    finally:
        d.close()


def test_write_memory_rejects_oversized_length(sim):
    d = PS4Debug("127.0.0.1", sim.ps4debug_port, timeout=3)
    d.connect()
    try:
        with pytest.raises(PS4DebugError, match="refusing"):
            d.write_memory(sim.game_pid, 0x200000000, b"\0" * (MAX_RW_LENGTH + 1))
    finally:
        d.close()


def test_alloc_rejects_oversized_length(sim):
    d = PS4Debug("127.0.0.1", sim.ps4debug_port, timeout=3)
    d.connect()
    try:
        with pytest.raises(PS4DebugError, match="refusing"):
            d.alloc(sim.game_pid, MAX_RW_LENGTH + 1)
    finally:
        d.close()


def test_read_memory_within_bound_still_works(sim):
    d = PS4Debug("127.0.0.1", sim.ps4debug_port, timeout=3)
    d.connect()
    try:
        data = d.read_memory(sim.game_pid, 0x400000, 64)
        assert len(data) == 64
    finally:
        d.close()


# --------------------------------------------------------------- config --
def test_fill_rejects_wrong_type_keeps_default(tmp_path, caplog):
    p = tmp_path / "bad.toml"
    p.write_text(
        '[console]\nftp_port = "not-a-number"\ntimeout = "nope"\n\n'
        '[ps4debug]\nnotify = "yes"\n'
    )
    cfg = config_mod.load(p)
    assert cfg.console.ftp_port == 2121  # default kept
    assert cfg.console.timeout == 5.0
    assert cfg.ps4debug.notify is True


def test_fill_coerces_int_to_float():
    cfg = config_mod.Config()
    config_mod._fill(cfg.console, {"timeout": 7})
    assert cfg.console.timeout == 7.0 and isinstance(cfg.console.timeout, float)


def test_save_escapes_control_characters(tmp_path):
    cfg = config_mod.load(config_mod.BUNDLED_CONFIG)
    cfg.console.host = "evil\nhost\twith\rcontrol chars"
    out = config_mod.save(cfg, tmp_path / "c.toml")
    lines = out.read_text().splitlines()
    host_lines = [ln for ln in lines if ln.startswith("host = ")]
    assert len(host_lines) == 1, "an unescaped control char broke the value across physical lines"
    assert "\\n" in host_lines[0] and "\\t" in host_lines[0] and "\\r" in host_lines[0]
    reloaded = config_mod.load(out)
    assert reloaded.console.host == "evil\nhost\twith\rcontrol chars"


def test_known_issue_with_missing_sha256_ignored(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[[known_issues]]\nreason = "no hash given"\n')
    cfg = config_mod.load(p)
    assert cfg.known_issues == []
