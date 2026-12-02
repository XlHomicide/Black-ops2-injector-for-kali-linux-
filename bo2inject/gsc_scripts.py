"""GSC script model: format detection, compatibility checks, execution beacon.

Format facts (see formats/gsc.py): compiled T6 scripts start with
80 47 53 43 0D 0A 00 06; the last byte is the engine's script version, so a
different version byte means a compiled script for another Call of Duty
title. PC/PS4 compiled scripts have a little-endian header, PS3/360 ones a
big-endian header.

Execution beacon
----------------
Copying or even linking a script does not prove it ran. For SOURCE scripts
the injector can add a tiny function that, when executed, builds a string
that only exists at runtime:

    level.bo2i_beacon = "BO2IX" + getTime() + "_<nonce>";

The compiled script contains the pieces "BO2IX" and "_<nonce>" separately;
the joined value "BO2IX<digits>_<nonce>" can only appear in game memory if
the VM executed that line. The verifier searches for it (see gsc_inject).
Whether the PS4 port keeps script strings as plain NUL-terminated bytes is
not documented, so "not found" is reported as "not observed", never as
proof of failure.

Compatibility checks here are necessarily weaker than for PRX payloads
(compat.py): a GSC script carries no architecture or Title ID of its own,
so most checks are advisory, not blocking. The two things that ARE checked
hard are: (1) the compiled file must actually be a valid T6 gscobj, and
(2) a big-endian (PS3/Xbox 360/Wii U) compiled script is flagged, because
mixing it with the PS4 port's byte order will not work (see gsc_inject,
which also independently checks this against the game's own live script
before writing anything).
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from .compat import Check, Status
from .formats import gsc

MAX_SOURCE_PREVIEW = 4000
KNOWN_TARGETS = {
    "_clientids.gsc": "conventional BO2 multiplayer entry script (init())",
    "_callbacksetup.gsc": "conventional BO2 campaign entry script",
    "cmp.gsc": "conventional BO1-style campaign/zombies entry script",
}


class Kind:
    COMPILED = "compiled"
    SOURCE = "source"
    INVALID = "invalid"


@dataclass
class GscFile:
    """One selected file: identity, hash and parsed format, independent of
    any console state. Safe to build without a PS4 connection."""
    path: Path
    size: int
    sha256: str
    kind: str
    data: bytes = field(repr=False)
    compiled: gsc.GscInfo | None = None
    source_preview: str = ""
    error: str = ""

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def is_usable(self) -> bool:
        return self.kind != Kind.INVALID

    def format_label(self) -> str:
        if self.kind == Kind.COMPILED and self.compiled:
            return f"T6 GSC ({self.compiled.endian}-endian)"
        if self.kind == Kind.SOURCE:
            return "GSC source (needs compiling)"
        return "Not recognised"

    def short_hash(self) -> str:
        return self.sha256[:16] + "…"


def _classify(path: Path, data: bytes) -> GscFile:
    """Build a GscFile from bytes already in memory, without touching disk.
    Shared by inspect_file() (reads `path`) and ScriptCollection.update()
    (registers freshly-compiled bytes under `path` without re-reading the
    SOURCE file still sitting there, which would just see the uncompiled
    text again - see that method's docstring for why this matters)."""
    digest = hashlib.sha256(data).hexdigest()
    if gsc.is_compiled(data):
        info = gsc.parse(data)
        kind = Kind.COMPILED if info.ok else Kind.INVALID
        err = "" if info.ok else "; ".join(info.problems)
        return GscFile(path, len(data), digest, kind, data, compiled=info, error=err)
    if gsc.looks_like_source(data):
        preview = data[:MAX_SOURCE_PREVIEW].decode("utf-8", "replace")
        return GscFile(path, len(data), digest, Kind.SOURCE, data, source_preview=preview)
    return GscFile(path, len(data), digest, Kind.INVALID, data,
                  error="no T6 GSC magic and does not look like GSC source text")


def inspect_file(path: Path) -> GscFile:
    """Read a file and determine filename, size, SHA-256 and format. Never
    raises for a bad/unreadable file; the problem is carried in .error."""
    try:
        data = path.read_bytes()
    except OSError as e:
        return GscFile(path=path, size=0, sha256="", kind=Kind.INVALID, data=b"", error=str(e))
    return _classify(path, data)


class ScriptCollection:
    """Holds the set of files the user has added in the GUI/CLI, keyed by
    path so re-adding or re-scanning a file updates it in place."""

    def __init__(self) -> None:
        self._files: dict[Path, GscFile] = {}

    def add(self, path: Path) -> GscFile:
        gf = inspect_file(path)
        self._files[path.resolve()] = gf
        return gf

    def update(self, path: Path, data: bytes) -> GscFile:
        """Register already-in-memory bytes (e.g. the result of compiling
        `path`'s source) as the current entry for `path`, WITHOUT reading
        `path` from disk. `path` itself is still the uncompiled .gsc
        source file (compiling never overwrites it in place), so calling
        add()/inspect_file() again here would just re-read that same
        source text and classify it as Kind.SOURCE again - never as the
        freshly compiled output - which is what used to make every
        post-compile compatibility check and format check run against the
        stale, pre-compile entry instead of what was actually produced."""
        gf = _classify(path, data)
        self._files[path.resolve()] = gf
        return gf

    def remove(self, path: Path) -> None:
        self._files.pop(path.resolve(), None)

    def clear(self) -> None:
        self._files.clear()

    def get(self, path: Path) -> GscFile | None:
        return self._files.get(path.resolve())

    def all(self) -> list[GscFile]:
        return list(self._files.values())

    def __len__(self) -> int:
        return len(self._files)


@dataclass
class GscReport:
    file: GscFile
    method: str
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, status: Status, detail: str) -> None:
        self.checks.append(Check(name, status, detail))

    @property
    def blocked(self) -> bool:
        return any(c.status is Status.FAIL for c in self.checks)

    @property
    def needs_override(self) -> bool:
        return not self.blocked and any(c.status is Status.UNKNOWN for c in self.checks)

    @property
    def verdict(self) -> str:
        if self.blocked:
            return "INCOMPATIBLE"
        if self.needs_override:
            return "UNVERIFIED (manual confirmation required)"
        return "COMPATIBLE"

    def summary(self) -> str:
        gf = self.file
        lines = [f"{gf.name}  [{gf.format_label()}]  {gf.size:,} bytes", f"sha256 {gf.sha256}"]
        if gf.compiled:
            lines.append(gf.compiled.summary())
        lines += [f"  [{c.status.value:7}] {c.name}: {c.detail}" for c in self.checks]
        lines.append(f"Verdict: {self.verdict}")
        return "\n".join(lines)


def analyze(gf: GscFile, method: str, title_id: str = "", game_version: str = "",
            game_endian: str | None = None, goldhen_ok: bool | None = None,
            ps4debug_ok: bool | None = None, deadops_ok: bool | None = None,
            target_script: str = "") -> GscReport:
    """Build a compatibility report for one file + chosen transfer method.

    `method` is "ps4debug_patch" or "deadops_sprx" (see gsc_loaders.py).
    `game_endian` is the byte order read from the game's own live script
    (gsc_inject.locate), if known; without it endianness can't be checked
    against the actual console, only within the file itself.
    `target_script` is the live "Replace asset" field (direct-patch method
    only) - see the "Target asset" check below.
    """
    r = GscReport(file=gf, method=method)

    # 1. format
    if gf.kind == Kind.INVALID:
        r.add("File format", Status.FAIL, gf.error or "unrecognised file")
    elif gf.kind == Kind.SOURCE:
        r.add("File format", Status.WARN, "GSC source text: must be compiled before it can run")
    else:
        r.add("File format", Status.PASS, gf.format_label())

    # 2. byte order (only meaningful for compiled files)
    if gf.kind == Kind.COMPILED and gf.compiled:
        if gf.compiled.endian == "big":
            r.add("Byte order", Status.FAIL,
                  "big-endian T6 header: this is how PS3/Xbox 360/Wii U builds are compiled. "
                  "The PS4 port is little-endian x86-64; this file will not run on it.")
        elif game_endian and game_endian != gf.compiled.endian:
            r.add("Byte order", Status.FAIL,
                  f"file is {gf.compiled.endian}-endian but the game's own script on this console is "
                  f"{game_endian}-endian")
        elif game_endian:
            r.add("Byte order", Status.PASS, f"{gf.compiled.endian}-endian, matches the game")
        else:
            r.add("Byte order", Status.UNKNOWN,
                  f"file is {gf.compiled.endian}-endian; not yet checked against the game (connect and "
                  "locate the target asset first)")

    # 3. naming convention (informational only - GSC carries no Title ID/version of its own)
    known = KNOWN_TARGETS.get(gf.name.lower())
    if known:
        r.add("Entry point", Status.PASS, f"'{gf.name}' is {known}")
    else:
        r.add("Entry point", Status.UNKNOWN,
              f"'{gf.name}' is not one of the conventional entry names ({', '.join(KNOWN_TARGETS)}); "
              "if this replaces a different asset, set the target in the GSC tab")

    # 3b. target asset vs the selected file (direct-patch method only).
    # "Replace asset" is deliberately independent of the compiled file's
    # own name - you can legitimately replace a different asset than the
    # one you compiled, as long as your script supplies THAT asset's
    # entry points (see the Replace-asset field's own tooltip). This only
    # catches the common mistake of a stale/mistyped target that doesn't
    # correspond to anything you selected, so it can be caught here
    # instead of only via "not found in game memory" after a live scan.
    if method == "ps4debug_patch" and target_script:
        target_name = target_script.rsplit("/", 1)[-1]
        if target_name.lower() == gf.name.lower():
            r.add("Target asset", Status.PASS, f"replaces '{target_script}' (matches the selected file's name)")
        else:
            r.add("Target asset", Status.WARN,
                  f"'Replace asset' is '{target_script}', not '{gf.name}' itself. The direct-patch method "
                  f"only works if the game currently holds an asset literally named '{target_script}' in "
                  f"memory, and '{gf.name}' must supply whatever entry points THAT asset is expected to "
                  "provide. If this isn't intentional, fix the Replace asset field in the GSC tab.")

    # 4. console state (advisory: a GSC file has no embedded Title ID/version to check against)
    if title_id:
        r.add("Console", Status.PASS, f"Black Ops II detected ({title_id}{', ' + game_version if game_version else ''})")
    else:
        r.add("Console", Status.UNKNOWN, "game not detected yet; compatibility with this exact build is unknown "
                                         "until connected (a GSC file has no version info of its own)")

    # 5. method + dependencies
    if method == "ps4debug_patch":
        if gf.kind == Kind.SOURCE:
            r.add("Method", Status.WARN, "direct memory patch needs a compiled script; compile it first")
        st = {True: Status.PASS, False: Status.FAIL, None: Status.WARN}[ps4debug_ok]
        r.add("Dependency: ps4debug", st,
              {True: "running", False: "not running", None: "not checked yet"}[ps4debug_ok])
    elif method == "deadops_sprx":
        st = {True: Status.PASS, False: Status.WARN, None: Status.UNKNOWN}[deadops_ok]
        r.add("Dependency: DeadOps plugin", st,
              {True: "folder found on console (not proof it is currently loaded)",
               False: "no /data/DeadOps folder found - install and load DeadOps.sprx first",
               None: "not checked yet"}[deadops_ok])
        r.add("Dependency: DeadOps compatibility", Status.UNKNOWN,
              "DeadOps (github.com/ItsJokerZz/DeadOps, third-party, MIT) does not document FW 14.02 / "
              "GoldHEN 2.4b18.14 / BO2 1.11 support; this cannot be confirmed by this tool")
    gst = {True: Status.PASS, False: Status.FAIL, None: Status.WARN}[goldhen_ok]
    r.add("Dependency: GoldHEN", gst, {True: "detected", False: "not detected", None: "not checked yet"}[goldhen_ok])

    return r


# ---------------------------------------------------------------------------
# Execution beacon (source scripts only)
# ---------------------------------------------------------------------------
BEACON_PREFIX = "BO2IX"
_BEACON_RE = re.compile(r"BO2IX\d+_([0-9a-f]{16})")


@dataclass
class Beacon:
    nonce: str
    marker: bytes  # the exact joined runtime value, as it would appear in memory

    @property
    def snippet(self) -> str:
        """GSC statement to splice into a source script so the beacon fires
        wherever that line executes. The two halves are literal strings so
        the only way the full marker exists anywhere is the VM joining them
        at runtime."""
        return (f'\tlevel.bo2ix_beacon = "{BEACON_PREFIX}" + getTime() + "_{self.nonce}";\n'
                f'\tprintln("{BEACON_PREFIX} beacon armed: {self.nonce}");\n')


def make_beacon() -> Beacon:
    nonce = secrets.token_hex(8)
    return Beacon(nonce=nonce, marker=f"{BEACON_PREFIX}_{nonce}".encode())


def splice_beacon(source: str, beacon: Beacon, function: str = "init") -> str:
    """Insert the beacon as the first statement of `function`'s body.
    Raises ValueError if that function (by a simple brace-matching scan,
    not a real GSC parser) can't be found."""
    pat = re.compile(rf'(\b{re.escape(function)}\s*\([^)]*\)\s*\{{)')
    m = pat.search(source)
    if not m:
        raise ValueError(f"could not find a '{function}()' function to splice the beacon into")
    i = m.end()
    return source[:i] + "\n" + beacon.snippet + source[i:]


def find_beacon_nonce(blob: bytes) -> str | None:
    """Look for a joined beacon marker in a chunk of raw bytes. Returns the
    nonce if found. This only proves the marker string exists in memory,
    not which process/frame produced it; callers should also check it was
    read from the target game's own process."""
    m = _BEACON_RE.search(blob.decode("latin-1"))
    return m.group(1) if m else None
