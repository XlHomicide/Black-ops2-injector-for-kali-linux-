"""Compile GSC source with an external compiler (default: xensik/gsc-tool).

gsc-tool documents T6 support for PC, PS3, Xbox 360 and Wii U, with the
syntax `gsc-tool -m comp -g t6 -s <system> <file.gsc>`; compile mode writes
a `.gscbin`. It has no PS4 T6 target. Because the PS4 port is little-endian
x86-64, the PC (`-s pc`) output has the right byte order, and the injector
additionally checks it against the game's own script before writing it.

The output location is not documented upstream, so we run the compiler in a
private temp directory and take whichever new file starts with the T6 magic.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .formats import gsc


class CompileError(Exception):
    pass


@dataclass
class CompileResult:
    data: bytes
    output_name: str
    log: str


def find_compiler(cmd: str) -> str | None:
    p = Path(cmd).expanduser()
    if p.is_file():
        return str(p)
    return shutil.which(cmd)


def compile_source(source: Path, compiler: str, args: list[str], timeout: float = 60.0) -> CompileResult:
    exe = find_compiler(compiler)
    if not exe:
        raise CompileError(
            f"GSC compiler '{compiler}' not found. Install gsc-tool (github.com/xensik/gsc-tool) "
            "and set [gsc] compiler in the config, or select an already-compiled script.")
    with tempfile.TemporaryDirectory(prefix="bo2gsc-") as tmp:
        tmpd = Path(tmp)
        src = tmpd / source.name
        shutil.copy2(source, src)
        # copy sibling .gsc files so #include of local scripts works
        for sib in source.parent.glob("*.gsc"):
            if sib != source and not (tmpd / sib.name).exists():
                shutil.copy2(sib, tmpd / sib.name)
        before = {p for p in tmpd.rglob("*") if p.is_file()}
        argv = [exe] + [a.replace("{input}", str(src)).replace("{workdir}", str(tmpd)) for a in args]
        try:
            proc = subprocess.run(argv, cwd=tmpd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise CompileError(f"compiler timed out after {timeout:.0f}s") from e
        except OSError as e:
            raise CompileError(f"could not run compiler: {e}") from e
        log = (proc.stdout + proc.stderr).strip()
        produced = []
        for p in tmpd.rglob("*"):
            if p.is_file() and p not in before:
                data = p.read_bytes()
                if gsc.is_compiled(data):
                    produced.append((p, data))
        if proc.returncode != 0 or not produced:
            raise CompileError(f"compilation failed (exit {proc.returncode}):\n{log or 'no output'}")
        if len(produced) > 1:
            # prefer the file named after the input
            named = [x for x in produced if x[0].stem == source.stem]
            produced = named or produced
        out, data = produced[0]
        return CompileResult(data=data, output_name=out.name, log=log)
