"""Locate Black Ops II on the console and read its Title ID and version.

Two independent sources, used in this order of authority:
  1. ps4debug (if running): the process list shows game processes (games run
     as "eboot.bin") and CMD_PROC_INFO returns the process's Title ID.
     This is the only source that proves the game is RUNNING and gives a PID.
  2. GoldHEN FTP (root filesystem access):
       /mnt/sandbox/pfsmnt/<TID>-app0/      exists while a game is mounted
       /mnt/sandbox/pfsmnt/<TID>-patch0/    exists while its update is mounted
       .../sce_sys/param.sfo                TITLE, TITLE_ID, APP_VER, VERSION
       /user/app/<TID>/                      installed games
       /system_data/priv/appmeta/<TID>/param.sfo   installed game metadata
     A mounted -app0 directory is strong evidence the game is running, but
     it is reported as "mounted (FTP)" rather than as a verified process.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .config import GameProfile
from .formats import sfo
from .net.goldhen import GoldHENFTP, GoldHENError
from .net.ps4debug import PS4Debug, PS4DebugError

log = logging.getLogger(__name__)

PFSMNT = "/mnt/sandbox/pfsmnt"
USER_APP = "/user/app"
APPMETA = "/system_data/priv/appmeta"


@dataclass
class GameState:
    installed: bool = False
    title_id: str = ""
    title: str = ""
    version: str = ""
    version_source: str = ""
    content_id: str = ""
    mounted: bool = False  # FTP evidence
    running: bool | None = None  # None = could not be determined (no ps4debug)
    pid: int | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def status_text(self) -> str:
        if self.running:
            return f"Running (PID {self.pid})"
        if self.running is None and self.mounted:
            return "Mounted - probably running (ps4debug needed to confirm)"
        if self.running is False:
            return "Not running"
        if self.installed:
            return "Installed, not running" if not self.mounted else "Mounted"
        return "Not found"


def _matches(profile: GameProfile, title_id: str, title: str) -> bool:
    if title_id and title_id.upper() in (t.upper() for t in profile.title_ids):
        return True
    tl = (title or "").lower()
    return any(m.lower() in tl for m in profile.title_match)


def _read_sfo(ftp: GoldHENFTP, path: str) -> dict | None:
    raw = ftp.try_read(path, max_bytes=256 * 1024)
    if raw is None:
        return None
    try:
        return sfo.parse(raw)
    except sfo.SFOError as e:
        log.warning("bad PARAM.SFO at %s: %s", path, e)
        return None


def _candidate_ids(names: list[str], suffix: str = "") -> list[str]:
    out = []
    for n in names:
        base = n[: -len(suffix)] if suffix and n.endswith(suffix) else (n if not suffix else None)
        if base and len(base) == 9 and base[:4].isalpha() and base[4:].isdigit():
            out.append(base.upper())
    return sorted(set(out))


def detect_via_ftp(ftp: GoldHENFTP, profile: GameProfile) -> GameState:
    st = GameState()
    # 1) currently mounted games
    try:
        mounted_names = ftp.listdir(PFSMNT)
    except GoldHENError as e:
        if "connection lost" in str(e):
            raise
        mounted_names = []
        st.notes.append(f"cannot list {PFSMNT}: {e}")
    for tid in _candidate_ids(mounted_names, "-app0"):
        meta = None
        for mount in (f"{tid}-patch0", f"{tid}-app0"):
            if mount in mounted_names:
                path = f"{PFSMNT}/{mount}/sce_sys/param.sfo"
                meta = _read_sfo(ftp, path)
                if meta:
                    st.version_source = path
                    break
        title = str(meta.get("TITLE", "")) if meta else ""
        if _matches(profile, tid, title):
            st.installed = st.mounted = True
            st.title_id, st.title = tid, title
            if meta:
                st.version = sfo.normalize_version(str(meta.get("APP_VER", "")))
                st.content_id = str(meta.get("CONTENT_ID", ""))
            return st
    # 2) installed but not mounted
    try:
        installed = _candidate_ids(ftp.listdir(USER_APP))
    except GoldHENError as e:
        if "connection lost" in str(e):
            raise
        installed = []
        st.notes.append(f"cannot list {USER_APP}: {e}")
    # check configured IDs first, then everything else
    ordered = [t for t in profile.title_ids if t.upper() in installed] + \
              [t for t in installed if t not in profile.title_ids]
    for tid in ordered:
        path = f"{APPMETA}/{tid}/param.sfo"
        meta = _read_sfo(ftp, path)
        title = str(meta.get("TITLE", "")) if meta else ""
        if _matches(profile, tid, title):
            st.installed = True
            st.title_id, st.title = tid, title
            if meta:
                st.version = sfo.normalize_version(str(meta.get("APP_VER", "")))
                st.version_source = path + " (installed metadata; may show base version)"
                st.content_id = str(meta.get("CONTENT_ID", ""))
            return st
    return st


def detect_process(dbg: PS4Debug, profile: GameProfile, state: GameState) -> GameState:
    """Refine `state` with ps4debug: confirms running + PID + Title ID."""
    try:
        procs = dbg.process_list()
    except PS4DebugError as e:
        state.notes.append(f"ps4debug process list failed: {e}")
        state.running = None
        return state
    names = {n.lower() for n in profile.process_names}
    for p in procs:
        if p.name.lower() not in names:
            continue
        try:
            info = dbg.process_info(p.pid)
        except PS4DebugError as e:
            state.notes.append(f"PROC_INFO {p.pid} failed: {e}")
            continue
        if _matches(profile, info.title_id, state.title if info.title_id == state.title_id else ""):
            state.running, state.pid = True, p.pid
            if state.title_id and info.title_id and state.title_id != info.title_id:
                state.notes.append(f"FTP saw {state.title_id} but running process is {info.title_id}")
            state.title_id = info.title_id or state.title_id
            state.content_id = info.content_id or state.content_id
            state.installed = True
            return state
    state.running, state.pid = False, None
    return state
