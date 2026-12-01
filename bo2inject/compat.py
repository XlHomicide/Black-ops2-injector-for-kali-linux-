"""Payload compatibility checker.

Nothing here guesses. The file format and architecture are checked from
the bytes. Game/version targeting can only be known from a manifest shipped
with the payload (or written by you after verifying it). Without a manifest
those checks are UNKNOWN, and injection needs an explicit override.

Manifest: a JSON file next to the payload named `<file>.manifest.json`
(or `<stem>.json`):
{
  "name": "My Menu", "author": "me", "version": "1.0",
  "method": "goldhen_plugin" | "ps4debug_elf",
  "platform": "PS4",
  "title_ids": ["CUSA57548"],
  "game_versions": ["01.11"],
  "sha256": "<hex of the payload file>",
  "dependencies": ["goldhen", "ps4debug"],
  "known_issues": ["free text"],
  "offline_only": true
}
"""
from __future__ import annotations

import enum
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, GameProfile
from .formats import binfmt, sfo
from .formats.binfmt import Kind
from .game import GameState

MAX_PAYLOAD = 64 * 1024 * 1024
KNOWN_DEPS = {"goldhen", "ps4debug"}


class Method(str, enum.Enum):
    GOLDHEN_PLUGIN = "goldhen_plugin"
    PS4DEBUG_ELF = "ps4debug_elf"

    @property
    def label(self) -> str:
        return {
            "goldhen_plugin": "GoldHEN plugin (.prx, loads at game start)",
            "ps4debug_elf": "ps4debug ELF load (into running game)",
        }[self.value]


class Status(str, enum.Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


@dataclass
class Check:
    name: str
    status: Status
    detail: str


@dataclass
class Report:
    path: Path
    sha256: str
    fmt: binfmt.FormatInfo
    manifest: dict | None
    method: Method | None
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
        lines = [f"{self.path.name}  [{self.fmt.kind.value}]  {self.fmt.size:,} bytes",
                 f"sha256 {self.sha256}"]
        if self.manifest:
            lines.append(f"manifest: {self.manifest.get('name', '?')} {self.manifest.get('version', '')}".rstrip())
        lines += [f"  [{c.status.value:7}] {c.name}: {c.detail}" for c in self.checks]
        lines.append(f"Verdict: {self.verdict}")
        return "\n".join(lines)


def find_manifest(path: Path) -> Path | None:
    for cand in (path.with_name(path.name + ".manifest.json"), path.with_suffix(".json")):
        if cand.exists() and cand != path:
            return cand
    return None


def load_manifest(path: Path) -> tuple[dict | None, str | None]:
    mp = find_manifest(path)
    if mp is None:
        return None, None
    try:
        data = json.loads(mp.read_text())
        if not isinstance(data, dict):
            return None, f"{mp.name}: top-level JSON must be an object"
        return data, None
    except (OSError, json.JSONDecodeError) as e:
        return None, f"{mp.name}: {e}"


def _default_method(fmt: binfmt.FormatInfo) -> Method | None:
    if fmt.kind is Kind.PS4_SELF or (fmt.kind is Kind.PS4_ELF and fmt.is_prx):
        return Method.GOLDHEN_PLUGIN
    if fmt.kind is Kind.PS4_ELF:
        return Method.PS4DEBUG_ELF
    return None


def analyze(path: Path, data: bytes, cfg: Config, profile: GameProfile,
            game: GameState | None, method: Method | None = None,
            goldhen_ok: bool | None = None, ps4debug_ok: bool | None = None) -> Report:
    fmt = binfmt.identify(data)
    digest = hashlib.sha256(data).hexdigest()
    manifest, merr = load_manifest(path)
    if method is None and manifest and manifest.get("method") in {m.value for m in Method}:
        method = Method(manifest["method"])
    if method is None:
        method = _default_method(fmt)
    r = Report(path=path, sha256=digest, fmt=fmt, manifest=manifest, method=method)

    # 1. format / size
    if fmt.kind is Kind.INVALID:
        r.add("Payload format", Status.FAIL, "; ".join(fmt.notes) or "unrecognised file")
    elif fmt.size > MAX_PAYLOAD:
        r.add("Payload format", Status.FAIL, f"file too large ({fmt.size:,} bytes)")
    else:
        extra = f", {fmt.elf_type}" if fmt.elf_type else ""
        r.add("Payload format", Status.PASS, fmt.kind.value + extra)

    # 2. platform / architecture
    if fmt.kind in (Kind.PS3_SELF, Kind.PS3_ELF):
        r.add("Architecture", Status.FAIL,
              "PS3 (Cell/PowerPC64) binary. The PS4 port is a native x86-64 build; "
              "PS3 SPRX menus cannot run on it.")
    elif fmt.kind is Kind.OTHER_ELF:
        r.add("Architecture", Status.FAIL, f"not a PS4 binary ({fmt.machine})")
    elif fmt.kind is Kind.GSC_T6:
        r.add("Architecture", Status.FAIL,
              "compiled GSC script, not native code. Injecting GSC needs version-specific "
              "engine offsets for the PS4 port, which this tool does not ship (see README).")
    elif fmt.kind is Kind.PS4_BIN:
        r.add("Architecture", Status.FAIL,
              "raw .bin payloads run system-wide via GoldHEN's BinLoader (e.g. ps4debug); "
              "they are not game mod menus. Use 'Load ps4debug' for those.")
    elif fmt.is_ps4:
        r.add("Architecture", Status.PASS, fmt.machine)

    # 3. method fit
    if method is None:
        if not r.blocked:
            r.add("Injection method", Status.FAIL, "no supported method for this format")
    elif method is Method.GOLDHEN_PLUGIN:
        if fmt.kind not in (Kind.PS4_SELF, Kind.PS4_ELF):
            r.add("Injection method", Status.FAIL, "GoldHEN plugins must be PS4 PRX (SELF/ELF) files")
        elif fmt.kind is Kind.PS4_ELF and not fmt.is_prx:
            r.add("Injection method", Status.FAIL,
                  f"ELF type {fmt.elf_type} is an executable, not a PRX module; GoldHEN loads PRX plugins")
        elif not path.suffix.lower() == ".prx":
            r.add("Injection method", Status.WARN, "GoldHEN plugins are normally named *.prx")
        else:
            r.add("Injection method", Status.PASS, method.label)
    elif method is Method.PS4DEBUG_ELF:
        if fmt.kind is Kind.PS4_SELF:
            r.add("Injection method", Status.FAIL,
                  "ps4debug's ELF loader expects a plain ELF, not a SELF; use the GoldHEN plugin method")
        elif fmt.kind is not Kind.PS4_ELF:
            r.add("Injection method", Status.FAIL, "ps4debug ELF load requires a PS4 x86-64 ELF")
        else:
            r.add("Injection method", Status.PASS, method.label)

    # 4. manifest presence / integrity
    if merr:
        r.add("Manifest", Status.FAIL, f"unreadable manifest: {merr}")
    elif manifest is None:
        r.add("Manifest", Status.UNKNOWN,
              "no manifest found; game/version targeting cannot be verified from the file alone")
    else:
        plat = str(manifest.get("platform", "PS4")).upper()
        if plat != "PS4":
            r.add("Manifest", Status.FAIL, f"manifest declares platform {plat}")
        else:
            r.add("Manifest", Status.PASS, find_manifest(path).name)
        want = str(manifest.get("sha256", "")).lower()
        if want:
            r.add("Integrity", Status.PASS if want == digest else Status.FAIL,
                  "sha256 matches manifest" if want == digest else "sha256 does NOT match manifest (corrupt or modified)")

    # 5. Title ID
    m_tids = [t.upper() for t in (manifest or {}).get("title_ids", [])]
    det_tid = (game.title_id if game else "").upper()
    if not m_tids:
        r.add("Title ID", Status.UNKNOWN, f"payload declares no Title ID (console: {det_tid or 'not detected'})")
    elif not det_tid:
        r.add("Title ID", Status.UNKNOWN, f"payload targets {', '.join(m_tids)}; game not detected yet")
    elif det_tid in m_tids:
        r.add("Title ID", Status.PASS, f"{det_tid} matches payload target")
    else:
        r.add("Title ID", Status.FAIL, f"console has {det_tid}, payload targets {', '.join(m_tids)}")

    # 6. Game version
    m_vers = [sfo.normalize_version(v) for v in (manifest or {}).get("game_versions", [])]
    det_ver = sfo.normalize_version(game.version) if game and game.version else ""
    supported = [sfo.normalize_version(v) for v in profile.supported_versions]
    if det_ver and supported and det_ver not in supported:
        r.add("Game version (profile)", Status.WARN,
              f"console has {det_ver}; this profile is configured for {', '.join(supported)}")
    if not m_vers:
        r.add("Game version", Status.UNKNOWN, f"payload declares no game version (console: {det_ver or 'unknown'})")
    elif not det_ver:
        r.add("Game version", Status.UNKNOWN, f"payload targets {', '.join(m_vers)}; console version unknown")
    elif det_ver in m_vers:
        r.add("Game version", Status.PASS, f"{det_ver} matches payload target")
    else:
        r.add("Game version", Status.FAIL,
              f"console has {det_ver}, payload targets {', '.join(m_vers)}. Offsets differ between "
              "versions; loading a mismatched menu typically crashes the game.")

    # 7. dependencies
    deps = {str(d).lower() for d in (manifest or {}).get("dependencies", [])}
    if method is Method.GOLDHEN_PLUGIN:
        deps.add("goldhen")
    if method is Method.PS4DEBUG_ELF:
        deps.add("ps4debug")
    for d in sorted(deps):
        if d == "goldhen":
            st = {True: Status.PASS, False: Status.FAIL, None: Status.WARN}[goldhen_ok]
            r.add("Dependency: GoldHEN", st, {True: "detected", False: "not detected", None: "not checked yet"}[goldhen_ok])
        elif d == "ps4debug":
            st = {True: Status.PASS, False: Status.WARN, None: Status.WARN}[ps4debug_ok]
            r.add("Dependency: ps4debug", st,
                  "running" if ps4debug_ok else "not running - load it first (needed for this method / verification)")
        else:
            r.add(f"Dependency: {d}", Status.WARN, "unknown dependency; make sure it is installed on the console")

    # 8. known issues
    for ki in cfg.known_issues:
        if ki.sha256 == digest:
            r.add("Known issue", Status.FAIL if ki.block else Status.WARN, ki.reason)
    for text in (manifest or {}).get("known_issues", []):
        r.add("Known issue (manifest)", Status.WARN, str(text))

    return r


def write_manifest(path: Path, data: bytes, method: Method, title_ids: list[str],
                   versions: list[str], name: str = "") -> Path:
    """Create a manifest after the user has verified a payload themselves."""
    out = path.with_name(path.name + ".manifest.json")
    out.write_text(json.dumps({
        "name": name or path.stem,
        "method": method.value,
        "platform": "PS4",
        "title_ids": title_ids,
        "game_versions": versions,
        "sha256": hashlib.sha256(data).hexdigest(),
        "dependencies": ["goldhen"] + (["ps4debug"] if method is Method.PS4DEBUG_ELF else []),
        "known_issues": [],
        "offline_only": True,
        "created_by": "bo2-injector (user-verified)",
    }, indent=2))
    return out
