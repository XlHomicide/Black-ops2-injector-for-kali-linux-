"""DeadOps file-drop loader (an alternative to the direct-memory-patch
method in gsc_inject.py).

DeadOps (github.com/ItsJokerZz/DeadOps, MIT) is a third-party GoldHEN
plugin, NOT written, built, or shipped by this project. Per its public
source (main.cpp, read during research for this feature):

  * it detours DB_FindXAssetHeader and, for BO2 (T6) multiplayer, redirects
    any "maps/mp/.../<name>.gsc" asset load to a file dropped under
    /data/DeadOps/t6_mp/<same path>
  * if that file does not start with the T6 magic, it compiles it on
    console from plain GSC source using a bundled copy of xensik/gsc-tool
  * it logs what happened: "[T6] loaded %s from %s (%zu bytes)" on
    success, "[T6] compile FAILED %s: %s" on a compile error, written to
    /data/DeadOps/log.txt

None of this is confirmed by DeadOps' own documentation for firmware
14.02, GoldHEN 2.4b18.14, or Black Ops II 1.11 specifically - its README
names no firmware/Title ID/game-version support matrix at all. This class
only automates the documented mechanism (drop the file, then read the log
it says it writes); it cannot confirm DeadOps itself is installed,
loaded, or compatible with your console. "Folder found" below means only
that /data/DeadOps exists on the console filesystem - not that the plugin
is currently loaded into Black Ops II.
"""
from __future__ import annotations

import hashlib
import logging
import posixpath
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config as config_mod
from .net.goldhen import GoldHENError, GoldHENFTP

log = logging.getLogger(__name__)
Progress = Callable[[int, str], None]


class DeadOpsError(Exception):
    pass


@dataclass
class TransferResult:
    remote_path: str
    bytes_sent: int
    sha256: str
    log_lines: list[str]
    verified: bool
    detail: str


class DeadOpsTransfer:
    def __init__(self, cfg: config_mod.Config, ftp_factory: Callable[[], GoldHENFTP]):
        self.cfg = cfg
        self.d = cfg.deadops
        self._ftp = ftp_factory

    def folder_present(self) -> bool | None:
        """True/False if we could check, None if the console isn't reachable."""
        try:
            with self._ftp() as f:
                return f.is_dir(self.d.root)
        except GoldHENError:
            return None

    def _remote_path(self, local_name: str) -> str:
        return posixpath.join(self.d.root, self.d.game_folder, local_name)

    def _read_log_tail(self, f: GoldHENFTP, max_bytes: int = 256 * 1024) -> list[str]:
        raw = f.try_read(self.d.log_path, max_bytes=max_bytes)
        if raw is None:
            return []
        return raw.decode("utf-8", "replace").splitlines()

    def transfer(self, local: Path, data: bytes, progress: Progress) -> TransferResult:
        """Upload `data` (source or already-compiled T6 script) to
        DeadOps' expected folder, verify the upload byte-for-byte, then
        watch log.txt for a line naming this file. A positive log match is
        the only "verified" result; everything else is reported as
        unverified, including a timeout, because DeadOps only writes the
        log line when IT decides to (re)load the asset, which (per its
        source) happens the next time the game requests that script path -
        i.e. you normally need to be loading into a match."""
        remote = self._remote_path(local.name)
        digest = hashlib.sha256(data).hexdigest()
        progress(5, "Checking for /data/DeadOps on the console")
        try:
            with self._ftp() as f:
                if not f.is_dir(self.d.root):
                    raise DeadOpsError(
                        f"{self.d.root} does not exist on the console. DeadOps is not installed, or its "
                        "SPRX has not been loaded yet (load it as a GoldHEN plugin or via NexusFramework "
                        "first).")
                progress(20, f"Uploading {local.name} ({len(data):,} bytes) -> {remote}")
                f.mkdirs(posixpath.dirname(remote))
                before_log = self._read_log_tail(f)
                got = f.write_verified(remote, data)
                if got != digest:
                    raise DeadOpsError("upload read-back did not match (should be impossible; write_verified "
                                       "already compares hashes)")
        except GoldHENError as e:
            raise DeadOpsError(str(e)) from e
        progress(45, f"Upload verified (sha256 {digest[:16]}…). Waiting up to {self.d.poll_seconds:.0f}s for "
                     "DeadOps to log that it loaded the file (load into a match/lobby on the console now)")

        deadline = time.monotonic() + self.d.poll_seconds
        new_lines: list[str] = []
        verified = False
        detail = ("not observed in DeadOps' log within the timeout. This does NOT necessarily mean it failed: "
                  "DeadOps only (re)loads a script asset when the game next requests that path, so if you are "
                  "not in a map that uses it, nothing will happen until you load one.")
        while time.monotonic() < deadline:
            try:
                with self._ftp() as f:
                    lines = self._read_log_tail(f)
            except GoldHENError as e:
                detail = f"lost connection while polling the log: {e}"
                break
            fresh = lines[len(before_log):] if lines[:len(before_log)] == before_log else lines
            new_lines = fresh
            hit = [ln for ln in fresh if local.name in ln and ("loaded" in ln or "compile FAILED" in ln)]
            pct = 45 + int(45 * min(1.0, (self.d.poll_seconds - (deadline - time.monotonic())) / self.d.poll_seconds))
            progress(pct, f"Waiting for log entry… ({len(fresh)} new line(s) so far)")
            if hit:
                last = hit[-1]
                if "compile FAILED" in last:
                    detail = f"DeadOps reported a compile failure: {last.strip()}"
                    verified = False
                else:
                    detail = f"DeadOps logged: {last.strip()}"
                    verified = True
                break
            time.sleep(self.d.poll_interval)

        result = TransferResult(remote, len(data), digest, new_lines, verified, detail)
        # Deliberately NOT worded "VERIFIED": this is DeadOps' own self-
        # reported log line, not something this project independently
        # confirmed (unlike the direct-patch method, which re-reads the
        # actual game struct it wrote). DeadOps itself is unverified on
        # this firmware/GoldHEN/game version - see README - so even a
        # "loaded" log line only means the file transfer and DeadOps'
        # documented logging behaved as expected, not that the script is
        # confirmed working in-game.
        progress(100, ("DeadOps reported success: " if verified else "NOT CONFIRMED: ") + detail)
        return result
