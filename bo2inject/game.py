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

detect_process() confirmation policy
-------------------------------------
A process named like one of `profile.process_names` (e.g. "eboot.bin", the
generic PS4 convention for a game's main executable - not BO2-specific)
proves only that *some* game is running, not that it is Black Ops II: the
console could be running something else entirely, and GscInjector/ELF
injection write into that PID's memory, so this must never be assumed. The
process's own CMD_PROC_INFO Title ID is the ground truth for *which* game
it is; it is matched against `profile.title_ids`/`title_match` the same way
detect_via_ftp() already does, with the SAME two chances to confirm: an
exact Title ID hit, or (since `profile.title_ids` is a configured,
possibly-incomplete list - see README's "community-reported, not confirmed
for all regions") a title-text match looked up for that *specific* Title
ID over FTP, using the exact same PARAM.SFO paths above, not a new
endpoint. If that still doesn't confirm it as Black Ops II, `running` is
left False (never guessed True) but the distinct reason - what WAS found,
and why it wasn't accepted - is recorded in `unconfirmed_*` fields/notes,
instead of the earlier, less informative plain "not running".
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

from .config import GameProfile
from .formats import sfo
from .net.goldhen import GoldHENFTP, GoldHENError
from .net.ps4debug import PS4Debug, PS4DebugError, ProcessEntry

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
    # Set when ps4debug found a process matching profile.process_names (hard
    # proof something is running) but its Title ID could not be confirmed as
    # this profile's game - distinct from "no such process at all".
    unconfirmed_pid: int | None = None
    unconfirmed_title_id: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def title_mismatch(self) -> bool:
        return self.unconfirmed_pid is not None

    @property
    def status_text(self) -> str:
        if self.running:
            return f"Running (PID {self.pid})"
        if self.title_mismatch:
            return f"Title/version mismatch (PID {self.unconfirmed_pid}, Title ID {self.unconfirmed_title_id or 'unknown'})"
        if self.running is None and self.mounted:
            return "Mounted - probably running (ps4debug needed to confirm)"
        if self.running is False:
            return "Not running"
        if self.installed:
            return "Installed, not running" if not self.mounted else "Mounted"
        return "Not found"


def _norm_id(title_id: str) -> str:
    return (title_id or "").strip().upper()


def _matches(profile: GameProfile, title_id: str, title: str) -> bool:
    tid = _norm_id(title_id)
    if tid and tid in {_norm_id(t) for t in profile.title_ids}:
        return True
    tl = (title or "").lower()
    return any(m.lower() in tl for m in profile.title_match)


def _read_sfo(ftp: GoldHENFTP, path: str) -> tuple[dict | None, str]:
    """Returns (parsed param.sfo or None, a human-readable reason for None -
    the FTP server's own error text, or a parse error - empty string on
    success). Callers that only need the dict can ignore the second value;
    detect_via_ftp() surfaces it instead of guessing "permissions, or a
    different layout" when it genuinely doesn't know which applies."""
    raw, detail = ftp.try_read_detail(path, max_bytes=256 * 1024)
    if raw is None:
        return None, detail
    try:
        return sfo.parse(raw), ""
    except sfo.SFOError as e:
        log.warning("bad PARAM.SFO at %s: %s", path, e)
        return None, f"param.sfo at {path} is corrupt/unparseable: {e}"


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
        last_detail = ""
        for mount in (f"{tid}-patch0", f"{tid}-app0"):
            if mount in mounted_names:
                path = f"{PFSMNT}/{mount}/sce_sys/param.sfo"
                meta, detail = _read_sfo(ftp, path)
                if meta:
                    st.version_source = path
                    break
                if detail:
                    last_detail = f"{path}: {detail}"
        title = str(meta.get("TITLE", "")) if meta else ""
        if _matches(profile, tid, title):
            st.installed = st.mounted = True
            st.title_id, st.title = tid, title
            if meta:
                st.version = sfo.normalize_version(str(meta.get("APP_VER", "")))
                st.content_id = str(meta.get("CONTENT_ID", ""))
            else:
                reason = last_detail or "no param.sfo found at either of its mount paths"
                st.notes.append(f"{tid} is mounted but its param.sfo could not be read/parsed over FTP "
                                f"({reason}) - Title/Version/PID will show as unknown until ps4debug "
                                "confirms the running process.")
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
        meta, detail = _read_sfo(ftp, path)
        title = str(meta.get("TITLE", "")) if meta else ""
        if _matches(profile, tid, title):
            st.installed = True
            st.title_id, st.title = tid, title
            if meta:
                st.version = sfo.normalize_version(str(meta.get("APP_VER", "")))
                st.version_source = path + " (installed metadata; may show base version)"
                st.content_id = str(meta.get("CONTENT_ID", ""))
            else:
                reason = detail or f"no param.sfo found at {path}"
                st.notes.append(f"{tid} is installed but its param.sfo could not be read/parsed over FTP "
                                f"({reason}) - Title/Version will show as unknown until ps4debug confirms "
                                "the running process.")
            return st
    return st


def _lookup_title_for_id(ftp: GoldHENFTP, tid: str) -> tuple[str, str, str]:
    """On-demand confirmation for a Title ID ps4debug reported, using the
    exact same PARAM.SFO paths detect_via_ftp() already uses - not a new
    endpoint. Returns (title, version, source_path); any of these may be
    empty if the lookup didn't find/parse a param.sfo."""
    for path in (f"{PFSMNT}/{tid}-patch0/sce_sys/param.sfo", f"{PFSMNT}/{tid}-app0/sce_sys/param.sfo",
                f"{APPMETA}/{tid}/param.sfo"):
        meta, _detail = _read_sfo(ftp, path)
        if meta:
            return (str(meta.get("TITLE", "")), sfo.normalize_version(str(meta.get("APP_VER", ""))), path)
    return "", "", ""


def _confirm_candidate(dbg: PS4Debug, profile: GameProfile, state: GameState, p: ProcessEntry,
                       ftp_factory: Callable[[], GoldHENFTP] | None, record_unconfirmed: bool) -> bool:
    """Try to confirm ONE ps4debug process as this profile's game via its
    own CMD_PROC_INFO Title ID - the actual ground truth (see
    detect_process()'s docstring: a process *name* only proves SOME game
    is running, never *which* one). Updates `state` in place and returns
    True on a confirmed match.

    `record_unconfirmed` controls whether a found-but-not-matching
    candidate is recorded into state.unconfirmed_pid/notes: True for the
    fast, name-filtered pass (an already small, relevant set - the
    existing behaviour, unchanged), False for the broader fallback scan
    over every process ps4debug reports, where most candidates are
    ordinary system processes with no sandboxed Title ID at all (verified
    from the real PROC_INFO response, not assumed from their name) and
    recording each one would just be noise. A candidate that DOES carry a
    real Title ID is still recorded even when False, since that is
    genuine, non-obvious evidence either way.
    """
    try:
        info = dbg.process_info(p.pid)
    except PS4DebugError as e:
        state.notes.append(f"PROC_INFO {p.pid} failed: {e}")
        return False
    same_id = _norm_id(info.title_id) == _norm_id(state.title_id)
    confirmed = _matches(profile, info.title_id, state.title if same_id else "")
    lookup_source = ""
    if not confirmed and ftp_factory is not None and _norm_id(info.title_id):
        title = version = ""
        try:
            ftp2 = ftp_factory()  # already connected, like Injector._ftp()/_dbg()
        except GoldHENError as e:
            state.notes.append(f"could not confirm Title ID {info.title_id} over FTP: {e}")
        else:
            try:
                title, version, lookup_source = _lookup_title_for_id(ftp2, _norm_id(info.title_id))
            except GoldHENError as e:
                state.notes.append(f"could not confirm Title ID {info.title_id} over FTP: {e}")
            finally:
                ftp2.close()
        if title:
            confirmed = _matches(profile, info.title_id, title)
            if confirmed:
                state.title, state.version, state.version_source = title, version, lookup_source
    if confirmed:
        state.running, state.pid = True, p.pid
        if state.title_id and info.title_id and _norm_id(state.title_id) != _norm_id(info.title_id):
            state.notes.append(f"FTP saw {state.title_id} but running process is {info.title_id}")
        state.title_id = info.title_id or state.title_id
        state.content_id = info.content_id or state.content_id
        state.installed = True
        state.unconfirmed_pid, state.unconfirmed_title_id = None, ""
        return True
    # Keep looking (another process might match), but remember the best
    # "found but unconfirmed" candidate so a mismatch is reported
    # distinctly from "no such process at all" if nothing else confirms.
    if (record_unconfirmed or _norm_id(info.title_id)) and state.unconfirmed_pid is None:
        state.unconfirmed_pid, state.unconfirmed_title_id = p.pid, info.title_id
        detail = f"process '{p.name}' (PID {p.pid}) has Title ID {info.title_id or 'unknown'}"
        if lookup_source:
            detail += f" ({lookup_source} did not match profile title_match/title_ids)"
        else:
            detail += (" which is not in the configured title_ids, and no FTP title text confirmed it "
                      "(game_profile.title_ids may need your region's exact ID; see README)")
        state.notes.append(detail)
    return False


def detect_process(dbg: PS4Debug, profile: GameProfile, state: GameState,
                   ftp_factory: Callable[[], GoldHENFTP] | None = None) -> GameState:
    """Refine `state` with ps4debug: confirms running + PID + Title ID.

    A process matching profile.process_names is hard proof SOME game is
    running, but never proof it is this profile's game - see this module's
    docstring. Confirmation (done in _confirm_candidate()) is attempted in
    order: (1) the live Title ID against profile.title_ids (normalized;
    GoldHEN/PS4 title IDs are case-insensitive and this comparison no
    longer requires them to also already be byte-identical to whatever
    `state` happened to carry in), (2) if `state` already has a title
    string for that same ID (from an earlier detect_via_ftp() call),
    profile.title_match against it, (3) if still unconfirmed and
    `ftp_factory` is given, one targeted, on-demand param.sfo lookup for
    THIS SPECIFIC Title ID (not a repeat of the general scan), so an
    incomplete/wrong-region `title_ids` config entry does not silently
    read as "not running" when the FTP title text would in fact confirm
    it. If nothing confirms it, `running` stays False (an unconfirmed
    process is never assumed to be this game) but what WAS found is
    recorded in unconfirmed_pid/unconfirmed_title_id/notes so the UI can
    show a specific "Title/version mismatch", not just "Not running".

    Fallback when no process is even named like profile.process_names
    ----------------------------------------------------------------
    "eboot.bin" is documented (README) as "the generic PS4 convention",
    not a guarantee for every title/firmware/build: some games register a
    different process name via sceKernelSetProcessName. Rather than
    guessing another literal name, if nothing matches
    profile.process_names at all, every OTHER process ps4debug reports is
    checked the exact same, already-authoritative way: by its own
    CMD_PROC_INFO Title ID. This stays cheap and quiet in the normal case
    where nothing else is a sandboxed app (an unsandboxed system process
    reports an empty Title ID - confirmed from the real response, not
    assumed from its name - so _confirm_candidate() skips logging it).
    """
    try:
        procs = dbg.process_list()
    except PS4DebugError as e:
        state.notes.append(f"ps4debug process list failed: {e}")
        state.running = None
        return state
    names = {n.lower() for n in profile.process_names}
    matched_any_name = False
    for p in procs:
        if p.name.lower() not in names:
            continue
        matched_any_name = True
        if _confirm_candidate(dbg, profile, state, p, ftp_factory, record_unconfirmed=True):
            return state
    if not matched_any_name:
        for p in procs:
            if _confirm_candidate(dbg, profile, state, p, ftp_factory, record_unconfirmed=False):
                state.notes.append(
                    f"confirmed via Title ID, not process name: '{p.name}' (PID {p.pid}) is "
                    f"this game. Consider adding '{p.name}' to this profile's process_names in "
                    "config.toml so future checks can use the faster, direct name match.")
                return state
        if state.unconfirmed_pid is None:
            seen = sorted({p.name for p in procs if p.name})
            if seen:
                shown = ", ".join(seen[:15]) + (", …" if len(seen) > 15 else "")
                state.notes.append(
                    f"ps4debug sees {len(procs)} process(es) but none named like "
                    f"{sorted(profile.process_names)}, and none of their own Title IDs matched "
                    f"this profile either (seen: {shown}) - the game may not be running yet.")
            else:
                state.notes.append("ps4debug's process list came back empty (0 processes) - "
                                   "ps4debug may not have full access yet, or no user process is running.")
    state.running, state.pid = False, None
    return state
