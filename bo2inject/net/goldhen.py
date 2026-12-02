"""GoldHEN integration: only the interfaces GoldHEN actually documents.

From the GoldHEN README (github.com/GoldHEN/GoldHEN) feature list:
  * "FTP Server on 2121 port"
  * "BinLoader Server on 9090 port" (marked experimental upstream)
  * "Klog Server on 3232 port"
From the GoldHEN plugins repository README:
  * plugins live in /data/GoldHEN/plugins/
  * they are enabled in /data/GoldHEN/plugins.ini, in a [default] section or
    a per-title [CUSAxxxxx] section, one absolute path per line, ';' comments
  * plugins "hook into games before boot", i.e. they are loaded when the
    game process starts, not into an already-running game.

GoldHEN has no documented command protocol for querying its own version or
for touching another process. "GoldHEN detected" therefore means: the FTP
server answers AND the /data/GoldHEN directory exists on the console.
"""
from __future__ import annotations

import ftplib
import hashlib
import io
import posixpath
import socket
import time
from dataclasses import dataclass, field

DEFAULT_FTP_PORT = 2121
DEFAULT_BINLOADER_PORT = 9090
DEFAULT_KLOG_PORT = 3232


class GoldHENError(Exception):
    pass


def port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# BinLoader (TCP 9090): the client sends the whole payload and closes. There
# is no acknowledgement in the protocol, so callers must verify the result
# some other way (e.g. by connecting to the service the payload starts).
# ---------------------------------------------------------------------------
def send_payload(host: str, data: bytes, port: int = DEFAULT_BINLOADER_PORT,
                 timeout: float = 10.0) -> None:
    if not data:
        raise GoldHENError("payload is empty")
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.sendall(data)
            s.shutdown(socket.SHUT_WR)
    except OSError as e:
        raise GoldHENError(
            f"BinLoader at {host}:{port} not reachable ({e}). Enable 'BinLoader "
            "Server' in the GoldHEN menu on the console."
        ) from e


# ---------------------------------------------------------------------------
# FTP (TCP 2121)
# ---------------------------------------------------------------------------
class GoldHENFTP:
    """Thin, defensive wrapper over ftplib for GoldHEN's FTP server."""

    def __init__(self, host: str, port: int = DEFAULT_FTP_PORT, timeout: float = 10.0):
        self.host, self.port, self.timeout = host, port, timeout
        self._ftp: ftplib.FTP | None = None
        self.banner = ""

    def connect(self) -> None:
        ftp = ftplib.FTP()
        try:
            self.banner = ftp.connect(self.host, self.port, timeout=self.timeout)
            ftp.login()  # GoldHEN's server accepts anonymous login
            ftp.set_pasv(True)
        except (OSError, ftplib.Error, EOFError) as e:
            try:
                ftp.close()
            except Exception:  # noqa: BLE001
                pass
            raise GoldHENError(f"FTP {self.host}:{self.port} failed: {e}") from e
        self._ftp = ftp

    def close(self) -> None:
        if self._ftp is None:
            return
        try:
            self._ftp.quit()
        except Exception:  # noqa: BLE001
            try:
                self._ftp.close()
            except Exception:  # noqa: BLE001
                pass
        self._ftp = None

    @property
    def connected(self) -> bool:
        return self._ftp is not None

    def __enter__(self) -> "GoldHENFTP":
        # See PS4Debug.__enter__ for why this must not reconnect when the
        # caller already holds an open connection from a factory such as
        # Injector._ftp(): every `with self._ftp() as f:` in the app used
        # to open and immediately orphan a second FTP session otherwise.
        if not self.connected:
            self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _f(self) -> ftplib.FTP:
        if self._ftp is None:
            raise GoldHENError("FTP not connected")
        return self._ftp

    def _wrap(self, what: str, fn, *a):
        try:
            return fn(*a)
        except (OSError, EOFError) as e:
            self._ftp = None
            raise GoldHENError(f"{what}: connection lost ({e})") from e
        except ftplib.Error as e:
            raise GoldHENError(f"{what}: {e}") from e

    def is_dir(self, path: str) -> bool:
        f = self._f()
        try:
            old = f.pwd()
            f.cwd(path)
            f.cwd(old)
            return True
        except ftplib.error_perm:
            return False
        except (OSError, EOFError) as e:
            self._ftp = None
            raise GoldHENError(f"is_dir {path}: connection lost ({e})") from e

    def listdir(self, path: str) -> list[str]:
        names = self._wrap(f"NLST {path}", self._f().nlst, path)
        return [posixpath.basename(n.rstrip("/")) for n in names if n not in (".", "..")]

    def read(self, path: str, max_bytes: int = 64 * 1024 * 1024) -> bytes:
        buf = io.BytesIO()

        def sink(chunk: bytes) -> None:
            if buf.tell() + len(chunk) > max_bytes:
                raise GoldHENError(f"{path} larger than {max_bytes} bytes")
            buf.write(chunk)

        self._wrap(f"RETR {path}", self._f().retrbinary, f"RETR {path}", sink)
        return buf.getvalue()

    def try_read(self, path: str, max_bytes: int = 1024 * 1024) -> bytes | None:
        try:
            return self.read(path, max_bytes)
        except GoldHENError as e:
            if "connection lost" in str(e):
                raise
            return None

    def try_read_detail(self, path: str, max_bytes: int = 1024 * 1024) -> tuple[bytes | None, str]:
        """Same as try_read(), but also returns the FTP server's own error
        text (e.g. "550 No such file or directory" vs "550 Permission
        denied") instead of discarding it - callers that only ever saw a
        bare None couldn't tell "file genuinely absent here" (routine; a
        caller may probe several candidate paths) apart from "the server
        refused to let me read it" (worth surfacing to the user).
        """
        try:
            return self.read(path, max_bytes), ""
        except GoldHENError as e:
            if "connection lost" in str(e):
                raise
            return None, str(e)

    def write(self, path: str, data: bytes) -> None:
        self._wrap(f"STOR {path}", self._f().storbinary, f"STOR {path}", io.BytesIO(data))

    def write_verified(self, path: str, data: bytes) -> str:
        """Upload, read back, and compare SHA-256. Returns the hash."""
        self.write(path, data)
        back = self.read(path, max_bytes=len(data) + 1)
        want, got = hashlib.sha256(data).hexdigest(), hashlib.sha256(back).hexdigest()
        if want != got:
            raise GoldHENError(
                f"verification of {path} failed: uploaded {len(data)} bytes sha256={want[:16]}…, "
                f"read back {len(back)} bytes sha256={got[:16]}…"
            )
        return want

    def mkdirs(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        cur = ""
        for p in parts:
            cur += "/" + p
            if not self.is_dir(cur):
                self._wrap(f"MKD {cur}", self._f().mkd, cur)

    def delete(self, path: str) -> None:
        self._wrap(f"DELE {path}", self._f().delete, path)


# ---------------------------------------------------------------------------
# plugins.ini editing. We preserve every line we do not touch (comments,
# other sections, ordering) so we never clobber the user's existing setup.
# ---------------------------------------------------------------------------
@dataclass
class PluginsIni:
    lines: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> "PluginsIni":
        return cls(text.replace("\r\n", "\n").split("\n") if text else [])

    def render(self) -> str:
        out = "\n".join(self.lines)
        return out if out.endswith("\n") else out + "\n"

    @staticmethod
    def _section_name(line: str) -> str | None:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            return s[1:-1].strip()
        return None

    def sections(self) -> dict[str, list[str]]:
        cur, out = None, {}
        for line in self.lines:
            name = self._section_name(line)
            if name is not None:
                cur = name
                out.setdefault(cur, [])
                continue
            s = line.strip()
            if cur is not None and s and not s.startswith(";"):
                out[cur].append(s)
        return out

    def has_entry(self, section: str, path: str) -> bool:
        return path in self.sections().get(section, [])

    def add_entry(self, section: str, path: str) -> bool:
        if self.has_entry(section, path):
            return False
        idx = None
        for i, line in enumerate(self.lines):
            if self._section_name(line) == section:
                idx = i
                break
        if idx is None:
            while self.lines and not self.lines[-1].strip():
                self.lines.pop()
            if self.lines:
                self.lines.append("")
            self.lines += [f"[{section}]", path]
            return True
        # insert after the last non-blank line of that section
        j = idx + 1
        last = idx
        while j < len(self.lines) and self._section_name(self.lines[j]) is None:
            if self.lines[j].strip():
                last = j
            j += 1
        self.lines.insert(last + 1, path)
        return True

    def remove_entry(self, section: str, path: str) -> bool:
        cur, removed, out = None, False, []
        for line in self.lines:
            name = self._section_name(line)
            if name is not None:
                cur = name
            elif cur == section and line.strip() == path:
                removed = True
                continue
            out.append(line)
        self.lines = out
        return removed


def wait_for(predicate, timeout: float, interval: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False
