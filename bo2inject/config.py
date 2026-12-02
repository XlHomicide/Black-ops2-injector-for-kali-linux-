"""Configuration loading/saving (TOML).

Search order: $BO2INJECT_CONFIG, ~/.config/bo2-injector/config.toml, then the
bundled config/config.toml. Saving always writes the user file.
"""
from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BUNDLED_CONFIG = PROJECT_ROOT / "config" / "config.toml"
USER_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "bo2-injector" / "config.toml"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "bo2-injector"


@dataclass
class ConsoleCfg:
    host: str = ""
    ftp_port: int = 2121
    binloader_port: int = 9090
    ps4debug_port: int = 744
    klog_port: int = 3232
    timeout: float = 5.0
    poll_interval: float = 10.0


@dataclass
class GoldHENCfg:
    root: str = "/data/GoldHEN"
    plugins_dir: str = "/data/GoldHEN/plugins"
    plugins_ini: str = "/data/GoldHEN/plugins.ini"


@dataclass
class PS4DebugCfg:
    payload_path: str = ""
    wait_seconds: float = 20.0
    notify: bool = True
    notify_type: int = 222


@dataclass
class GscCfg:
    target_script: str = "maps/mp/gametypes/_clientids.gsc"
    compiler: str = "gsc-tool"
    compiler_args: list[str] = field(default_factory=lambda: ["-m", "comp", "-g", "t6", "-s", "pc", "{input}"])
    name_offset: int = -1
    buffer_offset: int = -1
    len_offset: int = -1
    asset_address: int = 0
    scan_exec: bool = False
    max_region_mb: float = 1024.0
    max_scan_mb: float = 4096.0
    chunk_kb: int = 1024
    # Try the game's own DB_FindXAssetHeader (via ps4debug RPC call) before
    # falling back to the memory scan above - adapted from SPOMEN
    # (aban-waleed/SPOMEN), a working BO2 PS4 injector, which locates
    # script assets this way instead of scanning for a name string. Never
    # trusted blindly: the result is still validated (T6 GSC magic +
    # consistent length) before use, and any failure (signature not
    # found, RPC error, invalid result) falls back to the scan below
    # automatically. Disable if this ever misbehaves on your build.
    use_db_lookup: bool = True
    # Try a direct memory scan for the T6 GSC magic itself (reading the
    # script's own embedded name, not a separate name-string pointer) if
    # DB_FindXAssetHeader didn't apply - adapted from SPOMEN's GscSpy.Scan().
    # Likely explanation for "found the name but no pointer to it
    # validated": T6/arc-family engines resolve assets by hash (see
    # xensik/gsc-tool), so no literal pointer to the name string may exist
    # at all, even though the name is genuinely present as embedded data in
    # the loaded script. Pure memory reads only - no RPC/code execution,
    # independent of use_db_lookup. Always re-validated before use; falls
    # back to the scan below on any failure.
    use_magic_scan: bool = True


@dataclass
class DeadOpsCfg:
    """DeadOps (github.com/ItsJokerZz/DeadOps, MIT) is a third-party GoldHEN
    plugin, not written or shipped by this project. It detours
    DB_FindXAssetHeader to redirect BO2 script loading to files dropped under
    its own folder, and can compile plain .gsc source for T6 on-console. None
    of this is confirmed for FW 14.02 / GoldHEN 2.4b18.14 / BO2 1.11 by its
    own documentation: you must obtain/build DeadOps.sprx yourself and load
    it (GoldHEN plugin or NexusFramework); this app only automates the
    documented file-drop + log-verification steps."""
    root: str = "/data/DeadOps"
    game_folder: str = "t6_mp"          # t6_mp (BO2 MP), t6_zm (BO2 Zombies), t6_sp (BO2 Campaign)
    log_path: str = "/data/DeadOps/log.txt"
    poll_seconds: float = 15.0
    poll_interval: float = 1.0


@dataclass
class GameProfile:
    key: str
    name: str
    title_match: list[str] = field(default_factory=list)
    title_ids: list[str] = field(default_factory=list)
    supported_versions: list[str] = field(default_factory=list)
    process_names: list[str] = field(default_factory=lambda: ["eboot.bin"])


@dataclass
class KnownIssue:
    sha256: str
    reason: str
    block: bool = True


@dataclass
class Config:
    console: ConsoleCfg = field(default_factory=ConsoleCfg)
    goldhen: GoldHENCfg = field(default_factory=GoldHENCfg)
    ps4debug: PS4DebugCfg = field(default_factory=PS4DebugCfg)
    gsc: GscCfg = field(default_factory=GscCfg)
    deadops: DeadOpsCfg = field(default_factory=DeadOpsCfg)
    games: dict[str, GameProfile] = field(default_factory=dict)
    known_issues: list[KnownIssue] = field(default_factory=list)
    payload_dir: str = "~/bo2-payloads"
    # Menu-pack library browsed from the GSC tab - see menu_library.py.
    # Defaults to this project's own bundled copy of SPOMEN's
    # (github.com/aban-waleed/SPOMEN) library/ folder, included with
    # permission from its author; falls back to "" (picker shows nothing)
    # if that folder isn't present. Set to a different path to point at
    # a separate checkout instead.
    menu_library: str = field(default_factory=lambda: str(PROJECT_ROOT / "library")
                              if (PROJECT_ROOT / "library").is_dir() else "")
    source: Path | None = None

    @property
    def history_file(self) -> Path:
        return STATE_DIR / "history.jsonl"

    @property
    def log_file(self) -> Path:
        return STATE_DIR / "injector.log"


def _fill(dc, data: dict):
    """Copy fields from a parsed TOML table onto a config dataclass.

    Coerces int->float where the field expects a float (TOML has no
    distinct "float literal with no fraction" requirement so `poll_interval
    = 10` is valid TOML but parses as int). Any other type mismatch (e.g. a
    string where a number or bool is expected) is rejected and logged
    instead of being silently stored and breaking later arithmetic/ports -
    the field keeps its default.
    """
    for k, v in (data or {}).items():
        if not hasattr(dc, k):
            continue
        cur = getattr(dc, k)
        if isinstance(cur, bool):
            if not isinstance(v, bool):
                log.warning("config: %s.%s expects true/false, got %r; keeping default", type(dc).__name__, k, v)
                continue
        elif isinstance(cur, float):
            if isinstance(v, int):
                v = float(v)
            elif not isinstance(v, float):
                log.warning("config: %s.%s expects a number, got %r; keeping default", type(dc).__name__, k, v)
                continue
        elif isinstance(cur, int):
            if not isinstance(v, int):
                log.warning("config: %s.%s expects an integer, got %r; keeping default", type(dc).__name__, k, v)
                continue
        elif isinstance(cur, list):
            if not isinstance(v, list):
                log.warning("config: %s.%s expects a list, got %r; keeping default", type(dc).__name__, k, v)
                continue
        elif isinstance(cur, str) and not isinstance(v, str):
            log.warning("config: %s.%s expects a string, got %r; keeping default", type(dc).__name__, k, v)
            continue
        setattr(dc, k, v)
    return dc


def find_config_path() -> Path:
    env = os.environ.get("BO2INJECT_CONFIG")
    if env:
        return Path(env).expanduser()
    if USER_CONFIG.exists():
        return USER_CONFIG
    return BUNDLED_CONFIG


def load(path: Path | None = None) -> Config:
    path = path or find_config_path()
    data: dict = {}
    if path.exists():
        with open(path, "rb") as f:
            data = tomllib.load(f)
    cfg = Config(source=path)
    _fill(cfg.console, data.get("console"))
    _fill(cfg.goldhen, data.get("goldhen"))
    _fill(cfg.ps4debug, data.get("ps4debug"))
    _fill(cfg.gsc, data.get("gsc"))
    _fill(cfg.deadops, data.get("deadops"))
    cfg.payload_dir = data.get("paths", {}).get("payload_dir", cfg.payload_dir)
    cfg.menu_library = data.get("paths", {}).get("menu_library", cfg.menu_library)
    if not cfg.menu_library:
        # A config.toml saved by an earlier version of this app (before
        # the library was bundled) always wrote an explicit
        # menu_library = "" into [paths] - that saved empty string is
        # indistinguishable from "not configured" and would otherwise
        # silently and permanently override the bundled-library default
        # above, since it's present in the file rather than absent from
        # it. Treat empty the same as absent: fall back to the bundled
        # copy if it's actually there.
        bundled = PROJECT_ROOT / "library"
        if bundled.is_dir():
            cfg.menu_library = str(bundled)
    for key, g in data.get("games", {}).items():
        cfg.games[key] = _fill(GameProfile(key=key, name=g.get("name", key)), g)
    for ki in data.get("known_issues", []):
        if "sha256" in ki:
            cfg.known_issues.append(KnownIssue(ki["sha256"].lower(), ki.get("reason", ""), ki.get("block", True)))
    return cfg


# --- minimal TOML writer for our own schema --------------------------------
def _toml_val(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_val(x) for x in v) + "]"
    s = (str(v).replace("\\", "\\\\").replace('"', '\\"')
         .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return f'"{s}"'


def _table(name: str, obj, skip=()) -> list[str]:
    out = [f"[{name}]"]
    for k, v in vars(obj).items():
        if k not in skip:
            out.append(f"{k} = {_toml_val(v)}")
    return out + [""]


def save(cfg: Config, path: Path | None = None) -> Path:
    path = path or (cfg.source if cfg.source and cfg.source != BUNDLED_CONFIG else USER_CONFIG)
    lines = ["# bo2-injector configuration (written by the application)", ""]
    lines += _table("console", cfg.console)
    lines += _table("goldhen", cfg.goldhen)
    lines += _table("ps4debug", cfg.ps4debug)
    lines += _table("gsc", cfg.gsc)
    lines += _table("deadops", cfg.deadops)
    lines += ["[paths]", f"payload_dir = {_toml_val(cfg.payload_dir)}",
              f"menu_library = {_toml_val(cfg.menu_library)}", ""]
    for key, g in cfg.games.items():
        lines += _table(f"games.{key}", g, skip=("key",))
    for ki in cfg.known_issues:
        lines += ["[[known_issues]]", f"sha256 = {_toml_val(ki.sha256)}",
                  f"reason = {_toml_val(ki.reason)}", f"block = {_toml_val(ki.block)}", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines))
    tmp.replace(path)
    cfg.source = path
    return path
