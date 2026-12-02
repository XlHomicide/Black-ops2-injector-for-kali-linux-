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


def build_t6(body_len: int = 0x1F00, endian: str = "little", exports: int = 3, seed: int = 1) -> bytes:
    """A structurally valid T6 gscobj (header per gsc-tool's assembler)."""
    e = "<" if endian == "little" else ">"
    cseg = 0x40
    cs_size = body_len // 2
    strfix = cseg + cs_size
    exp = strfix + 0x40
    imp = exp + exports * 0x10
    end = 0x40 + body_len
    hdr = b"\x80GSC\r\n\x00\x06" + struct.pack(e + "10I6H3B", 0, 0x40, 0x40, cseg, strfix, exp, imp,
                                                   end, end, cs_size, 0, 2, exports, 4, 0, 0, 0, 0, 0)
    hdr = hdr.ljust(0x40, b"\0")
    body = bytes((i * 31 + seed) & 0xFF for i in range(body_len))
    return hdr + body


class SimMemory:
    def __init__(self):
        self.regions: list[list] = []  # [name, start, bytearray, prot]
        self.next_alloc = 0x700000000

    def add(self, name: str, start: int, size: int, prot: int) -> bytearray:
        buf = bytearray(size)
        self.regions.append([name, start, buf, prot])
        return buf

    def _find(self, addr: int, n: int):
        for r in self.regions:
            if r[1] <= addr and addr + n <= r[1] + len(r[2]):
                return r
        return None

    def read(self, addr: int, n: int) -> bytes | None:
        r = self._find(addr, n)
        if r is None or not r[3] & 1:
            return None
        o = addr - r[1]
        return bytes(r[2][o:o + n])

    def write(self, addr: int, data: bytes) -> bool:
        r = self._find(addr, len(data))
        if r is None:
            return False
        o = addr - r[1]
        r[2][o:o + len(data)] = data
        return True

    def alloc(self, n: int) -> int:
        a = self.next_alloc
        self.next_alloc += (n + 0xFFFFF) & ~0xFFFFF
        self.add("anon_alloc", a, n, 7)
        return a


TARGET = "maps/mp/gametypes/_clientids.gsc"
NAME_ADDR = 0x200123457
ASSET_ADDR = 0x200300000
ORIG_BUF = 0x300080000


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SimConsole:
    def __init__(self, game_running=True, version="01.11", ps4debug_running=False, goldhen=True,
                game_process_name="eboot.bin"):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.game_running = game_running
        self.game_process_name = game_process_name
        self.version = version
        self.goldhen = goldhen
        self.game_pid = GAME_PID
        self.loaded_modules: list[str] = []
        self.injected_regions: list[tuple[int, int, int]] = []
        # DB_FindXAssetHeader RPC simulation (see gsc_inject.py
        # _find_via_db_lookup): a fake, fixed "function address" tests can
        # point the signature scan at, an RPC stub address, and a
        # name -> asset-record-address map simulating what the real engine
        # function would do - looking up the record for the name it's
        # called with. Nothing is executed; CMD_PROC_CALL below just reads
        # the name from the caller-allocated buffer and returns whatever
        # was registered for it (or 0), so install_rpc()/call()'s wire
        # protocol is exercised honestly without an actual x86 interpreter.
        self.rpc_stub = 0x600000000
        self.db_records: dict[bytes, int] = {}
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
        self._build_memory()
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

    def _build_memory(self, endian: str = "little") -> None:
        m = self.mem = SimMemory()
        m.add("eboot.bin", 0x400000, 0x10000, 5)
        # Fully backed (unlike eboot.bin above, which deliberately declares
        # a much larger map span than its real backing - see its own
        # comment elsewhere) executable region for signature-scan tests
        # (GscInjector._find_db_function): big enough for one real
        # 256 KB chunk read to succeed outright.
        m.add("codesig_test", 0x500000, 0x40000, 5)
        heap = m.add("heap", 0x200000000, 4 * 1024 * 1024, 3)
        zone = m.add("zone", 0x300000000, 4 * 1024 * 1024, 3)
        m.add("guard", 0x380000000, 0x10000, 0)  # unreadable
        name = TARGET.encode() + b"\0"
        o = NAME_ADDR - 0x200000000
        heap[o:o + len(name)] = name
        # decoy: an aligned pointer to the name with no script buffer near it
        struct.pack_into("<Q", heap, 0x10000, NAME_ADDR)
        # decoy 2: same name string elsewhere, pointer to it next to a bogus pointer
        heap[0x20003:0x20003 + len(name)] = name
        struct.pack_into("<QIIQ", heap, 0x30000, 0x200020003, 0x50, 0, 0x200000100)
        self.orig_script = build_t6(endian=endian)
        zo = ORIG_BUF - 0x300000000
        zone[zo:zo + len(self.orig_script)] = self.orig_script
        # the real ScriptParseTree-like header: name ptr, u32 len, pad, buffer ptr
        struct.pack_into("<QIIQ", heap, ASSET_ADDR - 0x200000000, NAME_ADDR, len(self.orig_script), 0, ORIG_BUF)

    def asset_state(self) -> tuple[int, int]:
        raw = self.mem.read(ASSET_ADDR, 24)
        return struct.unpack_from("<I", raw, 8)[0], struct.unpack_from("<Q", raw, 16)[0]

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
        self.game_pid += 1
        self._build_memory()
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
        m += [(n, st, st + len(b), p) for n, st, b, p in self.mem.regions if n != "eboot.bin"]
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
                            procs.append((self.game_process_name, self.game_pid))
                        out = b"".join(n.encode().ljust(32, b"\0") + struct.pack("<i", p) for n, p in procs)
                        c.sendall(u32(OK) + u32(len(procs)) + out)
                    elif cmd == 0xBDAA000A:
                        (pid,) = struct.unpack("<i", body)
                        if pid == self.game_pid and self.game_running:
                            info = (struct.pack("<i", pid) + self.game_process_name.encode().ljust(40, b"\0") +
                                    f"/app0/{self.game_process_name}".encode().ljust(64, b"\0") + TID.encode().ljust(16, b"\0") +
                                    f"UP0002-{TID}_00-BO2".encode().ljust(64, b"\0"))
                            c.sendall(u32(OK) + info)
                        else:
                            info = struct.pack("<i", pid) + b"\0" * 184
                            c.sendall(u32(OK) + info)
                    elif cmd == 0xBDAA0004:
                        (pid,) = struct.unpack("<i", body)
                        if pid != self.game_pid or not self.game_running:
                            c.sendall(u32(ERR))
                            continue
                        maps = self._maps()
                        out = b"".join(n.encode().ljust(32, b"\0") + struct.pack("<QQQH", s, e, 0, p)
                                       for n, s, e, p in maps)
                        c.sendall(u32(OK) + u32(len(maps)) + out)
                    elif cmd == 0xBDAA0002:  # PROC_READ
                        pid, addr, n = struct.unpack("<iQI", body)
                        data = self.mem.read(addr, n) if pid == self.game_pid and self.game_running else None
                        c.sendall(u32(OK) + data if data is not None else u32(ERR))
                    elif cmd == 0xBDAA0003:  # PROC_WRITE
                        pid, addr, n = struct.unpack("<iQI", body)
                        if pid != self.game_pid or not self.game_running or self.mem._find(addr, n) is None:
                            c.sendall(u32(ERR))
                            continue
                        c.sendall(u32(OK))
                        self.mem.write(addr, rx(n))
                        c.sendall(u32(OK))
                    elif cmd == 0xBDAA000B:  # PROC_ALLOC
                        pid, n = struct.unpack("<iI", body)
                        a = self.mem.alloc(n) if pid == self.game_pid and self.game_running else 0
                        c.sendall(u32(OK) + struct.pack("<Q", a))
                    elif cmd == 0xBDAA000C:  # PROC_FREE
                        c.sendall(u32(OK))
                    elif cmd == 0xBDAA0005:  # PROC_INTALL
                        c.sendall(u32(OK) + struct.pack("<Q", self.rpc_stub))
                    elif cmd == 0xBDAA0006:  # PROC_CALL
                        (pid, rpcstub, rip, rdi, rsi, rdx, rcx, r8, r9) = struct.unpack("<IQQQQQQQQ", body)
                        result = 0
                        if rip and rdi == 49:
                            raw = b""
                            for n in (256, 128, 64, 32, 16):
                                raw = self.mem.read(rsi, n) or b""
                                if raw:
                                    break
                            name = raw.split(b"\0", 1)[0] + b"\0"
                            result = self.db_records.get(name, 0)
                        c.sendall(u32(OK) + struct.pack("<IQ", pid, result))
                    elif cmd == 0xBDAA0007:
                        pid, size = struct.unpack("<iI", body)
                        if pid != self.game_pid or not self.game_running:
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
