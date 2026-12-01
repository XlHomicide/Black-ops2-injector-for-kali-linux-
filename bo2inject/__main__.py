"""Entry point.

  python -m bo2inject                 # GUI
  python -m bo2inject status [--host IP]
  python -m bo2inject analyze FILE [--host IP]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import config as config_mod, logsetup


def _cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="bo2inject")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("status", help="probe the console and print status")
    s.add_argument("--host")
    a = sub.add_parser("analyze", help="check a payload's compatibility")
    a.add_argument("file", type=Path)
    a.add_argument("--host", help="also detect the game on this console")
    args = ap.parse_args(argv)

    from .compat import analyze
    from .injector import InjectError, Injector

    cfg = config_mod.load()
    logsetup.setup(cfg.log_file)
    profile = cfg.games["bo2"]
    if getattr(args, "host", None):
        cfg.console.host = args.host
    st = None
    if args.cmd == "status" or cfg.console.host:
        try:
            st = Injector(cfg, profile).probe(lambda p, m: print(f"[{p:3}%] {m}", file=sys.stderr))
        except InjectError as e:
            print(f"error: {e}", file=sys.stderr)
            if args.cmd == "status":
                return 2
    if st:
        g = st.game
        print(f"Console     {st.host}  reachable={st.reachable}  ports={st.open_ports}")
        print(f"GoldHEN     {'detected' if st.goldhen else 'NOT detected'}  ({st.goldhen_detail})")
        print(f"ps4debug    {st.ps4debug_version or 'not running'}")
        print(f"Game        {g.status_text}  TitleID={g.title_id or '-'}  Version={g.version or '-'}  ({g.version_source or '-'})")
        for e in st.errors + g.notes:
            print(f"  note: {e}")
    if args.cmd == "analyze":
        data = args.file.read_bytes()
        r = analyze(args.file, data, cfg, profile, st.game if st else None,
                    goldhen_ok=st.goldhen if st else None, ps4debug_ok=st.ps4debug if st else None)
        print(r.summary())
        return 1 if r.blocked else 0
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("status", "analyze", "-h", "--help"):
        return _cli(sys.argv[1:])
    from .gui.app import main as gui_main
    return gui_main()


if __name__ == "__main__":
    sys.exit(main())
