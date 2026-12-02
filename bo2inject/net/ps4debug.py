"""Client for the ps4debug network protocol (TCP port 744).

ps4debug is a third-party homebrew payload, NOT part of GoldHEN. GoldHEN
exposes no documented API for reading/writing another process's memory, so
anything that needs live process access (listing processes, reading a game's
memory maps, loading an ELF into a running game) goes through ps4debug.

Every constant and packet layout below is taken from the upstream sources:
  - jogolden/ps4debug  debugger/include/protocol.h        (constants, sizes)
  - jogolden/ps4debug  libdebug/csharp/PS4DBG*.cs          (call sequences)
ps4debug-NG (the fork that supports FW 14.02) keeps the same wire protocol
for these commands. The version string is checked on connect.

Wire format (little-endian, packed):
  request  = cmd_packet{u32 magic=0xFFAABBCC, u32 cmd, u32 datalen} + body[datalen]
             (+ bulk data for WRITE/ELF/NOTIFY)
  response = u32 status (0x80000000 == success) + command-specific data
  CMD_VERSION is the exception: it returns u32 length + ASCII, no status.
"""
from __future__ import annotations

import socket
import struct
from dataclasses import dataclass

DEFAULT_PORT = 744
PACKET_MAGIC = 0xFFAABBCC

CMD_VERSION = 0xBD000001
CMD_PROC_LIST = 0xBDAA0001
CMD_PROC_READ = 0xBDAA0002
CMD_PROC_WRITE = 0xBDAA0003
CMD_PROC_MAPS = 0xBDAA0004
CMD_PROC_INTALL = 0xBDAA0005
CMD_PROC_CALL = 0xBDAA0006
CMD_PROC_ELF = 0xBDAA0007
CMD_PROC_INFO = 0xBDAA000A
CMD_PROC_ALLOC = 0xBDAA000B
CMD_PROC_FREE = 0xBDAA000C
CMD_CONSOLE_REBOOT = 0xBDDD0001
CMD_CONSOLE_END = 0xBDDD0002
CMD_CONSOLE_NOTIFY = 0xBDDD0004

STATUS_SUCCESS = 0x80000000
STATUS_NAMES = {
    0x80000000: "CMD_SUCCESS",
    0xF0000001: "CMD_ERROR",
    0xF0000002: "CMD_TOO_MUCH_DATA",
    0xF0000003: "CMD_DATA_NULL",
    0xF0000004: "CMD_ALREADY_DEBUG",
    0xF0000005: "CMD_INVALID_INDEX",
}

PROC_LIST_ENTRY_SIZE = 36  # char name[32]; i32 pid
PROC_MAP_ENTRY_SIZE = 58  # char name[32]; u64 start; u64 end; u64 offset; u16 prot
PROC_INFO_SIZE = 188  # i32 pid; name[40]; path[64]; titleid[16]; contentid[64]

# Upper bounds that keep a corrupt/hostile reply (or a caller bug) from
# making us allocate GBs or hang on a single read/write.
MAX_LIST_ENTRIES = 4096
MAX_MAP_ENTRIES = 65536
MAX_VERSION_LEN = 256
MAX_RW_LENGTH = 128 * 1024 * 1024  # a single PROC_READ/WRITE/ALLOC request

PROT_READ, PROT_WRITE, PROT_EXEC = 1, 2, 4


class PS4DebugError(Exception):
    """Protocol, status or transport failure talking to ps4debug."""


@dataclass(frozen=True)
class ProcessEntry:
    pid: int
    name: str


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    name: str
    path: str
    title_id: str
    content_id: str


@dataclass(frozen=True)
class MapEntry:
    name: str
    start: int
    end: int
    offset: int
    prot: int

    @property
    def size(self) -> int:
        return self.end - self.start

    @property
    def prot_str(self) -> str:
        return "".join(
            c if self.prot & bit else "-"
            for c, bit in (("r", PROT_READ), ("w", PROT_WRITE), ("x", PROT_EXEC))
        )


def _cstr(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("ascii", errors="replace")


class PS4Debug:
    """Synchronous ps4debug client. Not thread-safe: use one per worker."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout: float = 10.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None

    # -- transport ---------------------------------------------------------
    def connect(self) -> None:
        try:
            s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            raise PS4DebugError(f"cannot connect to ps4debug at {self.host}:{self.port}: {e}") from e
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(self.timeout)
        self._sock = s

    def close(self) -> None:
        """Send CMD_CONSOLE_END (ps4debug's polite disconnect) and close."""
        if self._sock is None:
            return
        try:
            self._send_cmd(CMD_CONSOLE_END)
        except Exception:  # noqa: BLE001 - closing must never raise
            pass
        try:
            self._sock.close()
        finally:
            self._sock = None

    def __enter__(self) -> "PS4Debug":
        # Callers that already hold an open PS4Debug from a factory such as
        # Injector._dbg() (which connects before returning it) and then use
        # it in a `with` block must not reconnect here: doing so used to
        # open a second TCP socket on every single `with self._dbg() as d:`
        # across the app and silently drop the reference to the first one
        # (never sending CMD_CONSOLE_END, an ungraceful disconnect) instead
        # of reusing the one connection that was already made.
        if not self.connected:
            self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def _require(self) -> socket.socket:
        if self._sock is None:
            raise PS4DebugError("not connected to ps4debug")
        return self._sock

    def _sendall(self, data: bytes) -> None:
        try:
            self._require().sendall(data)
        except OSError as e:
            self._drop()
            raise PS4DebugError(f"send failed (console disconnected?): {e}") from e

    def _recv_exact(self, n: int) -> bytes:
        sock = self._require()
        buf = bytearray()
        try:
            while len(buf) < n:
                chunk = sock.recv(min(8192, n - len(buf)))
                if not chunk:
                    raise PS4DebugError("connection closed by console")
                buf += chunk
        except OSError as e:
            self._drop()
            raise PS4DebugError(f"receive failed (console disconnected?): {e}") from e
        return bytes(buf)

    def _drop(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None

    def _send_cmd(self, cmd: int, body: bytes = b"") -> None:
        self._sendall(struct.pack("<III", PACKET_MAGIC, cmd, len(body)) + body)

    def _check_status(self, what: str) -> None:
        (status,) = struct.unpack("<I", self._recv_exact(4))
        if status != STATUS_SUCCESS:
            name = STATUS_NAMES.get(status, "unknown")
            raise PS4DebugError(f"{what} failed: status 0x{status:08X} ({name})")

    def _recv_u32(self) -> int:
        return struct.unpack("<I", self._recv_exact(4))[0]

    # -- commands ----------------------------------------------------------
    def version(self) -> str:
        self._send_cmd(CMD_VERSION)
        length = self._recv_u32()
        if length > MAX_VERSION_LEN:
            raise PS4DebugError(f"implausible version length {length}: not a ps4debug server?")
        return _cstr(self._recv_exact(length))

    def process_list(self) -> list[ProcessEntry]:
        self._send_cmd(CMD_PROC_LIST)
        self._check_status("PROC_LIST")
        count = self._recv_u32()
        if count > MAX_LIST_ENTRIES:
            raise PS4DebugError(f"implausible process count {count}")
        raw = self._recv_exact(count * PROC_LIST_ENTRY_SIZE)
        out = []
        for i in range(count):
            e = raw[i * PROC_LIST_ENTRY_SIZE:(i + 1) * PROC_LIST_ENTRY_SIZE]
            out.append(ProcessEntry(pid=struct.unpack_from("<i", e, 32)[0], name=_cstr(e[:32])))
        return out

    def process_info(self, pid: int) -> ProcessInfo:
        self._send_cmd(CMD_PROC_INFO, struct.pack("<i", pid))
        self._check_status("PROC_INFO")
        r = self._recv_exact(PROC_INFO_SIZE)
        return ProcessInfo(
            pid=struct.unpack_from("<i", r, 0)[0],
            name=_cstr(r[4:44]),
            path=_cstr(r[44:108]),
            title_id=_cstr(r[108:124]),
            content_id=_cstr(r[124:188]),
        )

    def process_maps(self, pid: int) -> list[MapEntry]:
        self._send_cmd(CMD_PROC_MAPS, struct.pack("<i", pid))
        self._check_status("PROC_MAPS")
        count = self._recv_u32()
        if count > MAX_MAP_ENTRIES:
            raise PS4DebugError(f"implausible map count {count}")
        raw = self._recv_exact(count * PROC_MAP_ENTRY_SIZE)
        out = []
        for i in range(count):
            e = raw[i * PROC_MAP_ENTRY_SIZE:(i + 1) * PROC_MAP_ENTRY_SIZE]
            start, end, off = struct.unpack_from("<QQQ", e, 32)
            (prot,) = struct.unpack_from("<H", e, 56)
            out.append(MapEntry(_cstr(e[:32]), start, end, off, prot))
        return out

    def read_memory(self, pid: int, address: int, length: int) -> bytes:
        if not 0 < length <= MAX_RW_LENGTH:
            raise PS4DebugError(f"refusing PROC_READ of {length} bytes (limit {MAX_RW_LENGTH})")
        self._send_cmd(CMD_PROC_READ, struct.pack("<iQI", pid, address, length))
        self._check_status("PROC_READ")
        return self._recv_exact(length)

    def write_memory(self, pid: int, address: int, data: bytes) -> None:
        if not 0 < len(data) <= MAX_RW_LENGTH:
            raise PS4DebugError(f"refusing PROC_WRITE of {len(data)} bytes (limit {MAX_RW_LENGTH})")
        self._send_cmd(CMD_PROC_WRITE, struct.pack("<iQI", pid, address, len(data)))
        self._check_status("PROC_WRITE (header)")
        self._sendall(data)
        self._check_status("PROC_WRITE (data)")

    def alloc(self, pid: int, length: int) -> int:
        """CMD_PROC_ALLOC. Upstream client documents the memory as RWX.
        The server does not report failures (it always sends CMD_SUCCESS),
        so a zero address is treated as failure and callers must verify."""
        if not 0 < length <= MAX_RW_LENGTH:
            raise PS4DebugError(f"refusing PROC_ALLOC of {length} bytes (limit {MAX_RW_LENGTH})")
        self._send_cmd(CMD_PROC_ALLOC, struct.pack("<iI", pid, length))
        self._check_status("PROC_ALLOC")
        (addr,) = struct.unpack("<Q", self._recv_exact(8))
        if addr == 0:
            raise PS4DebugError("PROC_ALLOC returned a NULL address")
        return addr

    def install_rpc(self, pid: int) -> int:
        """CMD_PROC_INTALL (0xBDAA0005): installs ps4debug's RPC stub in
        `pid` and returns its address, required before call(). Packet
        layout (request: struct cmd_proc_install_packet { u32 pid }, 4
        bytes; response: struct cmd_proc_install_response { u64 rpcstub },
        8 bytes) verified against a0zhar/ps4debug's debugger/include/
        protocol.h and debugger/source/proc.c - the same source family
        this module's other commands are already verified against (see
        module docstring), not invented here.
        """
        self._send_cmd(CMD_PROC_INTALL, struct.pack("<I", pid))
        self._check_status("PROC_INTALL")
        (stub,) = struct.unpack("<Q", self._recv_exact(8))
        if stub == 0:
            raise PS4DebugError("PROC_INTALL returned a NULL RPC stub")
        return stub

    def call(self, pid: int, rpc_stub: int, rip: int, rdi: int = 0, rsi: int = 0, rdx: int = 0,
             rcx: int = 0, r8: int = 0, r9: int = 0) -> int:
        """CMD_PROC_CALL (0xBDAA0006): calls the function at `rip` in `pid`
        with up to 6 integer/pointer arguments passed exactly as the SysV
        AMD64 ABI would (rdi, rsi, rdx, rcx, r8, r9, in that order), and
        returns rax. Requires install_rpc() first. Packet layout (request:
        struct cmd_proc_call_packet { u32 pid; u64 rpcstub; u64 rpc_rip;
        u64 rpc_rdi; u64 rpc_rsi; u64 rpc_rdx; u64 rpc_rcx; u64 rpc_r8;
        u64 rpc_r9; }, 68 bytes; response: struct cmd_proc_call_response
        { u32 pid; u64 rpc_rax; }, 12 bytes) verified against
        a0zhar/ps4debug's protocol.h/proc.c, same as install_rpc() above.

        This runs arbitrary code the console already has mapped (no code
        of ours is injected) with caller-supplied arguments - use it only
        to call a function whose address and calling convention are
        independently known, and always validate whatever it returns
        before trusting it (see gsc_inject.py's use of this).
        """
        body = struct.pack("<IQQQQQQQQ", pid, rpc_stub, rip, rdi, rsi, rdx, rcx, r8, r9)
        self._send_cmd(CMD_PROC_CALL, body)
        self._check_status("PROC_CALL")
        _pid, rax = struct.unpack("<IQ", self._recv_exact(12))
        return rax

    def free(self, pid: int, address: int, length: int) -> None:
        """CMD_PROC_FREE. Upstream never reports failure."""
        self._send_cmd(CMD_PROC_FREE, struct.pack("<iQI", pid, address, length))
        self._check_status("PROC_FREE")

    def load_elf(self, pid: int, elf: bytes) -> None:
        """CMD_PROC_ELF: ps4debug maps the ELF into `pid` and starts it."""
        self._send_cmd(CMD_PROC_ELF, struct.pack("<iI", pid, len(elf)))
        self._check_status("PROC_ELF (header)")
        self._sendall(elf)
        self._check_status("PROC_ELF (load)")

    def notify(self, message: str, message_type: int = 222) -> None:
        raw = message.encode("ascii", errors="replace") + b"\0"
        self._send_cmd(CMD_CONSOLE_NOTIFY, struct.pack("<iI", message_type, len(raw)))
        self._sendall(raw)
        self._check_status("CONSOLE_NOTIFY")

    def reboot(self) -> None:
        """Reboots the console. No status is returned; connection is dead after."""
        self._send_cmd(CMD_CONSOLE_REBOOT)
        self._drop()
