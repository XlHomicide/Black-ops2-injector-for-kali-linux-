"""PySide6 GUI. All network work runs in a QThreadPool so the UI never blocks,
and every worker catches every exception, so a disconnect, a closed game or
a bad payload is reported in the console instead of crashing the app."""
from __future__ import annotations

import hashlib
import logging
import sys
import tempfile
import threading
import traceback
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QTableWidget, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QWidget,
)

from .. import __version__, config as config_mod, logsetup
from ..compat import Method, Report, analyze, write_manifest
from ..history import History
from ..formats import gsc as gscfmt
from ..gsc_compiler import CompileError, check_compiler, compile_source
from ..gsc_inject import GscInjectError, GscInjector
from ..gsc_loaders import DeadOpsError, DeadOpsTransfer
from ..gsc_scripts import Kind as GscKind, ScriptCollection, analyze as analyze_gsc, make_beacon, splice_beacon
from ..injector import ConsoleStatus, InjectError, Injector
from .. import menu_library
from .theme import STYLESHEET, COLORS

log = logging.getLogger("bo2inject.gui")


# ---------------------------------------------------------------- workers --
class WorkerSignals(QObject):
    progress = Signal(int, str)
    done = Signal(object)
    failed = Signal(str)


class Worker(QRunnable):
    def __init__(self, fn, *args):
        super().__init__()
        self.fn, self.args = fn, args
        self.signals = WorkerSignals()
        # The Python wrapper must outlive the thread: MainWindow keeps a
        # reference until `done`/`failed` is delivered, so disable Qt autodelete.
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        try:
            res = self.fn(*self.args, self.signals.progress.emit)
            self.signals.done.emit(res)
        except (InjectError, GscInjectError, CompileError, DeadOpsError) as e:
            self.signals.failed.emit(str(e))
        except Exception as e:  # noqa: BLE001 - never let a worker crash the app
            log.debug("worker crash\n%s", traceback.format_exc())
            self.signals.failed.emit(f"{type(e).__name__}: {e}")


class LogBridge(QObject):
    line = Signal(str, int)


# ----------------------------------------------------------------- widgets --
class StatusCard(QFrame):
    def __init__(self, title: str):
        super().__init__()
        self.setObjectName("card")
        lay = QGridLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        self.dot = QLabel("●")
        self.dot.setObjectName("dot")
        self.title = QLabel(title)
        self.title.setObjectName("cardTitle")
        self.value = QLabel("Unknown")
        self.value.setObjectName("cardValue")
        self.detail = QLabel("")
        self.detail.setObjectName("cardDetail")
        self.detail.setWordWrap(True)
        lay.addWidget(self.dot, 0, 0, 2, 1, Qt.AlignTop)
        lay.addWidget(self.title, 0, 1)
        lay.addWidget(self.value, 1, 1)
        lay.addWidget(self.detail, 2, 1)
        lay.setColumnStretch(1, 1)
        self.set("idle", "Unknown", "")

    def set(self, state: str, value: str, detail: str = "") -> None:
        self.dot.setStyleSheet(f"color: {COLORS[state]}; font-size: 18px;")
        self.value.setText(value)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))


class MainWindow(QMainWindow):
    def __init__(self, cfg: config_mod.Config):
        super().__init__()
        self.cfg = cfg
        self.profile = cfg.games.get("bo2") or next(iter(cfg.games.values()))
        self.history = History(cfg.history_file)
        self.pool = QThreadPool.globalInstance()
        self.status: ConsoleStatus | None = None
        self.report: Report | None = None
        self.payload_data: bytes = b""
        self.busy = False
        self._workers: set[Worker] = set()
        self.cancel_event = threading.Event()
        self.gsc_data: bytes = b""
        self.gsc_name = ""
        self.gsc_collection = ScriptCollection()
        self.gsc_report = None
        self.gsc_beacon = None          # the Beacon spliced into the script last compiled
        self.gsc_beacon_name = ""
        # SHA-256 of the payload bytes from the last successful transfer
        # (direct-patch Inject GSC, or a verified DeadOps upload) - "" if
        # none yet, or if the last attempt failed/was undone (Restore
        # original). Verify execution requires this to match the CURRENT
        # gsc_data's hash, not just a matching name: a beacon staying
        # "armed" after a fresh recompile of the SAME file would otherwise
        # look identical to one that was actually injected, even though
        # the newly compiled bytes were never transferred to the console.
        self._gsc_injected_sha256: str = ""
        self._deadops_ok: bool | None = None   # None = not checked yet
        self._gsc_live_endian: str | None = None
        self._compiler_path: str | None = None  # cached check_compiler() result; see _refresh_compiler_status
        # Logged-diagnostics state: remembers the last computed enabled/
        # disabled value for these two buttons so _update_buttons() only
        # logs on an actual change (compile finishing, connecting,
        # disconnecting, the game starting/stopping, etc.) instead of on
        # every call - but it always logs the reason at the moment it
        # changes, so the Console tab itself says exactly which prerequisite
        # is unmet instead of only a tooltip you have to hover to find.
        self._last_gsc_inject_enabled: bool | None = None
        self._last_gsc_verify_enabled: bool | None = None

        self.setWindowTitle(f"BO2 PS4 Injector {__version__}")
        # Keeps the layout usable on smaller/laptop screens. Below this,
        # scroll areas (not clipping/overlap) take over - see _build()/
        # _build_gsc_tab().
        self.setMinimumSize(960, 680)
        self.resize(1180, 820)
        self._build()
        self._hook_logging()
        self._load_history()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._auto_refresh)
        self._update_buttons()
        log.info("Config: %s", cfg.source)
        log.info("Offline/local use only. Never use mod menus in online matches.")

    # ------------------------------------------------------------- layout --
    def _build(self) -> None:
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(10)

        # connection bar
        bar = QHBoxLayout()
        head = QLabel("BLACK OPS II  ·  PS4 INJECTOR")
        head.setObjectName("header")
        bar.addWidget(head)
        bar.addStretch(1)
        bar.addWidget(QLabel("PS4 IP"))
        self.ip = QLineEdit(self.cfg.console.host)
        self.ip.setPlaceholderText("192.168.1.50")
        self.ip.setFixedWidth(160)
        self.ip.returnPressed.connect(self.on_connect)
        bar.addWidget(self.ip)
        self.btn_connect = QPushButton("Connect / Refresh")
        self.btn_connect.setObjectName("primary")
        self.btn_connect.clicked.connect(self.on_connect)
        self.btn_disconnect = QPushButton("Disconnect")
        self.btn_disconnect.clicked.connect(self.on_disconnect)
        self.auto = QCheckBox("Auto-refresh")
        self.auto.setChecked(self.cfg.console.poll_interval > 0)
        self.auto.toggled.connect(self._toggle_timer)
        for w in (self.btn_connect, self.btn_disconnect, self.auto):
            bar.addWidget(w)
        outer.addLayout(bar)

        # status cards
        cards = QHBoxLayout()
        self.card_ps4 = StatusCard("PS4 CONNECTION")
        self.card_gh = StatusCard("GOLDHEN")
        self.card_dbg = StatusCard("PS4DEBUG")
        self.card_game = StatusCard("BLACK OPS II")
        for c in (self.card_ps4, self.card_gh, self.card_dbg, self.card_game):
            cards.addWidget(c, 1)
        outer.addLayout(cards)

        split = QSplitter(Qt.Horizontal)
        # Never let a pane get squeezed to 0/below its content's natural
        # size: that is what let labels/buttons render on top of each other
        # at smaller window sizes instead of being scrollable.
        split.setChildrenCollapsible(False)
        outer.addWidget(split, 1)

        # left: game info + ps4debug + console controls, in a scroll area so
        # a short window scrolls this pane instead of clipping/overlapping it
        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.NoFrame)
        left_scroll.setMinimumWidth(320)
        left = QWidget()
        left_scroll.setWidget(left)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 4, 0)
        g_info = QGroupBox("Game")
        form = QFormLayout(g_info)
        self.lbl_tid = QLabel("—")
        self.lbl_title = QLabel("—")
        self.lbl_ver = QLabel("—")
        self.lbl_src = QLabel("—")
        self.lbl_src.setWordWrap(True)
        self.lbl_src.setObjectName("muted")
        self.lbl_pid = QLabel("—")
        for name, w in (("Title ID", self.lbl_tid), ("Title", self.lbl_title), ("Version", self.lbl_ver),
                        ("Version source", self.lbl_src), ("Process", self.lbl_pid)):
            w.setTextInteractionFlags(Qt.TextSelectableByMouse)
            form.addRow(name, w)
        self.lbl_supported = QLabel(f"Profile targets: {', '.join(self.profile.supported_versions) or 'any'}")
        self.lbl_supported.setObjectName("muted")
        form.addRow("", self.lbl_supported)
        ll.addWidget(g_info)

        g_dbg = QGroupBox("ps4debug (needed for process detection, ELF load and load verification)")
        dl = QVBoxLayout(g_dbg)
        row = QHBoxLayout()
        self.dbg_path = QLineEdit(self.cfg.ps4debug.payload_path)
        self.dbg_path.setPlaceholderText("ps4debug-NG .bin for FW 14.02")
        b = QPushButton("Browse…")
        b.clicked.connect(self.on_browse_dbg)
        row.addWidget(self.dbg_path, 1)
        row.addWidget(b)
        dl.addLayout(row)
        self.btn_dbg = QPushButton("Send ps4debug via GoldHEN BinLoader")
        self.btn_dbg.clicked.connect(self.on_load_dbg)
        dl.addWidget(self.btn_dbg)
        ll.addWidget(g_dbg)

        g_ctl = QGroupBox("Console")
        cl = QVBoxLayout(g_ctl)
        note = QLabel("No documented remote 'close game' exists in GoldHEN or ps4debug. To restart the game, "
                      "close it from the PS4 home screen (Options ▸ Close Application) and launch it again.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        cl.addWidget(note)
        self.btn_reboot = QPushButton("Reboot PS4 (via ps4debug)")
        self.btn_reboot.setObjectName("danger")
        self.btn_reboot.clicked.connect(self.on_reboot)
        cl.addWidget(self.btn_reboot)
        ll.addWidget(g_ctl)
        ll.addStretch(1)
        split.addWidget(left_scroll)

        # right: payload
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        g_pl = QGroupBox("Mod menu payload")
        g_pl_outer = QVBoxLayout(g_pl)
        g_pl_outer.setContentsMargins(0, 4, 0, 0)
        pl_scroll = QScrollArea()
        pl_scroll.setWidgetResizable(True)
        pl_scroll.setFrameShape(QFrame.NoFrame)
        pl_inner = QWidget()
        pl = QVBoxLayout(pl_inner)
        pl_scroll.setWidget(pl_inner)
        g_pl_outer.addWidget(pl_scroll)
        row = QHBoxLayout()
        self.pl_path = QLineEdit()
        self.pl_path.setPlaceholderText("Select a PS4 .prx plugin or .elf")
        self.pl_path.returnPressed.connect(self.on_analyze)
        b = QPushButton("Browse…")
        b.clicked.connect(self.on_browse_payload)
        row.addWidget(self.pl_path, 1)
        row.addWidget(b)
        pl.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("Method"))
        self.method = QComboBox()
        self.method.addItem("Auto (from manifest / format)", None)
        for m in Method:
            self.method.addItem(m.label, m)
        self.method.currentIndexChanged.connect(lambda _i: self.on_analyze())
        row.addWidget(self.method, 1)
        self.btn_analyze = QPushButton("Check compatibility")
        self.btn_analyze.clicked.connect(self.on_analyze)
        row.addWidget(self.btn_analyze)
        pl.addLayout(row)
        self.verdict = QLabel("No payload selected")
        self.verdict.setObjectName("verdict")
        pl.addWidget(self.verdict)
        self.report_view = QPlainTextEdit()
        self.report_view.setReadOnly(True)
        self.report_view.setObjectName("mono")
        self.report_view.setMinimumHeight(90)
        pl.addWidget(self.report_view, 1)
        self.chk_override = QCheckBox("I have verified this payload targets my Title ID and game version "
                                      "(allows UNKNOWN checks; never overrides FAIL)")
        self.chk_override.toggled.connect(self._update_buttons)
        self.chk_offline = QCheckBox("I will only use this offline / in private local matches")
        self.chk_offline.toggled.connect(self._update_buttons)
        pl.addWidget(self.chk_override)
        pl.addWidget(self.chk_offline)
        row = QHBoxLayout()
        self.btn_inject = QPushButton("Inject")
        self.btn_inject.setObjectName("primary")
        self.btn_inject.clicked.connect(self.on_inject)
        self.btn_verify = QPushButton("Verify loaded")
        self.btn_verify.clicked.connect(self.on_verify)
        self.btn_unload = QPushButton("Unload / disable")
        self.btn_unload.clicked.connect(self.on_unload)
        self.btn_manifest = QPushButton("Save manifest…")
        self.btn_manifest.setToolTip("Record that YOU verified this payload for the detected Title ID/version")
        self.btn_manifest.clicked.connect(self.on_save_manifest)
        for w in (self.btn_inject, self.btn_verify, self.btn_unload, self.btn_manifest):
            row.addWidget(w)
        pl.addLayout(row)
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(g_pl, "Mod menu payload (.prx / .elf)")
        self.right_tabs.addTab(self._build_gsc_tab(), "GSC injector")
        self.right_tabs.addTab(self._build_menu_library_tab(), "Menu library")
        rl.addWidget(self.right_tabs, 1)
        split.addWidget(right)
        split.setSizes([430, 720])

        # progress + tabs
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("Idle")
        self.progress.setTextVisible(True)
        outer.addWidget(self.progress)

        tabs = QTabWidget()
        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setObjectName("mono")
        self.console.setMaximumBlockCount(5000)
        tabs.addTab(self.console, "Console")
        self.hist = QTableWidget(0, 6)
        self.hist.setHorizontalHeaderLabels(["Time", "Action", "Payload", "Title ID", "Result", "Detail"])
        self.hist.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.hist.verticalHeader().setVisible(False)
        self.hist.setEditTriggers(QTableWidget.NoEditTriggers)
        tabs.addTab(self.hist, "Injection history")
        tabs.setMinimumHeight(190)
        outer.addWidget(tabs)
        self.setCentralWidget(root)

        quit_act = QAction("Quit", self)
        quit_act.setShortcut("Ctrl+Q")
        quit_act.triggered.connect(self.close)
        self.addAction(quit_act)

        refresh_act = QAction("Refresh", self)
        refresh_act.setShortcut("F5")
        refresh_act.triggered.connect(self.on_connect)
        self.addAction(refresh_act)

        status = self.statusBar()
        status.showMessage(f"Config: {self.cfg.source}")

    def _build_gsc_tab(self) -> QWidget:
        w = QGroupBox("GSC script (Black Ops II / T6)")
        outer_lay = QVBoxLayout(w)
        outer_lay.setContentsMargins(0, 4, 0, 0)
        gsc_split = QSplitter(Qt.Vertical)
        # Same reasoning as the main horizontal splitter: a collapsed pane
        # here is what caused the file table, status text, instructions and
        # buttons to overlap/clip instead of the window just getting a
        # scrollbar.
        gsc_split.setChildrenCollapsible(False)
        outer_lay.addWidget(gsc_split, 1)

        top = QWidget()
        top.setMinimumHeight(130)
        lay = QVBoxLayout(top)
        lay.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        self.btn_gsc_add = QPushButton("Add files…")
        self.btn_gsc_add.clicked.connect(self.on_gsc_browse)
        self.btn_gsc_remove = QPushButton("Remove")
        self.btn_gsc_remove.clicked.connect(self.on_gsc_remove)
        row.addWidget(self.btn_gsc_add)
        row.addWidget(self.btn_gsc_remove)
        row.addStretch(1)
        lay.addLayout(row)

        self.gsc_table = QTableWidget(0, 4)
        self.gsc_table.setHorizontalHeaderLabels(["File", "Size", "SHA-256", "Format"])
        self.gsc_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.gsc_table.verticalHeader().setVisible(False)
        self.gsc_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.gsc_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.gsc_table.setSelectionMode(QTableWidget.SingleSelection)
        self.gsc_table.setMinimumHeight(90)
        self.gsc_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.gsc_table.itemSelectionChanged.connect(self.on_gsc_table_selected)
        lay.addWidget(self.gsc_table, 1)
        gsc_split.addWidget(top)

        # Everything below the file table goes in a scroll area: this pane
        # holds a form, a verdict line, a text view AND three instructional
        # paragraphs AND a row of buttons - comfortably more content than
        # fits in a short/laptop-height window. Rather than letting any of
        # that get clipped or overlap (word-wrapped QLabels in particular
        # can under-report their real height to the layout, which is what
        # produced the overlapping text in the reported screenshot), a
        # vertical scrollbar appears once the window is shorter than the
        # content needs, and nothing is ever hidden or drawn on top of
        # anything else.
        bottom_scroll = QScrollArea()
        bottom_scroll.setWidgetResizable(True)
        bottom_scroll.setFrameShape(QFrame.NoFrame)
        bottom = QWidget()
        bottom_scroll.setWidget(bottom)
        lay = QVBoxLayout(bottom)
        lay.setContentsMargins(0, 2, 4, 2)

        # hidden path field: tracks the currently-selected file; still used
        # by on_gsc_load/compile/inject exactly as before multi-select existed
        self.gsc_path = QLineEdit()
        self.gsc_path.setVisible(False)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self.gsc_target = QLineEdit(self.cfg.gsc.target_script)
        self.gsc_target.setToolTip("Script asset whose buffer is replaced (direct-patch method only). Your "
                                   "script must provide its entry points (for _clientids: init()).")
        form.addRow("Replace asset", self.gsc_target)
        scan_row = QHBoxLayout()
        self.gsc_scan_exec = QCheckBox("Also search executable memory ([gsc] scan_exec)")
        self.gsc_scan_exec.setChecked(self.cfg.gsc.scan_exec)
        self.gsc_scan_exec.setToolTip("Off by default: regions also marked executable are skipped for speed. "
                                      "Turn this on if the target asset's name was found during a scan of "
                                      "normally-excluded memory (see the 'not found' error's own diagnosis) - "
                                      "this makes the scan slower, not faster.")
        scan_row.addWidget(self.gsc_scan_exec)
        self.gsc_max_region_mb = QDoubleSpinBox()
        self.gsc_max_region_mb.setRange(1.0, 1_000_000.0)
        self.gsc_max_region_mb.setDecimals(0)
        self.gsc_max_region_mb.setSuffix(" MB")
        self.gsc_max_region_mb.setValue(self.cfg.gsc.max_region_mb)
        self.gsc_max_region_mb.setToolTip("[gsc] max_region_mb: single memory regions larger than this are "
                                          "skipped entirely (not counted against max_scan_mb). Raise this - "
                                          "not max_scan_mb - if the 'not found' error reports oversized "
                                          "regions were excluded and may hold the target.")
        scan_row.addWidget(QLabel("Max region size"))
        scan_row.addWidget(self.gsc_max_region_mb)
        form.addRow("Memory scan", scan_row)
        self.gsc_method = QComboBox()
        self.gsc_method.addItem("Direct memory patch (ps4debug) - recommended", "ps4debug_patch")
        self.gsc_method.addItem("DeadOps SPRX loader (file drop, third-party, unverified)", "deadops_sprx")
        self.gsc_method.setToolTip("DeadOps is a separate, third-party GoldHEN plugin you must install "
                                   "yourself (github.com/ItsJokerZz/DeadOps). This app only automates "
                                   "uploading files to it and reading the log it documents writing; it "
                                   "cannot confirm DeadOps itself is compatible with your firmware.")
        self.gsc_method.currentIndexChanged.connect(self.on_gsc_method_changed)
        form.addRow("Transfer method", self.gsc_method)
        comp_row = QHBoxLayout()
        self.gsc_compiler_path = QLineEdit(self.cfg.gsc.compiler)
        self.gsc_compiler_path.setToolTip("Command or path for xensik/gsc-tool, used to compile .gsc SOURCE "
                                          "files. Already-compiled scripts don't need this.")
        self.gsc_compiler_path.editingFinished.connect(self._on_compiler_path_changed)
        comp_btn = QPushButton("Browse…")
        comp_btn.clicked.connect(self.on_browse_compiler)
        comp_row.addWidget(self.gsc_compiler_path, 1)
        comp_row.addWidget(comp_btn)
        form.addRow("Compiler", comp_row)
        self.gsc_compiler_lbl = QLabel()
        self.gsc_compiler_lbl.setObjectName("muted")
        self.gsc_compiler_lbl.setWordWrap(True)
        form.addRow("", self.gsc_compiler_lbl)
        lay.addLayout(form)
        self._refresh_compiler_status()
        self.gsc_verdict = QLabel("No script selected")
        self.gsc_verdict.setObjectName("verdict")
        lay.addWidget(self.gsc_verdict)
        self.gsc_view = QPlainTextEdit()
        self.gsc_view.setReadOnly(True)
        self.gsc_view.setObjectName("mono")
        lay.addWidget(self.gsc_view, 1)
        note = QLabel("Direct memory patch: ps4debug (sent via GoldHEN's BinLoader) searches the running game's "
                      "memory for the asset, checks its layout and byte order against live data, writes your "
                      "compiled script into the game and repoints the asset. DeadOps loader: uploads your file "
                      "to a third-party GoldHEN plugin's folder and watches its own log for a load confirmation "
                      "- you must already have DeadOps.sprx installed and loaded. Either way, transfer while in "
                      "the main menu or pre-game lobby; the script runs when the next match loads it.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        lay.addWidget(note)
        beacon_note = QLabel("Offline/local use only (see the top of this README/app). An execution beacon "
                             "is spliced into init() automatically whenever a source script is compiled, so "
                             "'Verify execution' is ready to use after injecting without any extra steps.")
        beacon_note.setWordWrap(True)
        beacon_note.setObjectName("muted")
        lay.addWidget(beacon_note)
        # A single row of 6 buttons needs more width than a laptop-size
        # window reliably has, which is what clipped/overlapped the button
        # labels in the reported screenshot. A 2-row grid needs roughly half
        # the width and still reads left-to-right in the same priority
        # order, and each button can grow to share the available width
        # evenly instead of being squeezed to its minimum size.
        btn_grid = QGridLayout()
        btn_grid.setHorizontalSpacing(6)
        btn_grid.setVerticalSpacing(6)
        self.btn_gsc_compile = QPushButton("Compile")
        self.btn_gsc_compile.clicked.connect(self.on_gsc_compile)
        self.btn_gsc_inject = QPushButton("Inject GSC")
        self.btn_gsc_inject.setObjectName("primary")
        self.btn_gsc_inject.clicked.connect(self.on_gsc_inject)
        self.btn_gsc_restore = QPushButton("Restore original")
        self.btn_gsc_restore.clicked.connect(self.on_gsc_restore)
        self.btn_gsc_dump = QPushButton("Dump current…")
        self.btn_gsc_dump.setToolTip("Save the script buffer the asset currently points to")
        self.btn_gsc_dump.clicked.connect(self.on_gsc_dump)
        self.btn_gsc_verify_exec = QPushButton("Verify execution")
        self.btn_gsc_verify_exec.clicked.connect(self.on_gsc_verify_beacon)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.cancel_event.set)
        buttons = (self.btn_gsc_compile, self.btn_gsc_inject, self.btn_gsc_restore,
                  self.btn_gsc_dump, self.btn_gsc_verify_exec, self.btn_cancel)
        cols = 3
        for i, btn in enumerate(buttons):
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn_grid.addWidget(btn, i // cols, i % cols)
        for c in range(cols):
            btn_grid.setColumnStretch(c, 1)
        lay.addLayout(btn_grid)
        lay.addStretch(0)
        gsc_split.addWidget(bottom_scroll)
        gsc_split.setSizes([160, 480])  # user-resizable; this is only the initial split
        return w

    # ------------------------------------------------------------ menu library --
    def _build_menu_library_tab(self) -> QWidget:
        w = QGroupBox("SPOMEN menu library (github.com/aban-waleed/SPOMEN)")
        lay = QVBoxLayout(w)
        note = QLabel("Browse this project's bundled copy of SPOMEN's menu-pack library (included "
                      "with permission from SPOMEN's author - see library/README.md for where each "
                      "pack came from). Point Library root at a different checkout instead if you "
                      "want to browse one, e.g. a newer SPOMEN clone.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        lay.addWidget(note)

        root_row = QHBoxLayout()
        self.menulib_root = QLineEdit(self.cfg.menu_library)
        self.menulib_root.setPlaceholderText("/path/to/SPOMEN/library")
        self.menulib_root.editingFinished.connect(self._on_menulib_root_changed)
        root_browse = QPushButton("Browse…")
        root_browse.clicked.connect(self.on_menulib_browse_root)
        root_rescan = QPushButton("Rescan")
        root_rescan.clicked.connect(self.on_menulib_rescan)
        root_row.addWidget(QLabel("Library root"))
        root_row.addWidget(self.menulib_root, 1)
        root_row.addWidget(root_browse)
        root_row.addWidget(root_rescan)
        lay.addLayout(root_row)

        mode_row = QHBoxLayout()
        self.menulib_mode = QComboBox()
        self.menulib_mode.addItem("Multiplayer", "mp")
        self.menulib_mode.addItem("Zombies", "zm")
        self.menulib_mode.addItem("Game Modes", "gm")
        self.menulib_mode.currentIndexChanged.connect(self._refresh_menulib_pack_table)
        mode_row.addWidget(QLabel("Mode"))
        mode_row.addWidget(self.menulib_mode)
        mode_row.addStretch(1)
        self.menulib_status = QLabel("")
        self.menulib_status.setObjectName("muted")
        mode_row.addWidget(self.menulib_status)
        lay.addLayout(mode_row)

        split = QSplitter(Qt.Vertical)
        split.setChildrenCollapsible(False)

        self.menulib_table = QTableWidget(0, 4)
        self.menulib_table.setHorizontalHeaderLabels(["Pack", "Files", "Size", "Status"])
        self.menulib_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.menulib_table.verticalHeader().setVisible(False)
        self.menulib_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.menulib_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.menulib_table.setSelectionMode(QTableWidget.SingleSelection)
        self.menulib_table.setMinimumHeight(110)
        self.menulib_table.itemSelectionChanged.connect(self._on_menulib_pack_selected)
        split.addWidget(self.menulib_table)

        details = QWidget()
        dlay = QVBoxLayout(details)
        dlay.setContentsMargins(0, 4, 0, 0)
        dlay.addWidget(QLabel("Notes"))
        self.menulib_notes = QPlainTextEdit()
        self.menulib_notes.setReadOnly(True)
        self.menulib_notes.setObjectName("mono")
        self.menulib_notes.setMaximumHeight(110)
        dlay.addWidget(self.menulib_notes)
        dlay.addWidget(QLabel("Files in this pack (double-click, or select and click Load, to use one)"))
        self.menulib_files = QTableWidget(0, 2)
        self.menulib_files.setHorizontalHeaderLabels(["Target slot", "Status"])
        self.menulib_files.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.menulib_files.verticalHeader().setVisible(False)
        self.menulib_files.setEditTriggers(QTableWidget.NoEditTriggers)
        self.menulib_files.setSelectionBehavior(QTableWidget.SelectRows)
        self.menulib_files.setSelectionMode(QTableWidget.SingleSelection)
        self.menulib_files.itemDoubleClicked.connect(lambda _i: self.on_menulib_load_selected())
        dlay.addWidget(self.menulib_files, 1)
        self.btn_menulib_load = QPushButton("Load selected file into GSC tab")
        self.btn_menulib_load.clicked.connect(self.on_menulib_load_selected)
        self.btn_menulib_load.setEnabled(False)
        dlay.addWidget(self.btn_menulib_load)
        split.addWidget(details)
        split.setSizes([160, 280])
        lay.addWidget(split, 1)

        self._menulib_packs: dict[str, list] = {"mp": [], "zm": [], "gm": []}
        self._refresh_menu_library()
        return w

    def _on_menulib_root_changed(self) -> None:
        self.cfg.menu_library = self.menulib_root.text().strip()
        self._save_config()
        self._refresh_menu_library()

    def on_menulib_browse_root(self) -> None:
        start = self.menulib_root.text().strip() or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "Select SPOMEN's library/ folder", start)
        if d:
            self.menulib_root.setText(d)
            self._on_menulib_root_changed()

    def on_menulib_rescan(self) -> None:
        self.cfg.menu_library = self.menulib_root.text().strip()
        self._refresh_menu_library()

    def _refresh_menu_library(self) -> None:
        root = self.menulib_root.text().strip()
        self._menulib_packs = menu_library.scan(root)
        total = sum(len(v) for v in self._menulib_packs.values())
        if not root:
            self.menulib_status.setText("No library root set - see the note above")
        elif total == 0:
            self.menulib_status.setText(f"'{root}' has no mp/zm/gm menu packs - check the path")
        else:
            counts = ", ".join(f"{menu_library.MODE_LABELS[m]}: {len(v)}" for m, v in self._menulib_packs.items())
            self.menulib_status.setText(f"{total} packs found ({counts})")
        self._refresh_menulib_pack_table()

    def _refresh_menulib_pack_table(self) -> None:
        mode = self.menulib_mode.currentData() or "mp"
        packs = self._menulib_packs.get(mode, [])
        self.menulib_table.setRowCount(len(packs))
        for row, pack in enumerate(packs):
            self.menulib_table.setItem(row, 0, QTableWidgetItem(pack.name))
            self.menulib_table.setItem(row, 1, QTableWidgetItem(str(len(pack.scripts))))
            self.menulib_table.setItem(row, 2, QTableWidgetItem(f"{pack.total_bytes:,} B"))
            status = "OK" if not pack.has_problems else f"{sum(1 for s in pack.scripts if not s.valid)} issue(s)"
            item = QTableWidgetItem(status)
            if pack.has_problems:
                item.setForeground(QColor(COLORS["warn"]))
            self.menulib_table.setItem(row, 3, item)
            for col in range(4):
                self.menulib_table.item(row, col).setData(Qt.UserRole, pack)
        self.menulib_notes.setPlainText("")
        self.menulib_files.setRowCount(0)
        self.btn_menulib_load.setEnabled(False)

    def _selected_menulib_pack(self):
        rows = self.menulib_table.selectionModel().selectedRows()
        if not rows:
            return None
        return self.menulib_table.item(rows[0].row(), 0).data(Qt.UserRole)

    def _on_menulib_pack_selected(self) -> None:
        pack = self._selected_menulib_pack()
        self.menulib_files.setRowCount(0)
        self.btn_menulib_load.setEnabled(False)
        if pack is None:
            self.menulib_notes.setPlainText("")
            return
        self.menulib_notes.setPlainText(pack.notes or "(no NOTES.txt in this pack)")
        self.menulib_files.setRowCount(len(pack.scripts))
        for row, s in enumerate(pack.scripts):
            self.menulib_files.setItem(row, 0, QTableWidgetItem(s.target))
            status = QTableWidgetItem("OK" if s.valid else f"UNSUPPORTED: {s.problem}")
            if not s.valid:
                status.setForeground(QColor(COLORS["bad"]))
            self.menulib_files.setItem(row, 1, status)
            self.menulib_files.item(row, 0).setData(Qt.UserRole, s)
        if pack.scripts:
            self.menulib_files.selectRow(0)
        self.btn_menulib_load.setEnabled(bool(pack.valid_scripts))

    def on_menulib_load_selected(self) -> None:
        rows = self.menulib_files.selectionModel().selectedRows()
        if not rows:
            return
        script = self.menulib_files.item(rows[0].row(), 0).data(Qt.UserRole)
        if script is None:
            return
        if not script.valid:
            QMessageBox.warning(self, "Cannot load", f"'{script.target}' is unsupported: {script.problem}")
            return
        self.gsc_target.setText(script.target)
        self.gsc_collection.add(script.path)
        self._refresh_gsc_table()
        self._select_gsc_row(script.path)
        self.right_tabs.setCurrentIndex(1)  # jump to the GSC injector tab
        log.info("Loaded '%s' from menu library pack into the GSC tab (replaces %s)",
                script.path.name, script.target)

    # ------------------------------------------------------------ logging --
    def _hook_logging(self) -> None:
        self.bridge = LogBridge()
        self.bridge.line.connect(self._append_log)
        self._handler = logsetup.CallbackHandler(self.bridge.line.emit)
        logging.getLogger().addHandler(self._handler)

    @Slot(str, int)
    def _append_log(self, text: str, level: int) -> None:
        color = COLORS["bad"] if level >= logging.ERROR else COLORS["warn"] if level >= logging.WARNING else COLORS["text"]
        ts = datetime.now().strftime("%H:%M:%S")
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.console.appendHtml(f'<span style="color:{COLORS["muted"]}">{ts}</span> '
                                f'<span style="color:{color}">{safe}</span>')
        self.console.moveCursor(QTextCursor.End)

    def _load_history(self) -> None:
        self.hist.setRowCount(0)
        for e in reversed(self.history.load(300)):
            r = self.hist.rowCount()
            self.hist.insertRow(r)
            vals = [e.time.replace("T", " "), e.action, e.payload, e.title_id, "OK" if e.success else "FAILED", e.detail]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if c == 4:
                    it.setForeground(QColor(COLORS["ok"] if e.success else COLORS["bad"]))
                self.hist.setItem(r, c, it)

    # ------------------------------------------------------------ helpers --
    def _save_config(self) -> None:
        """Persist the current config to disk. Never raises: a config save
        failure (read-only filesystem, permissions, disk full) must not
        crash the GUI or abort whatever action triggered it."""
        try:
            config_mod.save(self.cfg)
        except OSError as e:
            log.warning("could not save config: %s", e)

    def _injector(self) -> Injector:
        self.cfg.console.host = self.ip.text().strip()
        self.cfg.ps4debug.payload_path = self.dbg_path.text().strip()
        return Injector(self.cfg, self.profile, self.history)

    def _run(self, label: str, fn, on_done, *args) -> None:
        if self.busy:
            log.warning("Another operation is still running")
            return
        self.busy = True
        self._update_buttons()
        self.progress.setValue(0)
        self.progress.setFormat(label + " …")
        w = Worker(fn, *args)
        self._workers.add(w)
        w.signals.progress.connect(self._on_progress)
        w.signals.done.connect(lambda res: self._finish(w, on_done, res, None))
        w.signals.failed.connect(lambda err: self._finish(w, on_done, None, err))
        self.pool.start(w)

    @Slot(int, str)
    def _on_progress(self, pct: int, msg: str) -> None:
        self.progress.setValue(pct)
        self.progress.setFormat(f"{pct}%  {msg[:90]}")
        log.info(msg)

    def _finish(self, worker: Worker, cb, res, err) -> None:
        self._workers.discard(worker)
        self.busy = False
        if err:
            self.progress.setFormat("FAILED: " + err[:100])
            log.error(err)
        else:
            self.progress.setValue(100)
        try:
            cb(res, err)
        except Exception as e:  # noqa: BLE001
            log.error("UI update failed: %s", e)
        self._load_history()
        self._update_buttons()

    def _update_buttons(self) -> None:
        st = self.status
        connected = bool(st and st.reachable)
        idle = not self.busy
        dbg = bool(st and st.ps4debug)
        r = self.report
        ok_payload = bool(r and not r.blocked and (not r.needs_override or self.chk_override.isChecked()))
        can_inject = idle and connected and ok_payload and self.chk_offline.isChecked()
        if r and r.method is Method.GOLDHEN_PLUGIN:
            can_inject = can_inject and bool(st and st.goldhen and st.game.title_id)
            self.btn_inject.setText("Install plugin")
        elif r and r.method is Method.PS4DEBUG_ELF:
            can_inject = can_inject and dbg and bool(st and st.game.running)
            self.btn_inject.setText("Inject ELF")
        else:
            self.btn_inject.setText("Inject")
        self.btn_inject.setEnabled(can_inject)
        self.btn_verify.setEnabled(idle and connected and dbg and bool(r and r.method is Method.GOLDHEN_PLUGIN))
        self.btn_unload.setEnabled(idle and connected and bool(st and st.goldhen) and bool(r))
        self.btn_manifest.setEnabled(bool(r and r.method and st and st.game.title_id and st.game.version))
        self.btn_connect.setEnabled(idle)
        self.btn_dbg.setEnabled(idle and connected and not dbg)
        self.btn_reboot.setEnabled(idle and dbg)
        self.btn_disconnect.setEnabled(idle and st is not None)
        game_up = bool(st and st.game.running)
        src = self.gsc_path.text().strip()
        method = self.gsc_method.currentData() if hasattr(self, "gsc_method") else "ps4debug_patch"
        gsc_ready = bool(self.gsc_data) and not (self.gsc_report and self.gsc_report.blocked)
        # Previously gated on "not self.gsc_data", which permanently
        # disabled Compile the instant a compile succeeded once - with no
        # way to recompile the same source (e.g. after editing it) or
        # select a different one without reselecting from the table first.
        # Compile only needs: idle, a source path typed/selected, and a
        # working compiler - it's always safe to recompile, since
        # on_gsc_compile() always overwrites gsc_data/gsc_name/gsc_beacon
        # with the fresh result. It must NOT be offered for a file that is
        # already compiled T6 bytecode: feeding compiled bytes back into
        # gsc-tool as "source" is exactly what produced the reported
        # "already compiled at <path>" (exit 0, no output) and the
        # accompanying "could not find init()" beacon warning - gsc-tool
        # itself detects the magic bytes and refuses, but by then the
        # beacon step has already silently skipped itself on binary
        # garbage decoded as "text".
        already_compiled_on_disk = bool(src) and self._path_is_compiled_on_disk(Path(src))
        self.btn_gsc_compile.setEnabled(idle and bool(src) and self._compiler_path is not None
                                       and not already_compiled_on_disk)
        self.btn_gsc_remove.setEnabled(idle and bool(self.gsc_table.selectedItems()))
        if method == "deadops_sprx":
            self.btn_gsc_inject.setText("Transfer to DeadOps")
            inject_ok = idle and connected and gsc_ready
            self.btn_gsc_restore.setEnabled(False)
            self.btn_gsc_dump.setEnabled(False)
        else:
            self.btn_gsc_inject.setText("Inject GSC")
            inject_ok = idle and dbg and game_up and gsc_ready
            self.btn_gsc_restore.setEnabled(idle and dbg and game_up)
            self.btn_gsc_dump.setEnabled(idle and dbg and game_up)
        self.btn_gsc_inject.setEnabled(inject_ok)
        inject_reason = self._gsc_inject_disabled_reason(idle, connected, dbg, game_up, gsc_ready, method)
        self.btn_gsc_inject.setToolTip("" if inject_ok else inject_reason)
        if inject_ok != self._last_gsc_inject_enabled:
            self._last_gsc_inject_enabled = inject_ok
            if not inject_ok:
                log.info("'%s' disabled: %s", self.btn_gsc_inject.text(), inject_reason)
            elif st:  # don't log the trivial "enabled" at app startup before anything has happened
                log.info("'%s' is now enabled.", self.btn_gsc_inject.text())
        # The armed beacon must actually belong to the currently selected/
        # compiled script, not just exist from some earlier compile of a
        # different file - otherwise "Verify execution" would search for a
        # nonce that has nothing to do with what's loaded right now.
        beacon_matches = self.gsc_beacon is not None and self.gsc_beacon_name == self.gsc_name
        injected_matches = self._gsc_is_current_payload_injected()
        verify_ok = idle and dbg and game_up and beacon_matches and injected_matches
        self.btn_gsc_verify_exec.setEnabled(verify_ok)
        verify_reason = self._verify_exec_disabled_reason(idle, dbg, game_up, beacon_matches, injected_matches)
        self.btn_gsc_verify_exec.setToolTip(
            "Search the running game's memory for this script's execution beacon." if verify_ok else verify_reason)
        if verify_ok != self._last_gsc_verify_enabled:
            self._last_gsc_verify_enabled = verify_ok
            if not verify_ok:
                log.info("'Verify execution' disabled: %s", verify_reason)
            elif st:
                log.info("'Verify execution' is now enabled.")
        self.btn_cancel.setEnabled(not idle)

    def _gsc_inject_disabled_reason(self, idle: bool, connected: bool, dbg: bool, game_up: bool,
                                    gsc_ready: bool, method: str) -> str:
        """Exactly why the Inject GSC/Transfer to DeadOps button is
        unavailable right now - logged to the Console tab (not just shown
        as a tooltip) the moment it becomes true, so this is visible
        without guessing from the button simply being greyed out."""
        if not idle:
            return "Unavailable while another operation is running."
        if method == "deadops_sprx":
            if not connected:
                return "Unavailable: not connected to the PS4 (click Connect / Refresh)."
        else:
            if not dbg:
                return "Unavailable: ps4debug is not connected (load it, then Connect / Refresh)."
            if not game_up:
                return "Unavailable: Black Ops II is not confirmed running on the console."
        if not gsc_ready:
            if not self.gsc_data:
                return "Unavailable: no valid compiled script is currently loaded/selected."
            return "Unavailable: the selected script failed its compatibility check (see the report above)."
        return ""

    @staticmethod
    def _path_is_compiled_on_disk(path: Path) -> bool:
        """Whether the file CURRENTLY on disk at `path` is already
        compiled T6 GSC bytecode - read fresh every time, not from
        self.gsc_collection's cached entry. The cache is deliberately
        stale-on-purpose for a path this app just compiled (update()
        registers the freshly compiled BYTES under the source path
        without re-reading it, so the source file on disk is unchanged
        and still perfectly recompilable) - using the cache here would
        wrongly block recompiling your own edited source after a
        successful compile. Only an actual fresh read can tell "this
        path's file is already compiled" apart from "we compiled this
        path before, but its on-disk source is still source"."""
        try:
            with path.open("rb") as f:
                return gscfmt.is_compiled(f.read(8))
        except OSError:
            return False

    def _gsc_payload_sha256(self) -> str:
        return hashlib.sha256(self.gsc_data).hexdigest() if self.gsc_data else ""

    def _gsc_is_current_payload_injected(self) -> bool:
        """True only if the CURRENTLY loaded/compiled payload (by content,
        not just by name) is the one a transfer (direct-patch Inject GSC,
        or a verified DeadOps upload) actually last succeeded with. A
        fresh compile of the same-named file produces different bytes
        (new beacon nonce) but leaves gsc_name unchanged, so comparing
        names alone would wrongly keep 'Verify execution' available for a
        payload that was never actually sent to the console."""
        return bool(self._gsc_injected_sha256) and self._gsc_injected_sha256 == self._gsc_payload_sha256()

    def _verify_exec_disabled_reason(self, idle: bool, dbg: bool, game_up: bool, beacon_matches: bool,
                                     injected_matches: bool = True) -> str:
        """Exactly why 'Verify execution' is unavailable right now - shown
        as the button's tooltip so this is visible without having to guess
        from the button simply being greyed out."""
        if not idle:
            return "Unavailable while another operation is running."
        if not dbg:
            return "Unavailable: ps4debug is not connected (needed to read the game's memory)."
        if not game_up:
            return "Unavailable: Black Ops II is not confirmed running on the console."
        if not beacon_matches:
            if self.gsc_beacon is None:
                return ("Unavailable: no execution beacon has been armed yet. Compile a SOURCE .gsc "
                       "script (a beacon is always added automatically) and inject it first.")
            return (f"Unavailable: the armed beacon belongs to '{self.gsc_beacon_name}', not the "
                   f"currently selected '{self.gsc_name or '(nothing selected)'}'. Recompile and "
                   "inject the script you want to verify.")
        if not injected_matches:
            return ("Unavailable: this exact compiled payload has not been successfully injected/"
                    "transferred yet (recompiling changes the beacon, so a prior injection no longer "
                    "counts). Inject GSC (or transfer to DeadOps) first, then Verify execution.")
        return ""

    # ------------------------------------------------------------ actions --
    def on_connect(self) -> None:
        if not self.ip.text().strip():
            QMessageBox.warning(self, "PS4 IP", "Enter the PS4's IP address first.")
            return
        inj = self._injector()
        self._save_config()
        log.info("Connecting to %s …", self.cfg.console.host)
        self._run("Checking console", inj.probe, self._on_status)

    def _on_status(self, st: ConsoleStatus | None, err: str | None) -> None:
        if st is None:
            self.card_ps4.set("bad", "Error", err or "")
            return
        self.status = st
        ports = ", ".join(f"{k}:{'open' if v else 'closed'}" for k, v in st.open_ports.items())
        self.card_ps4.set("ok" if st.reachable else "bad", "Reachable" if st.reachable else "Unreachable",
                          f"{st.host} · {ports} · {st.checked_at}")
        if st.goldhen:
            self.card_gh.set("ok", "Detected", st.goldhen_detail +
                             ("" if st.plugins_dir_ok else " · plugins dir missing (will be created)"))
        else:
            self.card_gh.set("bad" if st.reachable else "idle", "Not detected", st.goldhen_detail)
        if st.ps4debug:
            self.card_dbg.set("ok", f"Running v{st.ps4debug_version}", f"port {self.cfg.console.ps4debug_port}")
        else:
            self.card_dbg.set("warn" if st.reachable else "idle", "Not running", "optional for plugin install")
        g = st.game
        state = "ok" if g.running else "warn" if (g.mounted or g.installed or g.title_mismatch) else "bad"
        # When the game isn't confirmed running, show the most specific
        # diagnostic note (e.g. "param.sfo could not be read" or "ps4debug
        # sees N processes but none named like [...]") directly on the
        # card - not only in the Console tab - so the actual blocker is
        # visible without digging through the log.
        detail = g.title or ""
        if not g.running and g.notes:
            detail = (detail + " — " if detail else "") + g.notes[-1]
        self.card_game.set(state, g.status_text, detail)
        self.lbl_tid.setText(g.title_id or "—")
        self.lbl_title.setText(g.title or "—")
        ver = g.version or "—"
        sup = self.profile.supported_versions
        if g.version and sup and g.version not in sup:
            ver += "   ⚠ not a profile-supported version"
        self.lbl_ver.setText(ver)
        self.lbl_src.setText(g.version_source or "—")
        self.lbl_pid.setText(str(g.pid) if g.pid is not None else ("unknown (no ps4debug)" if g.running is None else "—"))
        for e in st.errors:
            log.warning(e)
        for n in g.notes:
            log.info(n)
        if self.pl_path.text().strip():
            self.on_analyze(quiet=True)
        self._toggle_timer(self.auto.isChecked())

    def on_disconnect(self) -> None:
        self.timer.stop()
        self.status = None
        for c in (self.card_ps4, self.card_gh, self.card_dbg, self.card_game):
            c.set("idle", "Unknown", "")
        for l in (self.lbl_tid, self.lbl_title, self.lbl_ver, self.lbl_src, self.lbl_pid):
            l.setText("—")
        self.progress.setValue(0)
        self.progress.setFormat("Disconnected")
        log.info("Disconnected (no persistent connection is held; nothing on the console was changed)")
        self._update_buttons()

    def _toggle_timer(self, on: bool) -> None:
        iv = self.cfg.console.poll_interval
        if on and iv > 0 and self.status is not None:
            self.timer.start(int(iv * 1000))
        else:
            self.timer.stop()

    def _auto_refresh(self) -> None:
        if not self.busy and self.status is not None:
            self._run("Refreshing", self._injector().probe, self._on_status)

    def on_browse_payload(self) -> None:
        d = str(Path(self.cfg.payload_dir).expanduser())
        p, _ = QFileDialog.getOpenFileName(self, "Select mod menu payload", d,
                                           "PS4 payloads (*.prx *.sprx *.elf *.self *.bin);;All files (*)")
        if p:
            self.pl_path.setText(p)
            self.on_analyze()

    def on_browse_dbg(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "Select ps4debug payload", str(Path.home()),
                                           "Payloads (*.bin *.elf);;All files (*)")
        if p:
            self.dbg_path.setText(p)

    def on_analyze(self, quiet: bool = False) -> None:
        text = self.pl_path.text().strip()
        if not text:
            return
        path = Path(text).expanduser()
        try:
            self.payload_data = path.read_bytes()
        except OSError as e:
            self.report = None
            self.verdict.setText(f"Cannot read file: {e}")
            self._update_buttons()
            return
        st = self.status
        self.report = analyze(path, self.payload_data, self.cfg, self.profile,
                              st.game if st else None, self.method.currentData(),
                              goldhen_ok=st.goldhen if st else None,
                              ps4debug_ok=st.ps4debug if st else None)
        r = self.report
        color = COLORS["bad"] if r.blocked else COLORS["warn"] if r.needs_override else COLORS["ok"]
        self.verdict.setText(f"Verdict: {r.verdict}")
        self.verdict.setStyleSheet(f"color: {color}; font-weight: 600;")
        self.report_view.setPlainText(r.summary())
        if not quiet:
            log.info("Compatibility: %s -> %s", path.name, r.verdict)
        self._update_buttons()

    def on_load_dbg(self) -> None:
        p = Path(self.dbg_path.text().strip()).expanduser()
        if not p.is_file():
            QMessageBox.warning(self, "ps4debug", "Select a ps4debug(-NG) payload built for your firmware.")
            return
        inj = self._injector()
        self._save_config()
        self._run("Loading ps4debug", inj.load_ps4debug, lambda r, e: self.on_connect() if not e else None, p)

    def on_inject(self) -> None:
        r, st = self.report, self.status
        if not (r and st):
            return
        self.on_analyze(quiet=True)  # re-check against the latest status
        r = self.report
        if r.blocked:
            QMessageBox.critical(self, "Incompatible", "The payload failed compatibility checks.")
            return
        path = Path(self.pl_path.text().strip()).expanduser()
        inj = self._injector()
        if r.method is Method.GOLDHEN_PLUGIN:
            self._run("Installing plugin", inj.install_plugin, self._on_injected,
                      path, self.payload_data, st.game.title_id, r)
        elif r.method is Method.PS4DEBUG_ELF:
            if QMessageBox.question(self, "Inject ELF",
                                    "Load this ELF into the running game?\nIf it targets a different game "
                                    "version the game will likely crash.") != QMessageBox.Yes:
                return
            self._run("Injecting ELF", inj.inject_elf, self._on_injected, path, self.payload_data, r)

    def _on_injected(self, msg, err) -> None:
        if err:
            QMessageBox.critical(self, "Operation failed", err)
        else:
            QMessageBox.information(self, "Done", msg)

    def on_verify(self) -> None:
        name = Path(self.pl_path.text().strip()).name
        self._run("Verifying", self._injector().verify_plugin_loaded,
                  lambda res, err: (QMessageBox.information if res and res[0] else QMessageBox.warning)(
                      self, "Verification", res[1] if res else (err or "")), name)

    def on_unload(self) -> None:
        r, st = self.report, self.status
        name = Path(self.pl_path.text().strip()).name
        if r and r.method is Method.PS4DEBUG_ELF:
            QMessageBox.information(self, "Unload",
                                    "Code loaded with ps4debug cannot be unloaded safely from a running game.\n"
                                    "Close Black Ops II on the PS4 (Options ▸ Close Application) to remove it.")
            return
        tid = st.game.title_id if st else ""
        box = QMessageBox(self)
        box.setWindowTitle("Disable plugin")
        box.setText(f"Remove {name} from [{tid}] in plugins.ini?")
        box.setInformativeText("The game must be restarted for this to take effect.")
        keep = box.addButton("Disable (keep file)", QMessageBox.AcceptRole)
        delete = box.addButton("Disable and delete file", QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() not in (keep, delete):
            return
        self._run("Disabling plugin", self._injector().uninstall_plugin, self._on_injected,
                  name, tid, box.clickedButton() is delete)

    def on_save_manifest(self) -> None:
        r, st = self.report, self.status
        if not (r and st and r.method):
            return
        if QMessageBox.question(
                self, "Save manifest",
                f"Only do this if you have confirmed (e.g. from the author's release notes) that\n{r.path.name}\n"
                f"targets {st.game.title_id} version {st.game.version}.\n\nWrite the manifest?") != QMessageBox.Yes:
            return
        try:
            out = write_manifest(r.path, self.payload_data, r.method, [st.game.title_id], [st.game.version])
            log.info("Manifest written: %s", out)
        except OSError as e:
            log.error("Manifest not written: %s", e)
        self.on_analyze()

    # ---------------------------------------------------------------- GSC --
    def _gsc_injector(self) -> GscInjector:
        self.cfg.gsc.target_script = self.gsc_target.text().strip() or self.cfg.gsc.target_script
        self.cfg.gsc.scan_exec = self.gsc_scan_exec.isChecked()
        self.cfg.gsc.max_region_mb = self.gsc_max_region_mb.value()
        inj = self._injector()
        self.cancel_event.clear()
        return GscInjector(self.cfg, self.profile, inj._dbg, self.history, self.cancel_event, ftp_factory=inj._ftp)

    def _deadops(self) -> DeadOpsTransfer:
        inj = self._injector()
        return DeadOpsTransfer(self.cfg, inj._ftp)

    def _refresh_compiler_status(self) -> None:
        """Actually try to execute the configured compiler (not just check
        that a file with that name exists) once, and cache the resolved
        path, instead of doing either on every _update_buttons() tick."""
        check = check_compiler(self.cfg.gsc.compiler)
        self._compiler_path = check.path if check.ok else None
        if check.ok:
            self.gsc_compiler_lbl.setText(f"Found: {check.path}  [{check.detail}]  "
                                          f"({' '.join(self.cfg.gsc.compiler_args)})")
            log.info("GSC compiler check: %s", check.detail)
        elif check.path:
            self.gsc_compiler_lbl.setText(f"'{self.cfg.gsc.compiler}' found at {check.path} but {check.detail}")
            log.warning("GSC compiler check failed: %s", check.detail)
        else:
            self.gsc_compiler_lbl.setText(
                f"'{self.cfg.gsc.compiler}' not found - source files can't be compiled "
                "(build xensik/gsc-tool, or Browse to an existing build, or select an already-compiled script)")

    def _on_compiler_path_changed(self) -> None:
        self.cfg.gsc.compiler = self.gsc_compiler_path.text().strip() or self.cfg.gsc.compiler
        self._refresh_compiler_status()
        self._save_config()
        self._update_buttons()

    def on_browse_compiler(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "Select gsc-tool executable", str(Path.home()))
        if p:
            self.gsc_compiler_path.setText(p)
            self._on_compiler_path_changed()

    # -- file list -----------------------------------------------------
    def on_gsc_browse(self) -> None:
        d = str(Path(self.cfg.payload_dir).expanduser())
        paths, _ = QFileDialog.getOpenFileNames(self, "Select GSC script(s)", d,
                                                "GSC scripts (*.gsc *.gscbin *.csc);;All files (*)")
        if not paths:
            return
        last = None
        for p in paths:
            self.gsc_collection.add(Path(p))
            last = Path(p)
        self._refresh_gsc_table()
        if last is not None:
            self._select_gsc_row(last)

    def on_gsc_remove(self) -> None:
        rows = self.gsc_table.selectionModel().selectedRows()
        if not rows:
            return
        path = Path(self.gsc_table.item(rows[0].row(), 0).data(Qt.UserRole))
        self.gsc_collection.remove(path)
        self._refresh_gsc_table()
        self.gsc_path.setText("")
        self.gsc_data = b""
        self.gsc_name = ""  # otherwise a beacon armed for this file would look like it still matches
        self.gsc_report = None
        self.gsc_verdict.setText("No script selected")
        self.gsc_view.clear()
        self._update_buttons()

    def _refresh_gsc_table(self) -> None:
        """Rebuild the file table, preserving the current selection (rebuilding
        the table always clears Qt's selection state). Signals are blocked for
        the whole rebuild, including re-selecting the row, so this never
        re-triggers on_gsc_table_selected()/on_gsc_load() - callers that
        already know the file's data/report call this purely to refresh what
        is displayed."""
        selected = self.gsc_path.text().strip()
        self.gsc_table.blockSignals(True)
        try:
            self.gsc_table.setRowCount(0)
            for gf in self.gsc_collection.all():
                r = self.gsc_table.rowCount()
                self.gsc_table.insertRow(r)
                name_item = QTableWidgetItem(gf.name)
                name_item.setData(Qt.UserRole, str(gf.path.resolve()))
                cells = [name_item, QTableWidgetItem(f"{gf.size:,} B"),
                        QTableWidgetItem(gf.short_hash()), QTableWidgetItem(gf.format_label())]
                if not gf.is_usable:
                    for c in cells:
                        c.setForeground(QColor(COLORS["bad"]))
                for c, item in enumerate(cells):
                    self.gsc_table.setItem(r, c, item)
            if selected:
                target = str(Path(selected).resolve())
                for r in range(self.gsc_table.rowCount()):
                    if self.gsc_table.item(r, 0).data(Qt.UserRole) == target:
                        self.gsc_table.selectRow(r)
                        break
        finally:
            self.gsc_table.blockSignals(False)

    def _select_gsc_row(self, path: Path) -> None:
        """Select a row by path. Unlike the restore-selection inside
        _refresh_gsc_table, this is meant to fire itemSelectionChanged (e.g.
        after adding new files, to load the one just added)."""
        target = str(path.resolve())
        for r in range(self.gsc_table.rowCount()):
            if self.gsc_table.item(r, 0).data(Qt.UserRole) == target:
                self.gsc_table.selectRow(r)
                return

    def on_gsc_table_selected(self) -> None:
        rows = self.gsc_table.selectionModel().selectedRows()
        if not rows:
            return
        path = self.gsc_table.item(rows[0].row(), 0).data(Qt.UserRole)
        self.gsc_path.setText(path)
        self.on_gsc_load()

    def on_gsc_method_changed(self) -> None:
        if self._current_method() == "deadops_sprx" and self.status and self.status.reachable and not self.busy:
            self._run("Checking DeadOps", lambda progress: self._deadops().folder_present(), self._on_deadops_checked)
        else:
            self.on_gsc_load()  # re-run compatibility analysis for the new method
        self._update_buttons()

    def _on_deadops_checked(self, res, err) -> None:
        self._deadops_ok = res if err is None else None
        self.on_gsc_load()

    # -- compatibility / loading -----------------------------------------
    def _current_method(self) -> str:
        return self.gsc_method.currentData() or "ps4debug_patch"

    def _set_gsc_verdict(self, text: str, color_key: str) -> None:
        self.gsc_verdict.setText(text)
        self.gsc_verdict.setStyleSheet(f"color: {COLORS[color_key]}; font-weight: 600;")

    def _show_gsc(self, data: bytes, name: str, origin: str, gf=None) -> None:
        info = gscfmt.parse(data) if gscfmt.is_compiled(data) else None
        method = self._current_method()
        st = self.status
        if gf is not None:
            game_endian = getattr(self, "_gsc_live_endian", None)
            report = analyze_gsc(gf, method, title_id=st.game.title_id if st else "",
                                 game_version=st.game.version if st else "", game_endian=game_endian,
                                 goldhen_ok=(st.goldhen if st else None), ps4debug_ok=(st.ps4debug if st else None),
                                 deadops_ok=self._deadops_ok,
                                 target_script=self.gsc_target.text().strip() or self.cfg.gsc.target_script)
            self.gsc_report = report
            ok = not report.blocked and gf.kind != GscKind.SOURCE
        else:
            report = None
            ok = bool(info and info.ok)
        if ok:
            self.gsc_data, self.gsc_name = data, name
            color = "ok" if not (report and report.needs_override) else "warn"
            self._set_gsc_verdict(f"Verdict: {report.verdict}" if report else
                                 "Ready to inject: valid compiled T6 script", color)
        else:
            self.gsc_data = b""
            self._set_gsc_verdict(f"Verdict: {report.verdict}" if report else "Invalid compiled script", "bad")
        lines = [f"{name}  ({origin})"]
        lines.append(report.summary() if report else (info.summary() if info else "not a compiled T6 script"))
        self.gsc_view.setPlainText("\n".join(lines))
        self._update_buttons()

    def on_gsc_load(self) -> None:
        text = self.gsc_path.text().strip()
        if not text:
            return
        p = Path(text).expanduser()
        self.gsc_data = b""
        self.gsc_name = ""  # only set again below if this file turns out usable
        gf = self.gsc_collection.add(p)  # also refreshes hash/size/format
        if gf.kind == GscKind.INVALID:
            self._set_gsc_verdict(f"Cannot use file: {gf.error}", "bad")
            self.gsc_view.setPlainText(gf.error)
            self.gsc_report = None
            self._refresh_gsc_table()
            self._update_buttons()
            return
        if gf.kind == GscKind.COMPILED:
            self._show_gsc(gf.data, p.name, "compiled", gf=gf)
        else:  # source
            self._set_gsc_verdict("GSC source: compile it first", "warn")
            self.gsc_view.setPlainText(gf.source_preview)
            self.gsc_report = analyze_gsc(gf, self._current_method(),
                                          title_id=self.status.game.title_id if self.status else "",
                                          goldhen_ok=(self.status.goldhen if self.status else None),
                                          target_script=self.gsc_target.text().strip() or self.cfg.gsc.target_script)
            if self._compiler_path:
                self.on_gsc_compile()
        self._refresh_gsc_table()
        self._update_buttons()

    def on_gsc_compile(self) -> None:
        p = Path(self.gsc_path.text().strip()).expanduser()
        g = self.cfg.gsc
        # Defense in depth: _update_buttons() already disables the Compile
        # button for an already-compiled file, but never trust a UI gate
        # alone - re-check here too, since gsc-tool's own behavior for a
        # compiled-bytes input (exit 0, "already compiled at <path>", no
        # output file) looks exactly like "nothing happened", not a loud
        # failure, and p.read_text(errors="replace") never raises on
        # binary content either, so nothing upstream of gsc-tool itself
        # would otherwise catch this.
        if self._path_is_compiled_on_disk(p):
            log.warning("'%s' is already a compiled T6 GSC script - nothing to compile. "
                       "Select it directly with Inject GSC, or pick its original .gsc SOURCE file instead.",
                       p.name)
            return

        def job(progress):
            # An execution beacon is always spliced into source compiles, so
            # "Verify execution" is ready to use after every inject without
            # any extra step.
            beacon = make_beacon()
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
                spliced = splice_beacon(text, beacon, function="init")
            except (OSError, ValueError) as e:
                progress(10, f"Could not add beacon ({e}); compiling without it")
                beacon = None
                progress(20, f"Compiling {p.name} with {g.compiler}")
                r = compile_source(p, g.compiler, list(g.compiler_args))
                progress(100, f"Compiled {p.name} -> {r.output_name} ({len(r.data):,} bytes)")
                return r, beacon
            with tempfile.TemporaryDirectory(prefix="bo2ix-beacon-") as tmpdir:
                compile_path = Path(tmpdir) / p.name
                compile_path.write_text(spliced, encoding="utf-8")
                progress(10, f"Beacon {beacon.nonce} spliced into init()")
                progress(20, f"Compiling {p.name} with {g.compiler}")
                r = compile_source(compile_path, g.compiler, list(g.compiler_args))
                progress(100, f"Compiled {p.name} -> {r.output_name} ({len(r.data):,} bytes)")
                return r, beacon

        def done(res, err):
            if res:
                r, beacon = res
                if r.log:
                    log.info(r.log)
                # Register the freshly COMPILED bytes as the entry for `p`,
                # not the stale on-disk read of `p` (still the uncompiled
                # source - compiling never overwrites it). Using the old
                # stale entry here was the actual bug: it reported
                # kind == SOURCE for an already-compiled result, which made
                # _show_gsc() treat genuinely-valid output as invalid,
                # wipe gsc_data, and leave gsc_name unset - cascading into
                # Inject/Verify execution never enabling correctly and the
                # beacon being filed under the wrong (empty/stale) name.
                gf = self.gsc_collection.update(p, r.data)
                self._show_gsc(r.data, p.stem + ".gsc", f"compiled from source -> {r.output_name}", gf=gf)
                self._refresh_gsc_table()  # Format column should now say "T6 GSC", not "needs compiling"
                if beacon:
                    self.gsc_beacon, self.gsc_beacon_name = beacon, self.gsc_name
                    log.info("Execution beacon armed: %s (use 'Verify execution' after injecting)", beacon.nonce)
                out = p.with_suffix(".gscbin")
                try:
                    if not out.exists():
                        out.write_bytes(r.data)
                        log.info("Saved compiled script to %s", out)
                except OSError:
                    pass
                # Explicit summary at the exact moment compiling finishes -
                # not just relying on the transition-logging in
                # _update_buttons(), which stays silent if Inject/Verify
                # were already disabled before this compile started (e.g.
                # no PS4/ps4debug/game yet) and so don't newly "transition"
                # to disabled now. _update_buttons() has already run via
                # _finish() calling this done() callback's caller - call it
                # again here is unnecessary since it already reflects
                # gsc_data/gsc_beacon set just above; read its result back.
                self._update_buttons()
                if self.btn_gsc_inject.isEnabled() and self.btn_gsc_verify_exec.isEnabled():
                    log.info("Compiled successfully: Inject GSC and Verify execution are both ready.")
                else:
                    if not self.btn_gsc_inject.isEnabled():
                        log.info("Compiled successfully, but Inject GSC is still disabled: %s",
                                self.btn_gsc_inject.toolTip())
                    if not self.btn_gsc_verify_exec.isEnabled():
                        log.info("Compiled successfully, but Verify execution is still disabled: %s",
                                self.btn_gsc_verify_exec.toolTip())
            elif err:
                self.gsc_verdict.setText("Compilation failed (see console)")

        self._run("Compiling", job, done)

    def _detected_game_line(self) -> str:
        """The actual detected Title ID/version, for explicit confirmation
        before any injection action - never silently skipped, and never
        just "a button was clicked"."""
        st = self.status
        if not st or not st.game.title_id:
            return "⚠ NOT DETECTED - Black Ops II's Title ID/version could not be confirmed on this console."
        g = st.game
        line = f"Detected: Title ID {g.title_id}, version {g.version or 'unknown'}"
        if g.title_mismatch:
            line += "\n⚠ This does not match the configured profile - see the Console log for why."
        elif g.version and self.profile.supported_versions and g.version not in self.profile.supported_versions:
            line += f"\n⚠ This profile is configured for {', '.join(self.profile.supported_versions)}."
        return line

    def on_gsc_inject(self) -> None:
        method = self._current_method()
        confirm_line = self._detected_game_line()
        if method == "deadops_sprx":
            if QMessageBox.question(
                    self, "Transfer to DeadOps",
                    f"Upload {self.gsc_name} to the DeadOps plugin on the console?\n\n{confirm_line}\n\n"
                    "DeadOps is a separate, third-party GoldHEN plugin - this app does not build, ship, or "
                    "verify its compatibility with your firmware. You must already have it installed and "
                    "loaded.") != QMessageBox.Yes:
                return
            self._save_config()
            name, data, beacon = self.gsc_name, self.gsc_data, self.gsc_beacon if self.gsc_beacon_name == self.gsc_name else None
            self._run("Transferring to DeadOps", self._deadops().transfer,
                      lambda res, err: self._on_deadops_transferred(res, err, name, data, beacon), Path(self.gsc_path.text()), data)
            return
        if QMessageBox.question(
                self, "Inject GSC",
                f"Replace '{self.gsc_target.text().strip()}' in the running game with {self.gsc_name}?\n\n"
                f"{confirm_line}\n\n"
                "Do this from the main menu or pre-game lobby. If the script is broken the game may "
                "crash when the match loads.") != QMessageBox.Yes:
            return
        self._save_config()
        self._run("Injecting GSC", self._gsc_injector().inject, self._on_gsc_injected, self.gsc_data, self.gsc_name)

    def _on_gsc_injected(self, msg, err) -> None:
        """Like _on_injected(), but also records which exact payload (by
        content hash) this successful injection actually sent - so
        'Verify execution' only becomes available for THAT payload, not
        just because a same-named beacon happens to still be armed."""
        if err:
            QMessageBox.critical(self, "Operation failed", err)
            return
        self._gsc_injected_sha256 = self._gsc_payload_sha256()
        QMessageBox.information(self, "Done", msg)

    def _on_deadops_transferred(self, result, err, name: str, data: bytes, beacon) -> None:
        if err:
            QMessageBox.critical(self, "Transfer failed", err)
            self.history.add("deadops_transfer", name, False, err)
            return
        self.history.add("deadops_transfer", name, result.verified, result.detail, sha256=result.sha256)
        if beacon is not None:
            self.gsc_beacon, self.gsc_beacon_name = beacon, name
        if result.verified:
            # Only a hash-verified upload counts as "injected": DeadOps
            # loads the file from disk when the game next requests that
            # script path, so an upload that failed its own SHA-256
            # read-back check must not make Verify execution available.
            self._gsc_injected_sha256 = hashlib.sha256(data).hexdigest()
        (QMessageBox.information if result.verified else QMessageBox.warning)(
            self, "Transfer result", result.detail)

    def on_gsc_restore(self) -> None:
        self._run("Restoring GSC", self._gsc_injector().restore, self._on_gsc_restored)

    def _on_gsc_restored(self, msg, err) -> None:
        """A successful restore puts the ORIGINAL asset back in the game,
        undoing any injection - so whatever was previously recorded as
        'injected' no longer applies and Verify execution must stop being
        available until something is injected again."""
        if err:
            QMessageBox.critical(self, "Operation failed", err)
            return
        self._gsc_injected_sha256 = ""
        QMessageBox.information(self, "Done", msg)

    def on_gsc_dump(self) -> None:
        p, _ = QFileDialog.getSaveFileName(self, "Save script buffer",
                                           str(Path(self.cfg.payload_dir).expanduser() / "dump.gscbin"),
                                           "Compiled GSC (*.gscbin)")
        if p:
            self._run("Dumping script", self._gsc_injector().dump_original, self._on_injected, Path(p))

    def on_gsc_verify_beacon(self) -> None:
        # Mirrors _update_buttons()'s own enable condition rather than
        # trusting that the button being clickable already guarantees it -
        # so this is never silently wrong even if called some other way.
        beacon_matches = self.gsc_beacon is not None and self.gsc_beacon_name == self.gsc_name
        injected_matches = self._gsc_is_current_payload_injected()
        if not (beacon_matches and injected_matches):
            reason = self._verify_exec_disabled_reason(not self.busy, bool(self.status and self.status.ps4debug),
                                                        bool(self.status and self.status.game.running),
                                                        beacon_matches, injected_matches)
            QMessageBox.information(self, "Verify execution", reason or "Verification is not available right now.")
            return
        nonce = self.gsc_beacon.nonce
        self._run("Verifying execution", self._gsc_injector().verify_beacon,
                  lambda res, err: (QMessageBox.information if res and res[0] else QMessageBox.warning)(
                      self, "Execution verification", res[1] if res else (err or "No result was returned.")), nonce)

    def on_reboot(self) -> None:
        if QMessageBox.warning(self, "Reboot PS4",
                               "Reboot the console now?\n\nOn FW 14.02 the jailbreak is not persistent: you must "
                               "re-run the exploit and GoldHEN after it restarts.",
                               QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        self._run("Rebooting", lambda prog: self._injector().reboot(),
                  lambda _r, e: (log.info("Reboot command sent") if not e else None, self.on_disconnect()))

    def closeEvent(self, ev) -> None:  # noqa: N802
        self.timer.stop()
        logging.getLogger().removeHandler(self._handler)
        self.pool.waitForDone(3000)
        super().closeEvent(ev)


def main(argv: list[str] | None = None) -> int:
    cfg = config_mod.load()
    logsetup.setup(cfg.log_file)
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("bo2-injector")
    app.setStyleSheet(STYLESHEET)
    app.setFont(QFont("Inter", 10))
    w = MainWindow(cfg)
    w.show()
    return app.exec()
