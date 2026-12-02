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


def test_gsc_inject_failure_leaves_clean_ui_state_not_fake_success(qapp, cfg, sim, tmp_path, monkeypatch):
    """A scan that fails to locate the asset must surface as a real error
    (never silently treated as success), and the UI must return to a
    normal, usable state afterward: not busy, Inject GSC re-enabled,
    and Verify execution NOT enabled (nothing was actually injected)."""
    import PySide6.QtWidgets as qw
    shown_critical = []
    monkeypatch.setattr(qw.QMessageBox, "question", staticmethod(lambda *a, **k: qw.QMessageBox.Yes))
    monkeypatch.setattr(qw.QMessageBox, "critical",
                        staticmethod(lambda *a, **k: shown_critical.append(a[2]) or qw.QMessageBox.Ok))
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)

        win.gsc_target.setText("maps/mp/does_not_exist.gsc")  # guaranteed scan failure
        f = tmp_path / "_clientids.gsc"
        f.write_bytes(build_t6(seed=13))
        win.gsc_collection.add(f)
        win._refresh_gsc_table()
        win._select_gsc_row(f)
        assert win.gsc_data and win.btn_gsc_inject.isEnabled()

        win.on_gsc_inject()
        pump(qapp, win, lambda: not win.busy)

        assert shown_critical, "a failed scan must be reported as an error, not silently succeed"
        assert "not found in game memory" in shown_critical[0]
        assert not win.busy, "the app must not stay stuck 'busy' after a failed inject"
        win._update_buttons()
        assert win.btn_gsc_inject.isEnabled(), "Inject GSC must return to its normal enabled state, not stay stuck"
        assert not win.btn_gsc_verify_exec.isEnabled(), "a failed scan must never make Verify execution available"
        assert not win._gsc_is_current_payload_injected(), "a failed inject must not be recorded as injected"
    finally:
        win.close()


def test_gsc_compile_refuses_an_already_compiled_file(qapp, cfg, tmp_path, caplog):
    """Regression test for the reported "Could not add beacon (could not
    find a 'init()' function...)" immediately followed by "compilation
    failed (exit 0): ... already compiled at <path>": both came from
    on_gsc_compile() being run on a file that was already compiled T6
    bytecode, not source text - gsc-tool's own CLI (src/tool/main.cpp)
    detects the magic bytes and exits 0 with no output in that case,
    which this app used to read as reaching 100% with a generic
    "no pointer validated" failure much later, with no indication that
    the input was never real source to begin with. Compile must now
    refuse immediately, with a clear reason, instead of feeding compiled
    bytes to the compiler at all."""
    caplog.set_level("WARNING", logger="bo2inject.gui")
    win = MainWindow(cfg)
    try:
        already_compiled = tmp_path / "_clientids.gsc"
        already_compiled.write_bytes(build_t6(seed=14))  # same name a real source file could have
        win.gsc_path.setText(str(already_compiled))
        win._update_buttons()
        assert not win.btn_gsc_compile.isEnabled(), \
            "Compile must be disabled for a file that is already compiled bytecode"

        win.on_gsc_compile()  # defense in depth: must refuse even if called directly
        assert any("already a compiled T6 GSC script" in r.getMessage() for r in caplog.records)
    finally:
        win.close()


def test_gsc_compile_button_recovers_after_successful_compile(qapp, cfg, tmp_path):
    """The fix above must not reintroduce the earlier bug (Compile
    permanently disabled once a file has been compiled): a SOURCE file
    this app just compiled is cached in gsc_collection as Kind.COMPILED,
    but the file ON DISK is still source text and perfectly
    recompilable - Compile must stay enabled for it."""
    win = MainWindow(cfg)
    try:
        tool = _fake_gsc_tool(tmp_path)
        win.gsc_compiler_path.setText(str(tool))
        win._on_compiler_path_changed()
        src = tmp_path / "menu.gsc"
        src.write_text("init()\n{\n\tlevel thread onPlayerConnect();\n}\n")
        win.gsc_path.setText(str(src))
        win.on_gsc_compile()
        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and win.busy:
            qapp.processEvents()
            time.sleep(0.02)
        win._update_buttons()
        assert win.gsc_data, "compile should have succeeded"
        assert win.btn_gsc_compile.isEnabled(), \
            "Compile must stay enabled for a source file that is still source on disk, even once compiled"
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


def test_gsc_compile_via_real_selection_flow_enables_inject_and_verify(qapp, cfg, sim, tmp_path, monkeypatch):
    """Regression test for the reported 'Verify execution won't let me use
    it' bug (and Inject GSC being stuck disabled alongside it).

    The previous test above compiles by calling on_gsc_compile() directly,
    which never goes through gsc_collection - so it couldn't catch this.
    The actual bug only showed up via the real UI flow: select a file
    (which calls on_gsc_load() -> gsc_collection.add(), filing it under
    Kind.SOURCE), THEN compile. The compile's done() callback used to look
    that same stale Kind.SOURCE entry back up from the collection and pass
    it to _show_gsc(), whose "ok" check required kind != SOURCE - so even
    a successful compile was treated as invalid: gsc_data got wiped back
    to b"", gsc_name was never set, and the beacon ended up filed under
    the wrong (empty) name. That silently broke Inject GSC and Verify
    execution (and left the Compile button re-enabled as if nothing had
    been compiled) every time a script was compiled the way the GUI
    actually drives it.
    """
    import PySide6.QtWidgets as qw
    monkeypatch.setattr(qw.QMessageBox, "information", staticmethod(lambda *a, **k: qw.QMessageBox.Ok))
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)
        assert win.status and win.status.game.running, "simulated game must be running for this test to mean anything"

        tool = _fake_gsc_tool(tmp_path)
        win.gsc_compiler_path.setText(str(tool))
        win._on_compiler_path_changed()

        src = tmp_path / "menu.gsc"
        src.write_text("init()\n{\n\tlevel thread onPlayerConnect();\n}\n")
        win.gsc_collection.add(src)
        win._refresh_gsc_table()
        win._select_gsc_row(src)  # real flow: on_gsc_table_selected -> on_gsc_load() -> auto-compile
        pump(qapp, win, lambda: not win.busy)

        assert win.gsc_data, "a successful compile must not leave gsc_data empty"
        assert win.gsc_name == "menu.gsc", "gsc_name must reflect the compiled script, not stay unset"
        assert win.gsc_beacon is not None
        assert win.gsc_beacon_name == win.gsc_name, "the beacon must be filed under the actual compiled script's name"
        assert "compiled" in win.gsc_table.item(0, 3).text().lower() or "T6" in win.gsc_table.item(0, 3).text(), \
            "the file table's Format column should reflect the compiled result, not 'needs compiling'"

        win._update_buttons()
        assert win.btn_gsc_inject.isEnabled(), "Inject GSC must be enabled after a successful compile"
        assert win.btn_gsc_compile.isEnabled(), \
            "Compile must stay clickable so the same or a different source can be recompiled/reselected"
        # Verify execution must NOT be enabled from compiling alone - only
        # after this exact payload has actually been injected (see
        # _gsc_is_current_payload_injected()). This used to be the other
        # reported bug: a beacon staying "armed" after compiling looked
        # identical to one that was actually sent to the console.
        assert not win.btn_gsc_verify_exec.isEnabled(), \
            "Verify execution must stay disabled until the compiled payload is actually injected"

        win._on_gsc_injected("ok", None)  # simulates the injector's own success callback
        win._update_buttons()
        assert win.btn_gsc_verify_exec.isEnabled(), \
            "Verify execution must become enabled once this exact payload has been injected"
    finally:
        win.close()


def test_gsc_verify_invalidated_by_new_payload_or_restore(qapp, cfg, tmp_path, monkeypatch):
    """Focused test of _gsc_is_current_payload_injected()'s content-hash
    check, independent of any actual compiler subprocess (whose fixed test
    stub can't exercise "the bytes changed" on its own). After a
    successful inject, Verify execution must go back to disabled the
    moment gsc_data no longer matches what was actually injected - either
    because different bytes were loaded, or because Restore original put
    the console's original asset back."""
    import PySide6.QtWidgets as qw
    monkeypatch.setattr(qw.QMessageBox, "information", staticmethod(lambda *a, **k: qw.QMessageBox.Ok))
    monkeypatch.setattr(qw.QMessageBox, "critical", staticmethod(lambda *a, **k: qw.QMessageBox.Ok))
    win = MainWindow(cfg)
    try:
        win.gsc_data, win.gsc_name = build_t6(seed=11), "x.gsc"
        win.gsc_beacon_name = win.gsc_name

        class FakeBeacon:
            nonce = "deadbeef"
        win.gsc_beacon = FakeBeacon()

        assert not win._gsc_is_current_payload_injected()
        win._on_gsc_injected("ok", None)
        assert win._gsc_is_current_payload_injected()

        # Different bytes under the same name (e.g. a fresh compile of the
        # same file) must invalidate it, even though gsc_name/gsc_beacon_name
        # didn't change.
        win.gsc_data = build_t6(seed=12)
        assert not win._gsc_is_current_payload_injected()

        # Re-inject that payload, then Restore original must invalidate it again.
        win._on_gsc_injected("ok", None)
        assert win._gsc_is_current_payload_injected()
        win._on_gsc_restored("ok", None)
        assert not win._gsc_is_current_payload_injected()

        # A failed inject attempt must not mark anything as injected.
        win._gsc_injected_sha256 = ""
        win._on_gsc_injected(None, "boom")
        assert not win._gsc_is_current_payload_injected()
    finally:
        win.close()


def test_gsc_compile_success_without_console_leaves_buttons_disabled_with_reason(qapp, cfg, tmp_path, caplog):
    """Reproduces the reported scenario: a script compiles successfully
    (beacon spliced into init()) while never having connected to a PS4 at
    all, so ps4debug/game-running are never confirmed.

    Inject GSC and Verify execution must stay disabled - these are
    legitimate prerequisites, not a bug to force past - but the Console
    log must say in plain language *why*, via the diagnostic logging
    added in _update_buttons()/on_gsc_compile(), not just a tooltip.
    """
    caplog.set_level("INFO", logger="bo2inject.gui")
    win = MainWindow(cfg)
    try:
        assert win.status is None, "never connected: dbg/game_up must both be unavailable"

        tool = _fake_gsc_tool(tmp_path)
        win.gsc_compiler_path.setText(str(tool))
        win._on_compiler_path_changed()

        src = tmp_path / "menu.gsc"
        src.write_text("init()\n{\n\tlevel thread onPlayerConnect();\n}\n")
        win.gsc_path.setText(str(src))
        win.on_gsc_compile()
        pump(qapp, win, lambda: not win.busy)

        assert win.gsc_data, "compile should have succeeded and produced bytes"
        assert win.gsc_beacon is not None, "a beacon must have been armed"

        assert not win.btn_gsc_inject.isEnabled(), \
            "Inject GSC must stay disabled: ps4debug/game were never confirmed - must not be forced enabled"
        assert not win.btn_gsc_verify_exec.isEnabled(), \
            "Verify execution must stay disabled: ps4debug/game were never confirmed - must not be forced enabled"

        messages = "\n".join(r.getMessage() for r in caplog.records)
        assert "still disabled" in messages, \
            "the post-compile summary must explicitly call out that a button stayed disabled"
        assert "ps4debug is not connected" in messages, \
            "the logged reason must name the actual unmet prerequisite (ps4debug), not stay silent or vague"
    finally:
        win.close()


def test_gsc_verify_execution_disabled_when_beacon_belongs_to_other_script(qapp, cfg, sim, tmp_path):
    """A beacon armed for script A must not make 'Verify execution' look
    available while a different script B is the one currently loaded."""
    win = MainWindow(cfg)
    try:
        win.ip.setText("127.0.0.1")
        win.on_connect()
        pump(qapp, win, lambda: not win.busy)

        tool = _fake_gsc_tool(tmp_path)
        win.gsc_compiler_path.setText(str(tool))
        win._on_compiler_path_changed()

        a = tmp_path / "a.gsc"
        a.write_text("init() {\n\tlevel thread foo();\n}\n")
        win.gsc_collection.add(a)
        win._refresh_gsc_table()
        win._select_gsc_row(a)
        pump(qapp, win, lambda: not win.busy)
        assert win.gsc_beacon is not None and win.gsc_beacon_name == "a.gsc"

        b = tmp_path / "b.gscbin"
        b.write_bytes(build_t6(seed=9))
        win.gsc_collection.add(b)
        win._refresh_gsc_table()
        win._select_gsc_row(b)

        assert win.gsc_name == "b.gscbin"
        win._update_buttons()
        assert not win.btn_gsc_verify_exec.isEnabled(), "a beacon for a different script must not enable this"
        assert "a.gsc" in win.btn_gsc_verify_exec.toolTip(), "the tooltip should explain which script it's armed for"

        # clicking it anyway (e.g. a stale click queued before the state change) must not
        # silently verify against the wrong beacon - it should explain why, not proceed
        from PySide6.QtWidgets import QMessageBox
        shown = {}
        QMessageBox.information = staticmethod(lambda *a, **k: shown.setdefault("text", a[2]) or QMessageBox.Ok)
        win.on_gsc_verify_beacon()
        assert "a.gsc" in shown.get("text", "")
    finally:
        win.close()


def test_gsc_remove_clears_stale_name_for_beacon_matching(qapp, cfg, tmp_path):
    """Removing the file a beacon was armed for must not leave gsc_name
    pointing at it, which would make an unrelated, now-empty selection
    look like it still matches the old beacon."""
    win = MainWindow(cfg)
    try:
        f = tmp_path / "menu.gscbin"
        f.write_bytes(build_t6(seed=11))
        win.gsc_collection.add(f)
        win._refresh_gsc_table()
        win._select_gsc_row(f)
        win.gsc_beacon_name = win.gsc_name  # simulate an armed beacon for this file
        win.gsc_table.selectRow(0)
        win.on_gsc_remove()
        assert win.gsc_name == ""
        assert win.gsc_data == b""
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


# --------------------------------------------------------- menu library --
def test_menu_library_tab_lists_packs_and_loads_into_gsc_tab(qapp, cfg, tmp_path):
    """End-to-end against a small synthetic SPOMEN-shaped library (not the
    real clone, which may not exist on every machine running this suite):
    the tab must list packs per mode, show a selected pack's notes/files,
    and loading a file must route into the EXISTING GSC workflow (gsc_path/
    gsc_target/gsc_collection/on_gsc_load), not a separate code path."""
    pack_dir = tmp_path / "mp" / "Test Pack"
    (pack_dir / "maps" / "mp" / "gametypes").mkdir(parents=True)
    script = build_t6(seed=99)
    (pack_dir / "maps" / "mp" / "gametypes" / "_clientids.gsc").write_bytes(script)
    (pack_dir / "NOTES.txt").write_text("Test Pack  [Multiplayer]\nSynthetic test pack.\n")

    win = MainWindow(cfg)
    try:
        win.menulib_root.setText(str(tmp_path))
        win._on_menulib_root_changed()
        assert "1 packs found" in win.menulib_status.text(), win.menulib_status.text()
        assert win.menulib_table.rowCount() == 1
        assert win.menulib_table.item(0, 0).text() == "Test Pack"

        win.menulib_table.selectRow(0)
        assert "Synthetic test pack." in win.menulib_notes.toPlainText()
        assert win.menulib_files.rowCount() == 1
        assert win.menulib_files.item(0, 0).text() == "maps/mp/gametypes/_clientids.gsc"
        assert win.btn_menulib_load.isEnabled()

        win.menulib_files.selectRow(0)
        win.on_menulib_load_selected()
        assert win.right_tabs.currentIndex() == 1, "must switch to the GSC injector tab"
        assert win.gsc_target.text() == "maps/mp/gametypes/_clientids.gsc"
        assert win.gsc_data == script, "the GSC tab must actually hold the pack's own file content"
    finally:
        win.close()


def test_menu_library_reports_unsupported_file_without_crashing(qapp, cfg, tmp_path):
    pack_dir = tmp_path / "zm" / "Broken Pack"
    (pack_dir / "maps" / "mp" / "gametypes_zm").mkdir(parents=True)
    (pack_dir / "maps" / "mp" / "gametypes_zm" / "_clientids.gsc").write_bytes(b"not compiled at all")

    win = MainWindow(cfg)
    try:
        win.menulib_root.setText(str(tmp_path))
        win._on_menulib_root_changed()
        win.menulib_mode.setCurrentIndex(1)  # Zombies
        assert win.menulib_table.rowCount() == 1
        assert "issue" in win.menulib_table.item(0, 3).text()

        win.menulib_table.selectRow(0)
        assert "UNSUPPORTED" in win.menulib_files.item(0, 1).text()
        assert not win.btn_menulib_load.isEnabled(), "a pack with no valid script must not offer Load"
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
