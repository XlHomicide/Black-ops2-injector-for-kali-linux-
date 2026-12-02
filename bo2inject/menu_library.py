"""Reads SPOMEN's menu-pack library (github.com/aban-waleed/SPOMEN) so its
packs can be browsed and used from this app's own GSC workflow.

A copy of SPOMEN's library/ folder is bundled with this project at
<repo root>/library/, included with permission from SPOMEN's author (the
packs themselves are third-party community menus SPOMEN collected, not
SPOMEN's own original work). [paths] menu_library (config.py) defaults
to that bundled copy when present; set it to a different path to browse
a separate checkout instead, e.g. a newer `git clone
https://github.com/aban-waleed/SPOMEN` elsewhere.

Layout, exactly as SPOMEN's own src/SPOMEN.Core/MenuLibrary.cs reads it:
    <root>/{mp,zm,gm}/<Pack Name>/<script's own target path>.gsc
    <root>/{mp,zm,gm}/<Pack Name>/NOTES.txt   (optional, shown to the user)
The relative path of each .gsc file under its pack folder IS the asset
slot it replaces (e.g. "maps/mp/gametypes/_clientids.gsc"), the same
convention this project's own [gsc] target_script already uses - a pack's
file can be loaded straight into the existing GSC tab with no conversion.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .formats import gsc

MODE_DIRS = ("mp", "zm", "gm")
MODE_LABELS = {"mp": "Multiplayer", "zm": "Zombies", "gm": "Game Modes"}


@dataclass
class LibraryScript:
    path: Path
    target: str              # relative target slot, e.g. "maps/mp/gametypes/_clientids.gsc"
    valid: bool
    problem: str = ""        # non-empty when valid is False - never silently dropped


@dataclass
class LibraryPack:
    name: str
    mode: str                 # "mp" | "zm" | "gm"
    dir: Path
    scripts: list[LibraryScript] = field(default_factory=list)
    notes: str = ""

    @property
    def mode_label(self) -> str:
        return MODE_LABELS.get(self.mode, self.mode)

    @property
    def valid_scripts(self) -> list[LibraryScript]:
        return [s for s in self.scripts if s.valid]

    @property
    def has_problems(self) -> bool:
        return any(not s.valid for s in self.scripts)

    @property
    def total_bytes(self) -> int:
        total = 0
        for s in self.scripts:
            try:
                total += s.path.stat().st_size
            except OSError:
                pass
        return total


def _inspect(path: Path, target: str) -> LibraryScript:
    if not target.startswith("maps/"):
        return LibraryScript(path, target, False,
                             "target path does not start with 'maps/' - not a recognized asset slot")
    try:
        data = path.read_bytes()
    except OSError as e:
        return LibraryScript(path, target, False, f"could not read file: {e}")
    if not gsc.is_compiled(data):
        return LibraryScript(path, target, False,
                             "not compiled T6 GSC bytecode (missing the T6 magic header) - unsupported")
    info = gsc.parse(data)
    return LibraryScript(path, target, info.ok, "; ".join(info.problems) if not info.ok else "")


def scan(root: str | Path | None) -> dict[str, list[LibraryPack]]:
    """Scan `root` (a local SPOMEN checkout's library/ folder) for every
    mode's menu packs. Returns {"mp": [], "zm": [], "gm": []} if `root` is
    unset or doesn't exist - never raises, never invents a pack that isn't
    actually on disk. Every .gsc file under a pack is reported, valid or
    not (see LibraryScript.valid/problem) - nothing is silently skipped
    except non-.gsc files, which aren't part of SPOMEN's own pack format."""
    out: dict[str, list[LibraryPack]] = {m: [] for m in MODE_DIRS}
    if not root:
        return out
    root = Path(root).expanduser()
    if not root.is_dir():
        return out
    for mode in MODE_DIRS:
        mode_dir = root / mode
        if not mode_dir.is_dir():
            continue
        packs = []
        for pack_dir in sorted((p for p in mode_dir.iterdir() if p.is_dir()), key=lambda p: p.name.lower()):
            scripts = [_inspect(f, f.relative_to(pack_dir).as_posix()) for f in sorted(pack_dir.rglob("*.gsc"))]
            if not scripts:
                continue
            notes_path = pack_dir / "NOTES.txt"
            try:
                notes = notes_path.read_text(encoding="utf-8", errors="replace") if notes_path.is_file() else ""
            except OSError:
                notes = ""
            packs.append(LibraryPack(pack_dir.name, mode, pack_dir, scripts, notes))
        out[mode] = packs
    return out
