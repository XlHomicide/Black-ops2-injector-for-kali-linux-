"""Simulated PS4 for tests and UI demos. NOT a real console.

  * FTP (pyftpdlib) over a temp dir laid out like the PS4 filesystem
  * BinLoader: accepts a payload; if it starts with b"SIMPS4DBG" it starts
    the simulated ps4debug server (like sending ps4debug.bin would)
  * ps4debug: implements the subset of the real wire protocol we use
    (VERSION, PROC_LIST, PROC_INFO, PROC_MAPS, PROC_ELF, CONSOLE_NOTIFY,
    CONSOLE_END, CONSOLE_REBOOT), with independent code from the client.

Run standalone:  python tests/sim_console.py   (prints the ports)
"""
from __future__ import annotations

import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bo2inject.formats import sfo  # noqa: E402

from pyftpdlib.authorizers import DummyAuthorizer  # noqa: E402
from pyftpdlib.handlers import FTPHandler  # noqa: E402
from pyftpdlib.servers import ThreadedFTPServer  # noqa: E402

MAGIC = 0xFFAABBCC
OK = 0x80000000
ERR = 0xF0000001
TID = "CUSA57548"
GAME_PID = 77


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SimConsole:
    def __init__(self, game_running=True, version="01.11", ps4debug_running=False, goldhen=True):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.game_running = game_running
        self.version = version
        self.goldhen = goldhen
        self.loaded_modules: list[str] = []
        self.injected_regions: list[tuple[int, int, int]] = []
        self.notifications: list[str] = []
        self.payloads: list[bytes] = []
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._dbg_sock: socket.socket | None = None
        self.ftp_port = _free_port()
        self.binloader_port = _free_port()
        self.ps4debug_port = _free_port()
        self.klog_port = _free_port()
        self._layout()
        self._start_ftp()
        self._start_binloader()
        if ps4debug_running:
            self.start_ps4debug()

    # ------------------------------------------------------------------ fs --
    def _layout(self) -> None:
        r = self.root
        if self.goldhen:
            (r / "data/GoldHEN/plugins").mkdir(parents=True)
            (r / "data/GoldHEN/plugins.ini").write_text("; existing user config\n[default]\n/data/GoldHEN/plugins/game_patch.prx\n")
        (r / f"user/app/{TID}").mkdir(parents=True)
        meta = r / f"system_data/priv/appmeta/{TID}"
        meta.mkdir(parents=True)
        (meta / "param.sfo").write_bytes(sfo.build({"TITLE": "Call of Duty®: Black Ops II", "TITLE_ID": TID,
                                                    "APP_VER": "01.00", "CONTENT_ID": f"UP0002-{TID}_00-BO2"}))
        (r / "user/app/CUSA00001").mkdir(parents=True)
        (r / "system_data/priv/appmeta/CUSA00001").mkdir(parents=True)
        (r / "system_data/priv/appmeta/CUSA00001/param.sfo").write_bytes(sfo.build({"TITLE": "Other Game", "APP_VER": "01.00"}))
        (r / "mnt/sandbox/pfsmnt").mkdir(parents=True)
        self.set_running(self.game_running)

    def set_running(self, running: bool) -> None:
        self.game_running = running
        base = self.root / "mnt/sandbox/pfsmnt"
        for m in ("app0", "patch0"):
            d = base / f"{TID}-{m}/sce_sys"
            if running:
                d.mkdir(parents=True, exist_ok=True)
                ver = "01.00" if m == "app0" else self.version
                (d / "param.sfo").write_bytes(sfo.build({"TITLE": "Call of Duty®: Black Ops II", "TITLE_ID": TID,
                                                         "APP_VER": ver, "CONTENT_ID": f"UP0002-{TID}_00-BO2"}))
            elif d.exists():
                for f in d.iterdir():
                    f.unlink()
                d.rmdir()
                d.parent.rmdir()

    def restart_game(self) -> None:
        """Emulate GoldHEN loading plugins listed for TID/[default] at game boot."""
        self.set_running(True)
        self.loaded_modules = []
        ini = self.root / "data/GoldHEN/plugins.ini"
        sect = None
        for line in ini.read_text().splitlines() if ini.exists() else []:
            s = line.strip()
            if s.startswith("["):
                sect = s[1:-1]
            elif s and not s.startswith(";") and sect in (TID, "default"):
                if (self.root / s.lstrip("/")).exists():
                    self.loaded_modules.append(Path(s).name)

    # ----------------------------------------------------------------- ftp --
    def _start_ftp(self) -> None:
        auth = DummyAuthorizer()
        auth.add_anonymous(str(self.root), perm="elradfmwMT")
        handler = type("H", (FTPHandler,), {"authorizer": auth, "banner": "SimConsole FTP"})
        import logging
        logging.getLogger("pyftpdlib").setLevel(logging.WARNING)
        self.ftp = ThreadedFTPServer(("127.0.0.1", self.ftp_port), handler)
        t = threading.Thread(target=self.ftp.serve_forever, kwargs={"timeout": 0.2, "handle_exit": False}, daemon=True)
        t.start()
        self._threads.append(t)

    # ----------------------------------------------------------- binloader --
    def _start_binloader(self) -> None:
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.binloader_port))
        srv.listen(4)
        srv.settimeout(0.2)
        self._bin_sock = srv

        def loop():
            while not self._stop.is_set():
                try:
                    c, _ = srv.accept()
                except (socket.timeout, OSError):
                    continue
                data = b""
                with c:
                    c.settimeout(2)
                    try:
                        while chunk := c.recv(65536):
                            data += chunk
                    except OSError:
                        pass
                self.payloads.append(data)
                if data.startswith(b"SIMPS4DBG"):
                    threading.Timer(0.5, self.start_ps4debug).start()

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        self._threads.append(t)

    # ------------------------------------------------------------ ps4debug --
    def start_ps4debug(self) -> None:
        if self._dbg_sock is not None:
            return
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.ps4debug_port))
        srv.listen(4)
        srv.settimeout(0.2)
        self._dbg_sock = srv

        def loop():
            while not self._stop.is_set():
                try:
                    c, _ = srv.accept()
                except (socket.timeout, OSError):
                    continue
                threading.Thread(target=self._dbg_client, args=(c,), daemon=True).start()

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        self._threads.append(t)

    def _maps(self) -> list[tuple[str, int, int, int]]:
        m = [("eboot.bin", 0x400000, 0x2400000, 5), ("eboot.bin", 0x2400000, 0x2800000, 3),
             ("libkernel.sprx", 0x800000000, 0x800040000, 5)]
        base = 0x900000000
        for i, mod in enumerate(self.loaded_modules):
            m.append((mod, base + i * 0x100000, base + i * 0x100000 + 0x20000, 5))
        for s, e, p in self.injected_regions:
            m.append(("anon", s, e, p))
        return m

    def _dbg_client(self, c: socket.socket) -> None:
        def rx(n):
            b = b""
            while len(b) < n:
                ch = c.recv(n - len(b))
                if not ch:
                    raise ConnectionError
                b += ch
            return b

        def u32(v):
            return struct.pack("<I", v)

        with c:
            try:
                while True:
                    magic, cmd, ln = struct.unpack("<III", rx(12))
                    if magic != MAGIC:
                        return
                    body = rx(ln) if ln else b""
                    if cmd == 0xBD000001:
                        v = b"1.3.4-sim"
                        c.sendall(u32(len(v)) + v)
                    elif cmd == 0xBDAA0001:
                        procs = [("SceShellUI", 50), ("SceSysCore", 2)]
                        if self.game_running:
                            procs.append(("eboot.bin", GAME_PID))
                        out = b"".join(n.encode().ljust(32, b"\0") + struct.pack("<i", p) for n, p in procs)
                        c.sendall(u32(OK) + u32(len(procs)) + out)
                    elif cmd == 0xBDAA000A:
                        (pid,) = struct.unpack("<i", body)
                        if pid == GAME_PID and self.game_running:
                            info = (struct.pack("<i", pid) + b"eboot.bin".ljust(40, b"\0") +
                                    b"/app0/eboot.bin".ljust(64, b"\0") + TID.encode().ljust(16, b"\0") +
                                    f"UP0002-{TID}_00-BO2".encode().ljust(64, b"\0"))
                            c.sendall(u32(OK) + info)
                        else:
                            info = struct.pack("<i", pid) + b"\0" * 184
                            c.sendall(u32(OK) + info)
                    elif cmd == 0xBDAA0004:
                        (pid,) = struct.unpack("<i", body)
                        if pid != GAME_PID or not self.game_running:
                            c.sendall(u32(ERR))
                            continue
                        maps = self._maps()
                        out = b"".join(n.encode().ljust(32, b"\0") + struct.pack("<QQQH", s, e, 0, p)
                                       for n, s, e, p in maps)
                        c.sendall(u32(OK) + u32(len(maps)) + out)
                    elif cmd == 0xBDAA0007:
                        pid, size = struct.unpack("<iI", body)
                        if pid != GAME_PID or not self.game_running:
                            c.sendall(u32(ERR))
                            continue
                        c.sendall(u32(OK))
                        elf = rx(size)
                        if elf[:4] == b"\x7fELF":
                            base = 0xA00000000 + len(self.injected_regions) * 0x100000
                            self.injected_regions.append((base, base + 0x10000, 5))
                            c.sendall(u32(OK))
                        else:
                            c.sendall(u32(ERR))
                    elif cmd == 0xBDDD0004:
                        _t, size = struct.unpack("<iI", body)
                        self.notifications.append(rx(size).rstrip(b"\0").decode())
                        c.sendall(u32(OK))
                    elif cmd == 0xBDDD0002:
                        return
                    elif cmd == 0xBDDD0001:
                        self.rebooted = True
                        return
                    else:
                        c.sendall(u32(ERR))
            except (ConnectionError, OSError):
                return

    def stop_ps4debug(self) -> None:
        if self._dbg_sock:
            self._dbg_sock.close()
            self._dbg_sock = None

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self.ftp.close_all()
        self._bin_sock.close()
        self.stop_ps4debug()
        for t in self._threads:
            t.join(timeout=2)
        self.tmp.cleanup()


if __name__ == "__main__":
    sim = SimConsole(ps4debug_running="--dbg" in sys.argv)
    print(f"host=127.0.0.1 ftp_port={sim.ftp_port} binloader_port={sim.binloader_port} "
          f"ps4debug_port={sim.ps4debug_port} klog_port={sim.klog_port}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        sim.close()
