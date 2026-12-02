"""GUI tests: these run the real PySide6 widgets (via the offscreen Qt
platform plugin, see conftest.py) and the real worker/thread-pool machinery
in bo2inject.gui.app, against the project's existing simulated console.

They are SIMULATED-CONSOLE tests, exactly like the rest of the suite: they
prove the application starts, builds its window, and wires its buttons and
signals correctly, and that long operations run on a background QThreadPool
worker rather than the GUI thread. They say nothing about real PS4/GoldHEN/
ps4debug hardware behaviour - see test_gsc.py's and test_gsc_scripts.py's
module docstrings for the same caveat applied to the backend logic these
GUI actions call.
"""
from __future__ import annotations

import stat
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from bo2inject import config as config_mod
from bo2inject.gui.app import MainWindow
from sim_console import SimConsole, build_t6

pytestmark = pytest.mark.gui


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def sim():
    s = SimConsole(ps4debug_running=True)
    yield s
    s.close()


@pytest.fixture
def cfg(sim, tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "STATE_DIR", tmp_path / "state")
    c = config_mod.load(config_mod.BUNDLED_CONFIG)
    c.source = tmp_path / "config.toml"  # never touch the user's real config
    c.console.host = "127.0.0.1"
    c.console.ftp_port, c.console.binloader_port = sim.ftp_port, sim.binloader_port
    c.console.ps4debug_port, c.console.klog_port = sim.ps4debug_port, sim.klog_port
    c.console.timeout = 3.0
    c.console.poll_interval = 0
    return c


def pump(app, win, predicate, timeout: float = 10.0) -> None:
    """Process Qt events until predicate() is true or we time out. Needed
    because real operations run on a background QThreadPool worker."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for condition (busy={win.busy})")


# -------------------------------------------------------------- startup --
def test_window_constructs_without_crash(qapp, cfg):
    win = MainWindow(cfg)
    try:
        assert win.windowTitle().startswith("BO2 PS4 Injector")
        assert win.statusBar().currentMessage()  # shows the config path
        # nothing selected/connected yet: these must be disabled, not crash
        assert not win.btn_inject.isEnabled()
        assert not win.btn_gsc_inject.isEnabled()
        assert not win.btn_disconnect.isEnabled()
    finally:
        win.close()


def test_minimum_size_set(qapp, cfg):
    win = MainWindow(cfg)
    try:
        ms = win.minimumSize()
        assert ms.width() >= 880 and ms.height() >= 620
    finally:
        win.close()


# ---------------------------------------------------------- connection --
def test_connect_updates_status_cards(qapp, cfg, sim):
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        assert win.status is not None and win.status.reachable
        assert win.card_ps4.value.text() == "Reachable"
        assert win.card_gh.value.text() == "Detected"
        assert win.status.game.title_id  # BO2 found on the simulated console
        assert win.btn_disconnect.isEnabled()
    finally:
        win.close()


def test_connect_without_ip_shows_warning_not_crash(qapp, cfg, monkeypatch):
    win = MainWindow(cfg)
    try:
        win.ip.setText("")
        warned = []
        import PySide6.QtWidgets as qw
        monkeypatch.setattr(qw.QMessageBox, "warning", staticmethod(lambda *a, **k: warned.append(a) or qw.QMessageBox.Ok))
        win.on_connect()
        assert warned and win.status is None
    finally:
        win.close()


def test_disconnect_resets_cards(qapp, cfg, sim):
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        win.on_disconnect()
        assert win.status is None
        assert win.card_ps4.value.text() == "Unknown"
        assert not win.btn_disconnect.isEnabled()
    finally:
        win.close()


def test_unreachable_console_reported_not_crashed(qapp, cfg, sim):
    sim.close()  # nothing is listening anymore
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        assert win.status is not None and not win.status.reachable
        assert win.card_ps4.value.text() == "Unreachable"
    finally:
        win.close()


# ------------------------------------------------------------- GSC tab --
def test_gsc_file_table_selection_survives_refresh(qapp, cfg, sim, tmp_path):
    """Regression test: selecting a row in the GSC file table must keep its
    selection highlight (and self.gsc_path) after the table is rebuilt by
    on_gsc_load(); it used to be cleared because rebuilding a QTableWidget
    always clears Qt's own selection state."""
    win = MainWindow(cfg)
    try:
        f1 = tmp_path / "a.gscbin"; f1.write_bytes(build_t6(seed=1))
        f2 = tmp_path / "b.gscbin"; f2.write_bytes(build_t6(seed=2))
        win.gsc_collection.add(f1)
        win.gsc_collection.add(f2)
        win._refresh_gsc_table()
        win._select_gsc_row(f2)
        assert win.gsc_path.text() == str(f2.resolve())
        assert win.gsc_table.selectionModel().selectedRows(), "row should be selected"
        selected_name = win.gsc_table.item(win.gsc_table.selectionModel().selectedRows()[0].row(), 0).text()
        assert selected_name == "b.gscbin"

        # on_gsc_load() (triggered by selection, or called directly here)
        # rebuilds the table; the selection must still be on b.gscbin
        win.on_gsc_load()
        rows = win.gsc_table.selectionModel().selectedRows()
        assert rows, "selection was lost after the table was refreshed"
        assert win.gsc_table.item(rows[0].row(), 0).text() == "b.gscbin"
    finally:
        win.close()


def test_gsc_compiler_path_cached_not_reprobed(qapp, cfg, monkeypatch):
    """_update_buttons() is called very frequently (every progress tick); it
    must use the cached compiler path, not call check_compiler() (which
    actually executes the binary) every time."""
    win = MainWindow(cfg)
    try:
        calls = []
        import bo2inject.gui.app as app_mod
        real = app_mod.check_compiler
        monkeypatch.setattr(app_mod, "check_compiler", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
        calls.clear()
        for _ in range(20):
            win._update_buttons()
        assert len(calls) == 0, f"check_compiler() was called {len(calls)} times from _update_buttons()"
    finally:
        win.close()


def test_gsc_compiler_browse_updates_cache_and_config(qapp, cfg, tmp_path):
    win = MainWindow(cfg)
    try:
        fake = tmp_path / "fake-gsc-tool"
        fake.write_text("#!/bin/sh\n")
        fake.chmod(0o755)
        win.gsc_compiler_path.setText(str(fake))
        win._on_compiler_path_changed()
        assert win._compiler_path == str(fake)
        assert win.cfg.gsc.compiler == str(fake)
        assert "Found" in win.gsc_compiler_lbl.text()
    finally:
        win.close()


def test_gsc_offline_and_beacon_checkboxes_removed(qapp, cfg):
    """These two confirmations were removed in favor of automatic behavior:
    there is nothing left to tick before injecting, and the execution
    beacon is always added when compiling source - see _build_gsc_tab()
    and on_gsc_compile()."""
    win = MainWindow(cfg)
    try:
        assert not hasattr(win, "chk_offline_gsc")
        assert not hasattr(win, "chk_beacon")
    finally:
        win.close()


def _fake_gsc_tool(tmp_path) -> Path:
    tool = tmp_path / "fake-gsc-tool"
    tool.write_text(f"""#!{sys.executable}
import sys, pathlib
sys.path.insert(0, {str(Path(__file__).parent)!r})
from sim_console import build_t6
src = pathlib.Path(sys.argv[-1])
out = pathlib.Path("compiled"); out.mkdir(parents=True)
(out / (src.stem + ".gscbin")).write_bytes(build_t6(seed=7))
""")
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    return tool


def test_gsc_inject_enabled_without_ticking_anything(qapp, cfg, sim, tmp_path):
    """Injecting a valid compiled script into a running game must not
    require any checkbox to be ticked first."""
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        f = tmp_path / "_clientids.gsc"
        f.write_bytes(build_t6(seed=6))
        win.gsc_collection.add(f)
        win._refresh_gsc_table()
        win._select_gsc_row(f)
        assert win.gsc_data, "a valid compiled script should load without any confirmation"
        assert win.btn_gsc_inject.isEnabled()
    finally:
        win.close()


def test_gsc_compile_always_adds_beacon(qapp, cfg, tmp_path, monkeypatch):
    """Compiling a source script must always splice and arm an execution
    beacon - there is no longer an opt-in checkbox for it."""
    win = MainWindow(cfg)
    try:
        tool = _fake_gsc_tool(tmp_path)
        win.gsc_compiler_path.setText(str(tool))
        win._on_compiler_path_changed()
        src = tmp_path / "menu.gsc"
        src.write_text("init()\n{\n\tlevel thread onPlayerConnect();\n}\n")
        win.gsc_path.setText(str(src))
        win.on_gsc_compile()
        pump(qapp, win, lambda: not win.busy)
        assert win.gsc_data, "compile should have produced usable compiled bytes"
        assert win.gsc_beacon is not None, "a beacon must be armed automatically, with no checkbox to tick"
        assert win.gsc_beacon_name == win.gsc_name
    finally:
        win.close()


def test_gsc_invalid_file_reported_not_crashed(qapp, cfg, tmp_path):
    win = MainWindow(cfg)
    try:
        bad = tmp_path / "not_a_script.gscbin"
        bad.write_bytes(b"\x80GSC\r\n\x00\x06" + b"\xff" * 80)
        win.gsc_path.setText(str(bad))
        win.on_gsc_load()
        assert win.gsc_data == b""
        assert "Cannot use file" in win.gsc_verdict.text()
        assert not win.btn_gsc_inject.isEnabled()
    finally:
        win.close()


# --------------------------------------------------------- disconnection --
def test_operation_after_console_disappears_reports_error(qapp, cfg, sim):
    """A PS4 disconnection mid-operation must surface as a reported error,
    never a silent "success" or an unhandled exception in the GUI."""
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        assert win.status.reachable
        sim.close()
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        assert win.status is not None
        assert not win.status.reachable
        assert win.status.errors
    finally:
        win.close()
