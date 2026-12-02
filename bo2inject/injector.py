"""Injection engine: every operation verifies its own result.

Supported methods (and how each is verified):

  GoldHEN plugin (.prx)
    1. upload to /data/GoldHEN/plugins/<name> over FTP, read back, compare SHA-256
    2. back up plugins.ini, add the plugin under [<TitleID>], re-read and confirm
    3. GoldHEN loads plugins when the game process starts, so the game must
       be (re)started on the console.
    4. "Verify loaded": with ps4debug running, the game's memory map list is
       searched for the module name. Found = verified loaded.

  ps4debug ELF load (running game)
    1. requires ps4debug; locate the game PID; snapshot memory maps
    2. CMD_PROC_ELF; both status words must be CMD_SUCCESS
    3. snapshot maps again; new executable mappings confirm the load

Everything here is blocking. The GUI runs it in worker threads.
"""
from __future__ import annotations

import logging
import posixpath
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .compat import Method, Report
from .config import Config, GameProfile
from .game import GameState, detect_process, detect_via_ftp
from .history import History
from .net import goldhen
from .net.goldhen import GoldHENError, GoldHENFTP, PluginsIni
from .net.ps4debug import MapEntry, PS4Debug, PS4DebugError, PROT_EXEC

log = logging.getLogger(__name__)
Progress = Callable[[int, str], None]


class InjectError(Exception):
    pass


@dataclass
class ConsoleStatus:
    host: str
    reachable: bool = False
    open_ports: dict[str, bool] = field(default_factory=dict)
    goldhen: bool = False
    goldhen_detail: str = ""
    plugins_dir_ok: bool = False
    ps4debug_version: str = ""
    game: GameState = field(default_factory=GameState)
    errors: list[str] = field(default_factory=list)
    checked_at: str = ""

    @property
    def ps4debug(self) -> bool:
        return bool(self.ps4debug_version)


def _noop(_p: int, _m: str) -> None:
    pass


class Injector:
    def __init__(self, cfg: Config, profile: GameProfile, history: History | None = None):
        self.cfg = cfg
        self.profile = profile
        self.history = history or History(cfg.history_file)

    # -- helpers -----------------------------------------------------------
    @property
    def host(self) -> str:
        h = self.cfg.console.host.strip()
        if not h:
            raise InjectError("No PS4 IP address configured")
        return h

    def _ftp(self) -> GoldHENFTP:
        c = self.cfg.console
        f = GoldHENFTP(self.host, c.ftp_port, timeout=c.timeout)
        f.connect()
        return f

    def _dbg(self) -> PS4Debug:
        c = self.cfg.console
        d = PS4Debug(self.host, c.ps4debug_port, timeout=max(c.timeout, 10.0))
        d.connect()
        return d

    def _seed_game_state(self) -> GameState:
        """Best-effort FTP-based starting point for detect_process(), reused
        by verify_plugin_loaded()/inject_elf() so they benefit from the same
        title/version lookup probe() already does, instead of handing
        detect_process() a blank GameState(). Never raises: any failure here
        just means detect_process() falls back to its own on-demand,
        per-Title-ID FTP lookup (see game.py) when it needs confirmation."""
        try:
            if not goldhen.port_open(self.host, self.cfg.console.ftp_port, timeout=min(self.cfg.console.timeout, 2.0)):
                return GameState()
            ftp = self._ftp()
        except (InjectError, GoldHENError):
            return GameState()
        try:
            return detect_via_ftp(ftp, self.profile)
        except GoldHENError:
            return GameState()
        finally:
            ftp.close()

    def _notify(self, msg: str) -> None:
        if not self.cfg.ps4debug.notify:
            return
        try:
            with self._dbg() as d:
                d.notify(msg, self.cfg.ps4debug.notify_type)
        except PS4DebugError:
            pass

    # -- status ------------------------------------------------------------
    def probe(self, progress: Progress = _noop) -> ConsoleStatus:
        """Check reachability and GoldHEN/game status.

        BinLoader (port 9090) is deliberately NOT part of this probe, and
        never has been safe to include in it. Per this module's own
        documentation (net/goldhen.py) and GoldHEN's upstream README,
        BinLoader is marked experimental and its protocol is one-shot with
        no acknowledgement: "the client sends the whole payload and
        closes." A bare connect-and-disconnect health check (which is all
        port_open() does) is indistinguishable, from the console's side,
        from a real client that connected and sent zero bytes - so probing
        it the same way as the ordinary, persistent FTP/ps4debug/klog
        servers can consume or disrupt the single exchange GoldHEN expects,
        causing a genuine send_payload() moments later (or the next
        automatic refresh, since this probe also runs on a timer) to find
        nothing listening and fail with "Connection refused", even though
        BinLoader is enabled on the console. See send_payload() in
        net/goldhen.py for the one legitimate, user-initiated use of this
        port; it is never touched here.
        """
        c = self.cfg.console
        st = ConsoleStatus(host=self.host, checked_at=datetime.now().strftime("%H:%M:%S"))
        progress(5, "Probing ports")
        ports = {"ftp": c.ftp_port, "ps4debug": c.ps4debug_port, "klog": c.klog_port}
        st.open_ports = {k: goldhen.port_open(st.host, p, timeout=min(c.timeout, 2.0)) for k, p in ports.items()}
        st.reachable = any(st.open_ports.values())
        if not st.reachable:
            st.errors.append(f"No service answered on {st.host} (ports {', '.join(map(str, ports.values()))}; "
                             f"BinLoader :{c.binloader_port} is not probed, see below). "
                             "Is the PS4 on, jailbroken this boot, and on the same network?")
            return st

        progress(30, "Checking GoldHEN")
        ftp = None
        if st.open_ports["ftp"]:
            try:
                ftp = self._ftp()
                has_root = ftp.is_dir(self.cfg.goldhen.root)
                st.plugins_dir_ok = ftp.is_dir(self.cfg.goldhen.plugins_dir)
                st.goldhen = has_root
                st.goldhen_detail = (f"FTP :{c.ftp_port} up, {self.cfg.goldhen.root} present"
                                     if has_root else
                                     f"FTP :{c.ftp_port} answers but {self.cfg.goldhen.root} is missing "
                                     "(another FTP server, or GoldHEN not loaded)")
                st.goldhen_detail += (f"; BinLoader :{c.binloader_port} not probed (one-shot protocol - "
                                      "checked only when actually sending a payload)")
            except GoldHENError as e:
                st.errors.append(str(e))
                st.goldhen_detail = f"FTP error: {e}"
        else:
            st.goldhen_detail = "GoldHEN services not answering"

        progress(55, "Locating Black Ops II")
        if ftp is not None:
            try:
                st.game = detect_via_ftp(ftp, self.profile)
            except GoldHENError as e:
                st.errors.append(str(e))
            finally:
                ftp.close()

        progress(75, "Checking ps4debug")
        if st.open_ports["ps4debug"]:
            try:
                with self._dbg() as d:
                    st.ps4debug_version = d.version() or "unknown"
                    st.game = detect_process(d, self.profile, st.game, ftp_factory=self._ftp)
            except PS4DebugError as e:
                st.errors.append(f"ps4debug: {e}")
        progress(100, "Status updated")
        return st

    # -- ps4debug loading -------------------------------------------------
    def load_ps4debug(self, payload: Path, progress: Progress = _noop) -> str:
        c = self.cfg.console
        if goldhen.port_open(self.host, c.ps4debug_port, timeout=2.0):
            with self._dbg() as d:
                v = d.version()
            progress(100, f"ps4debug already running (v{v})")
            return v
        try:
            data = payload.read_bytes()
        except OSError as e:
            raise InjectError(f"cannot read {payload}: {e}") from e
        progress(10, f"Sending {payload.name} ({len(data):,} bytes) to BinLoader :{c.binloader_port}")
        try:
            goldhen.send_payload(self.host, data, c.binloader_port, timeout=c.timeout + 10)
        except GoldHENError as e:
            raise InjectError(str(e)) from e
        progress(40, f"Payload sent; waiting up to {self.cfg.ps4debug.wait_seconds:.0f}s for ps4debug on :{c.ps4debug_port}")
        deadline = time.monotonic() + self.cfg.ps4debug.wait_seconds
        last_err = ""
        while time.monotonic() < deadline:
            if goldhen.port_open(self.host, c.ps4debug_port, timeout=1.0):
                try:
                    with self._dbg() as d:
                        v = d.version()
                    progress(100, f"Verified: ps4debug v{v} is answering")
                    self.history.add("load_ps4debug", payload.name, True, f"ps4debug v{v}")
                    self._notify(f"bo2-injector: ps4debug v{v} connected")
                    return v
                except PS4DebugError as e:
                    last_err = str(e)
            time.sleep(1.0)
        self.history.add("load_ps4debug", payload.name, False, "port 744 never answered")
        raise InjectError("Payload was delivered but ps4debug never answered on port "
                          f"{c.ps4debug_port}. Wrong firmware build of ps4debug? {last_err}")

    # -- GoldHEN plugin ---------------------------------------------------
    def _plugin_remote(self, local: Path) -> str:
        return posixpath.join(self.cfg.goldhen.plugins_dir, local.name)

    def install_plugin(self, local: Path, data: bytes, title_id: str, report: Report,
                       progress: Progress = _noop) -> str:
        if report.blocked:
            raise InjectError("payload failed compatibility checks; refusing to install")
        if report.method is not Method.GOLDHEN_PLUGIN:
            raise InjectError("payload is not set up for the GoldHEN plugin method")
        if not title_id:
            raise InjectError("Title ID unknown: refresh status with the game installed first")
        remote = self._plugin_remote(local)
        ini_path = self.cfg.goldhen.plugins_ini
        ftp = self._ftp()
        try:
            progress(10, f"Ensuring {self.cfg.goldhen.plugins_dir} exists")
            ftp.mkdirs(self.cfg.goldhen.plugins_dir)
            progress(25, f"Uploading {local.name} -> {remote}")
            digest = ftp.write_verified(remote, data)
            progress(55, f"Upload verified (sha256 {digest[:16]}…)")

            old = ftp.try_read(ini_path) or b""
            if old:
                bak = f"{ini_path}.bak-{datetime.now():%Y%m%d-%H%M%S}"
                ftp.write_verified(bak, old)
                progress(65, f"Backed up plugins.ini -> {bak}")
            ini = PluginsIni.parse(old.decode("utf-8", errors="replace"))
            changed = ini.add_entry(title_id, remote)
            if changed:
                ftp.write_verified(ini_path, ini.render().encode())
            check = PluginsIni.parse((ftp.try_read(ini_path) or b"").decode("utf-8", errors="replace"))
            if not check.has_entry(title_id, remote):
                raise InjectError("plugins.ini did not contain the new entry after writing it")
            progress(85, f"plugins.ini: [{title_id}] {remote} " + ("added" if changed else "already present"))
        except GoldHENError as e:
            self.history.add("install_plugin", local.name, False, str(e), title_id)
            raise InjectError(str(e)) from e
        finally:
            ftp.close()
        msg = ("Installed and verified on disk. GoldHEN loads plugins when the game starts: "
               "close Black Ops II on the PS4 and launch it again, then press 'Verify loaded'. "
               "(Make sure 'Enable plugins' is on in the GoldHEN Plugins menu.)")
        self.history.add("install_plugin", local.name, True, f"{remote} in [{title_id}]", title_id, digest)
        progress(100, msg)
        return msg

    def verify_plugin_loaded(self, local_name: str, progress: Progress = _noop) -> tuple[bool, str]:
        stem = Path(local_name).stem.lower()
        progress(20, "Connecting to ps4debug")
        try:
            with self._dbg() as d:
                game = detect_process(d, self.profile, self._seed_game_state(), ftp_factory=self._ftp)
                if not game.running:
                    reason = (f" ({game.status_text}: {game.notes[-1]})" if game.title_mismatch and game.notes
                             else "")
                    return False, f"Black Ops II is not running (start it on the console, then verify){reason}"
                progress(60, f"Reading memory maps of PID {game.pid}")
                maps = d.process_maps(game.pid)
        except PS4DebugError as e:
            raise InjectError(f"ps4debug is required to verify a loaded plugin: {e}") from e
        hits = [m for m in maps if stem in m.name.lower()]
        if hits:
            regions = ", ".join(f"{m.name} {m.start:#x}-{m.end:#x} {m.prot_str}" for m in hits[:4])
            msg = f"VERIFIED: {local_name} is mapped in the game process ({regions})"
            self.history.add("verify_plugin", local_name, True, msg, game.title_id)
            self._notify(f"bo2-injector: {local_name} loaded")
            progress(100, msg)
            return True, msg
        msg = (f"{local_name} is NOT mapped in PID {game.pid} ({len(maps)} regions checked). "
               "Plugin not loaded: was the game restarted after installing? Are plugins enabled in GoldHEN?")
        self.history.add("verify_plugin", local_name, False, msg, game.title_id)
        progress(100, msg)
        return False, msg

    def uninstall_plugin(self, local_name: str, title_id: str, delete_file: bool,
                         progress: Progress = _noop) -> str:
        remote = posixpath.join(self.cfg.goldhen.plugins_dir, local_name)
        ini_path = self.cfg.goldhen.plugins_ini
        ftp = self._ftp()
        try:
            ini = PluginsIni.parse((ftp.try_read(ini_path) or b"").decode("utf-8", errors="replace"))
            removed = ini.remove_entry(title_id, remote) if title_id else False
            if removed:
                ftp.write_verified(ini_path, ini.render().encode())
            progress(50, "plugins.ini entry removed" if removed else "no plugins.ini entry to remove")
            if delete_file:
                try:
                    ftp.delete(remote)
                    progress(80, f"deleted {remote}")
                except GoldHENError as e:
                    progress(80, f"could not delete {remote}: {e}")
            check = PluginsIni.parse((ftp.try_read(ini_path) or b"").decode("utf-8", errors="replace"))
            if title_id and check.has_entry(title_id, remote):
                raise InjectError("entry still present in plugins.ini after removal")
        except GoldHENError as e:
            raise InjectError(str(e)) from e
        finally:
            ftp.close()
        msg = "Plugin disabled. Restart Black Ops II on the console to unload it from memory."
        self.history.add("uninstall_plugin", local_name, True, msg, title_id)
        progress(100, msg)
        return msg

    # -- ps4debug ELF ------------------------------------------------------
    def inject_elf(self, local: Path, data: bytes, report: Report, progress: Progress = _noop) -> str:
        if report.blocked:
            raise InjectError("payload failed compatibility checks; refusing to inject")
        if report.method is not Method.PS4DEBUG_ELF:
            raise InjectError("payload is not set up for the ps4debug ELF method")
        try:
            with self._dbg() as d:
                progress(10, "Locating game process")
                game = detect_process(d, self.profile, self._seed_game_state(), ftp_factory=self._ftp)
                if not game.running or game.pid is None:
                    reason = f" ({game.status_text}: {game.notes[-1]})" if game.title_mismatch and game.notes else ""
                    raise InjectError(f"Black Ops II is not running{reason}")
                before = d.process_maps(game.pid)
                progress(35, f"PID {game.pid}: {len(before)} regions before load; sending ELF ({len(data):,} bytes)")
                d.load_elf(game.pid, data)
                progress(70, "ps4debug reported CMD_SUCCESS; re-reading memory maps")
                time.sleep(0.5)
                after = d.process_maps(game.pid)
        except PS4DebugError as e:
            self.history.add("inject_elf", local.name, False, str(e))
            raise InjectError(str(e)) from e
        new = _new_regions(before, after)
        new_x = [m for m in new if m.prot & PROT_EXEC]
        if new_x:
            msg = (f"VERIFIED: ELF loaded into PID {game.pid}; {len(new_x)} new executable region(s) "
                   f"e.g. {new_x[0].start:#x}-{new_x[0].end:#x} {new_x[0].prot_str}")
            ok = True
            self._notify(f"bo2-injector: {local.name} injected")
        else:
            msg = (f"ps4debug accepted the ELF but no new executable region appeared in PID {game.pid} "
                   f"({len(new)} new regions total). Treat as NOT verified.")
            ok = False
        self.history.add("inject_elf", local.name, ok, msg, game.title_id, report.sha256)
        progress(100, msg)
        if not ok:
            raise InjectError(msg)
        return msg

    def reboot(self) -> None:
        with self._dbg() as d:
            d.reboot()
        self.history.add("reboot_console", "", True, "reboot command sent via ps4debug")


def _new_regions(before: list[MapEntry], after: list[MapEntry]) -> list[MapEntry]:
    seen = {(m.start, m.end, m.prot) for m in before}
    return [m for m in after if (m.start, m.end, m.prot) not in seen]
