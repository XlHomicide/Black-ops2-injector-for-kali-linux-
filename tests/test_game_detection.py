"""Unit tests for bo2inject/game.py's process-detection logic.

These are SIMULATED-CONSOLE tests (tests/sim_console.py; see its own module
docstring: "NOT a real console") exercising the real detect_via_ftp()/
detect_process() code against the project's existing FTP+ps4debug test
double. They prove the detection logic and its response parsing behave
correctly for the scenarios below - not that this matches an unverified
ps4debug-NG build's exact wire format on real hardware. See the root-cause
report for what still needs confirming against a real console.
"""
from __future__ import annotations

import pytest

from bo2inject import config as config_mod
from bo2inject.game import GameState, _lookup_title_for_id, _matches, detect_process, detect_via_ftp
from bo2inject.history import History
from bo2inject.injector import Injector
from bo2inject.net.goldhen import GoldHENFTP
from sim_console import TID, SimConsole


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
    c.console.ftp_port, c.console.ps4debug_port = sim.ftp_port, sim.ps4debug_port
    c.console.binloader_port, c.console.klog_port = sim.binloader_port, sim.klog_port
    c.console.timeout = 3.0
    return c


def inj(cfg, tmp_path):
    return Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))


def wrong_id_profile(cfg):
    """A profile whose title_ids does NOT include the console's real ID
    (TID = "CUSA57548"), modelling the project's own documented caveat that
    the community-reported Title ID list is "not confirmed for all
    regions" - i.e. this user's real console ID simply isn't in it."""
    p = cfg.games["bo2"]
    p.title_ids = ["CUSA99999"]
    return p


# ------------------------------------------------------------- _matches --
def test_matches_is_case_and_whitespace_insensitive():
    profile = config_mod.GameProfile(key="x", name="x", title_ids=["CUSA57548"])
    assert _matches(profile, " cusa57548 ", "")
    assert _matches(profile, "CUSA57548", "")
    assert not _matches(profile, "CUSA00000", "")


def test_matches_falls_back_to_title_text():
    profile = config_mod.GameProfile(key="x", name="x", title_ids=["CUSA99999"],
                                     title_match=["Black Ops II"])
    assert _matches(profile, "CUSA57548", "Call of Duty®: Black Ops II")
    assert not _matches(profile, "CUSA57548", "Some Other Game")


# -------------------------------------------------- _lookup_title_for_id --
def test_lookup_title_for_id_finds_running_games_title(cfg, sim):
    ftp = GoldHENFTP("127.0.0.1", sim.ftp_port, timeout=3)
    ftp.connect()
    try:
        title, version, source = _lookup_title_for_id(ftp, TID)
    finally:
        ftp.close()
    assert "Black Ops II" in title
    assert version == "01.11"
    assert "patch0" in source


def test_lookup_title_for_id_unknown_id_returns_empty(cfg, sim):
    ftp = GoldHENFTP("127.0.0.1", sim.ftp_port, timeout=3)
    ftp.connect()
    try:
        title, version, source = _lookup_title_for_id(ftp, "CUSA00000")
    finally:
        ftp.close()
    assert title == version == source == ""


# -------------------------------------------------------- detect_process --
def test_wrong_title_ids_config_no_ftp_reports_mismatch_not_running(cfg, sim, tmp_path):
    """Regression test for the exact reported bug: a running, genuine BO2
    eboot.bin process must not silently read as "Not running" just because
    the configured title_ids list doesn't include this console's real ID
    and no FTP fallback was available - it must be reported as a distinct,
    explained mismatch."""
    profile = wrong_id_profile(cfg)
    i = inj(cfg, tmp_path)
    with i._dbg() as d:
        st = detect_process(d, profile, GameState())  # no ftp_factory: confirmation can't be attempted
    assert st.running is False
    assert st.title_mismatch is True
    assert st.unconfirmed_title_id == TID
    assert st.unconfirmed_pid is not None
    assert "Title/version mismatch" in st.status_text
    assert any(TID in n for n in st.notes)


def test_wrong_title_ids_config_with_ftp_fallback_confirms_running(cfg, sim, tmp_path):
    """The fix: when ftp_factory is supplied, an on-demand title-text
    lookup for the LIVE Title ID still confirms the game, even though the
    static title_ids list is wrong/incomplete for this console's region."""
    profile = wrong_id_profile(cfg)
    i = Injector(cfg, profile, History(tmp_path / "h.jsonl"))
    with i._dbg() as d:
        st = detect_process(d, profile, GameState(), ftp_factory=i._ftp)
    assert st.running is True
    assert st.pid == 77  # sim_console.GAME_PID
    assert st.title_id == TID
    assert st.title_mismatch is False
    assert st.unconfirmed_pid is None


def test_mounted_but_unreadable_param_sfo_notes_why_title_is_blank(cfg, sim, tmp_path):
    """Reproduces the reported 'game detected but Title/Version/PID stay
    blank' symptom: the Title ID is matched via the mount directory name
    itself (so title_id gets populated and 'running' can later be
    confirmed), but its param.sfo is unreadable - this used to leave
    Title/Version silently blank with no explanation anywhere. A note must
    now say exactly why."""
    for mount in ("patch0", "app0"):
        sfo_path = sim.root / f"mnt/sandbox/pfsmnt/{TID}-{mount}/sce_sys/param.sfo"
        assert sfo_path.exists()
        sfo_path.write_bytes(b"not a real param.sfo")
    i = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    with i._ftp() as ftp:
        st = detect_via_ftp(ftp, cfg.games["bo2"])
    assert st.mounted and st.title_id == TID
    assert st.title == "", "title text should stay blank, not be fabricated"
    assert any("could not be read/parsed" in n for n in st.notes), st.notes


def test_mounted_but_missing_param_sfo_reports_real_ftp_error(cfg, sim, tmp_path):
    """Companion to the 'unreadable param.sfo' test above: when the file
    is simply absent (not just corrupt), the note must carry the FTP
    server's own error text (e.g. '550 ...'), not the old generic guess
    "(permissions, or a different layout)" which couldn't actually tell
    the two cases apart."""
    for mount in ("patch0", "app0"):
        sfo_path = sim.root / f"mnt/sandbox/pfsmnt/{TID}-{mount}/sce_sys/param.sfo"
        assert sfo_path.exists()
        sfo_path.unlink()
    i = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    with i._ftp() as ftp:
        st = detect_via_ftp(ftp, cfg.games["bo2"])
    assert st.mounted and st.title_id == TID
    assert any("param.sfo" in n and ("550" in n or "No such file" in n or "Error" in n) for n in st.notes), st.notes
    assert not any("permissions, or a different layout" in n for n in st.notes), st.notes


def test_blank_seed_state_with_matching_config_still_works(cfg, sim, tmp_path):
    """Sanity check: when the configured title_ids DOES match (the common
    case), detection must keep working exactly as before - this fix must
    not require FTP confirmation when the static list already succeeds."""
    i = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    with i._dbg() as d:
        st = detect_process(d, cfg.games["bo2"], GameState())  # no ftp_factory at all
    assert st.running is True
    assert st.title_id == TID


def test_game_confirmed_via_title_id_when_process_name_is_not_eboot_bin(cfg, tmp_path):
    """Reproduces the exact user-reported failure: the game is genuinely
    running, but its ps4debug process isn't literally named 'eboot.bin'
    (README calls that "the generic PS4 convention", not a guarantee -
    some titles/builds register a different name via
    sceKernelSetProcessName). Alongside a pile of ordinary system
    processes with no Title ID, detect_process() must still confirm the
    game by its real CMD_PROC_INFO Title ID - the actual documented
    ground truth - instead of giving up because no process is named
    'eboot.bin'."""
    sim2 = SimConsole(ps4debug_running=True, game_process_name="CODBlackOps2.elf")
    try:
        cfg.console.ftp_port, cfg.console.ps4debug_port = sim2.ftp_port, sim2.ps4debug_port
        cfg.console.binloader_port, cfg.console.klog_port = sim2.binloader_port, sim2.klog_port
        i = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
        with i._dbg() as d:
            st = detect_process(d, cfg.games["bo2"], GameState(), ftp_factory=i._ftp)
        assert st.running is True, st.notes
        assert st.title_id == TID
        assert st.pid == sim2.game_pid
        assert any("confirmed via Title ID, not process name" in n and "CODBlackOps2.elf" in n
                  for n in st.notes), st.notes
    finally:
        sim2.close()


def test_game_not_running_is_still_reported_as_not_running(cfg, sim, tmp_path):
    """Must not regress into reporting "mismatch" for a console with no
    game process at all - that is a different, correctly-named state."""
    sim.set_running(False)
    i = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    with i._dbg() as d:
        st = detect_process(d, cfg.games["bo2"], GameState(), ftp_factory=i._ftp)
    assert st.running is False
    assert st.title_mismatch is False
    assert st.status_text == "Not running"
    # Regression test for the "game is actually running but the app shows
    # Not running with zero explanation" report: when ps4debug's process
    # list has no process named like profile.process_names at all (as
    # opposed to a process that was found but unconfirmed), a diagnostic
    # note must name what WAS seen, so this is visible from the Console
    # tab/status card instead of a bare "Not running".
    assert any("none named like" in n and "SceShellUI" in n for n in st.notes), st.notes


def test_process_list_diagnostic_note_reports_empty_list(cfg, sim, tmp_path):
    """Same diagnosability guarantee, for the (rarer) case where ps4debug's
    process list itself comes back with zero entries."""
    i = Injector(cfg, cfg.games["bo2"], History(tmp_path / "h.jsonl"))
    state = GameState()
    with i._dbg() as d:
        monkeypatch_procs = d.process_list
        d.process_list = lambda: []
        try:
            st = detect_process(d, cfg.games["bo2"], state, ftp_factory=i._ftp)
        finally:
            d.process_list = monkeypatch_procs
    assert st.running is False
    assert any("came back empty" in n for n in st.notes), st.notes


def test_full_probe_confirms_game_even_with_wrong_title_ids_config(cfg, sim, tmp_path):
    """End-to-end: Injector.probe() (what the GUI actually calls on Connect
    / Refresh) must report the game as running even when title_ids is
    wrong for this console's region, as long as FTP can confirm the title
    text - this is the exact user-visible fix for the reported "Not
    running" status."""
    cfg.games["bo2"].title_ids = ["CUSA99999"]
    st = inj(cfg, tmp_path).probe()
    assert st.game.running is True
    assert st.game.title_id == TID
    assert not st.game.title_mismatch


# ------------------------------------------------- double-connect fix --
def test_dbg_context_manager_does_not_reconnect(cfg, sim, tmp_path):
    """Regression test for the connection-leak fix: a `with` block on an
    already-connected PS4Debug (as every `with self._dbg() as d:` call site
    in the app does) must reuse the existing socket, not open a second one
    and silently drop the first without a graceful CMD_CONSOLE_END."""
    i = inj(cfg, tmp_path)
    d = i._dbg()
    sock_before = d._sock
    with d:
        assert d._sock is sock_before, "__enter__ opened a second connection instead of reusing the first"
    d.close()


def test_ftp_context_manager_does_not_reconnect(cfg, sim, tmp_path):
    i = inj(cfg, tmp_path)
    f = i._ftp()
    ftp_before = f._ftp
    with f:
        assert f._ftp is ftp_before, "__enter__ opened a second FTP session instead of reusing the first"
    f.close()
