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

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .formats import gsc

VERSION_CHECK_TIMEOUT = 5.0
# Real, well-known glibc dynamic-linker error text (ld.so), not invented:
# this is what `ld-linux` prints on both a missing shared library and an
# unresolved symbol inside one, so both are reported the same way.
_MISSING_SO_RE = re.compile(r"error while loading shared libraries: ([^\s:]+)")


class CompileError(Exception):
    pass


@dataclass
class CompileResult:
    data: bytes
    output_name: str
    log: str


@dataclass
class CompilerCheck:
    """Result of actually trying to run a compiler, not just locating a
    file. `ok=True` means the OS executed it and it produced output
    consistent with a working CLI tool - never asserted from the file's
    existence or executable bit alone."""
    ok: bool
    path: str | None
    detail: str


def find_compiler(cmd: str) -> str | None:
    p = Path(cmd).expanduser()
    if p.is_file():
        return str(p)
    return shutil.which(cmd)


def check_compiler(cmd: str, timeout: float = VERSION_CHECK_TIMEOUT) -> CompilerCheck:
    """Resolve `cmd` and verify it can actually be executed, distinguishing
    "not found" from "found but not executable" from "found but a missing
    shared library/dependency prevents it from running" from "runs" -
    rather than reporting a bare file-exists check as success. gsc-tool's
    own documented flags list "-v, --version" (see README), so that is what
    is invoked; no exit code or output format beyond "the process started
    and the OS was able to exec it" is assumed, since gsc-tool's argument
    parser internals are not part of what this project has verified.

    argv is always a list passed straight to subprocess.run (never
    shell=True, never a concatenated string), so spaces or shell
    metacharacters anywhere in `cmd`'s path are inert - this also holds for
    compile_source() below.
    """
    exe = find_compiler(cmd)
    if not exe:
        return CompilerCheck(False, None, f"'{cmd}' is not a file and was not found on PATH")
    exe_path = Path(exe)
    if not os.access(exe_path, os.X_OK):
        return CompilerCheck(False, exe, f"{exe} exists but is not executable (run: chmod +x {exe!r})")
    try:
        # cwd is a disposable temp dir, never the app's/user's working
        # directory: a tool that doesn't recognise --version and falls
        # through to default behavior could otherwise write stray output
        # wherever this process happened to be running from.
        with tempfile.TemporaryDirectory(prefix="bo2gsc-check-") as cwd:
            proc = subprocess.run([exe, "--version"], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except PermissionError as e:
        return CompilerCheck(False, exe, f"{exe} could not be executed (permission denied): {e}")
    except OSError as e:
        # e.g. "[Errno 8] Exec format error" for a binary built for the
        # wrong architecture, or a script with no/a broken shebang line
        return CompilerCheck(False, exe, f"{exe} could not be executed by the OS: {e}")
    except subprocess.TimeoutExpired:
        return CompilerCheck(False, exe, f"{exe} did not exit within {timeout:.0f}s (may be waiting on stdin)")
    combined = (proc.stdout + proc.stderr)
    missing_so = _MISSING_SO_RE.search(combined)
    if missing_so:
        return CompilerCheck(False, exe, f"{exe} is missing a shared library it needs: {missing_so.group(1)} "
                                        "(rebuild gsc-tool's dependencies, or install that library package)")
    first_line = next((ln.strip() for ln in combined.splitlines() if ln.strip()), "")
    return CompilerCheck(True, exe, f"runs: {first_line}" if first_line else
                         f"ran (exit {proc.returncode}) with no output for --version")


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
