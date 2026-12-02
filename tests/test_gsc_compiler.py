"""Tests for bo2inject/gsc_compiler.py: compiler discovery, executable
validation (not just file-exists), and path handling for spaces/
permissions. These run real subprocesses (no PS4/GoldHEN/ps4debug
involved) and prove the actual behavior of find_compiler()/check_compiler()/
compile_source() - not a real gsc-tool build, which is not available in
this environment (see README's compiler setup section for the verified
build steps for a real one)."""
from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from bo2inject.formats import gsc
from bo2inject.gsc_compiler import CompileError, check_compiler, compile_source, find_compiler


def _write_script(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


# ------------------------------------------------------------- discovery --
def test_find_compiler_not_found():
    assert find_compiler("definitely-not-a-real-gsc-tool-binary") is None


def test_find_compiler_direct_path(tmp_path):
    exe = tmp_path / "gsc-tool"
    _write_script(exe, "pass\n")
    assert find_compiler(str(exe)) == str(exe)


def test_find_compiler_path_with_spaces(tmp_path):
    d = tmp_path / "My GSC Tool Build"
    d.mkdir()
    exe = d / "gsc tool"
    _write_script(exe, "pass\n")
    assert find_compiler(str(exe)) == str(exe)


# -------------------------------------------------------------- check_compiler --
def test_check_compiler_missing():
    r = check_compiler("definitely-not-a-real-gsc-tool-binary")
    assert not r.ok and r.path is None
    assert "not found" in r.detail


def test_check_compiler_not_executable(tmp_path):
    exe = tmp_path / "gsc-tool"
    exe.write_text("not actually executable content")
    exe.chmod(0o644)  # explicitly no execute bit
    r = check_compiler(str(exe))
    assert not r.ok and r.path == str(exe)
    assert "not executable" in r.detail
    assert "chmod +x" in r.detail


def test_check_compiler_runs_successfully(tmp_path):
    exe = tmp_path / "gsc-tool"
    _write_script(exe, 'print("gsc-tool v1.6.2")\n')
    r = check_compiler(str(exe))
    assert r.ok and r.path == str(exe)
    assert "gsc-tool v1.6.2" in r.detail


def test_check_compiler_detects_missing_shared_library(tmp_path):
    """Models the real, well-known glibc dynamic-linker error text (not
    invented) that a build with an unmet runtime dependency would print,
    and proves check_compiler() classifies it distinctly from a generic
    failure rather than just reporting a bare nonzero exit."""
    exe = tmp_path / "gsc-tool"
    _write_script(exe,
        'import sys\n'
        'sys.stderr.write("gsc-tool: error while loading shared libraries: libstdc++.so.6: '
        'cannot open shared object file: No such file or directory\\n")\n'
        'sys.exit(127)\n')
    r = check_compiler(str(exe))
    assert not r.ok
    assert "libstdc++.so.6" in r.detail
    assert "shared library" in r.detail


def test_check_compiler_exec_format_error_reported(tmp_path):
    """A binary built for the wrong architecture (e.g. an ARM build run on
    an x86-64 Kali box) fails at exec() with an OSError, not a subprocess
    return code; this must be reported, not silently misread as success."""
    exe = tmp_path / "gsc-tool"
    exe.write_bytes(b"\x7fELF\x02\x01\x01" + b"\x00" * 50)  # garbage, not runnable
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    r = check_compiler(str(exe))
    assert not r.ok and r.path == str(exe)


def test_check_compiler_path_with_spaces(tmp_path):
    d = tmp_path / "gsc tool dir"
    d.mkdir()
    exe = d / "gsc-tool"
    _write_script(exe, 'print("v1")\n')
    r = check_compiler(str(exe))
    assert r.ok, r.detail


# -------------------------------------------------------- compile_source --
def test_compile_source_handles_path_with_spaces(tmp_path):
    """Never builds a shell command by concatenating paths - argv is
    always a list - so a space anywhere in the compiler or source path
    must not break invocation or require quoting."""
    tool_dir = tmp_path / "My GSC Tool"
    tool_dir.mkdir()
    tool = tool_dir / "gsc-tool"
    _write_script(tool, f"""
import sys, pathlib
sys.path.insert(0, {str(Path(__file__).parent)!r})
from sim_console import build_t6
src = pathlib.Path(sys.argv[-1])
out = pathlib.Path("out"); out.mkdir()
(out / (src.stem + ".gscbin")).write_bytes(build_t6(seed=3))
""")
    src_dir = tmp_path / "My Scripts"
    src_dir.mkdir()
    src = src_dir / "menu with spaces.gsc"
    src.write_text("init() {\n\tlevel thread foo();\n}\n")
    r = compile_source(src, str(tool), ["-m", "comp", "-g", "t6", "-s", "pc", "{input}"])
    assert gsc.parse(r.data).ok


def test_compile_source_not_executable_gives_clear_error(tmp_path):
    exe = tmp_path / "gsc-tool"
    exe.write_text("junk")
    exe.chmod(0o644)
    src = tmp_path / "menu.gsc"
    src.write_text("init() {}\n")
    with pytest.raises(CompileError, match="could not run compiler|not found"):
        compile_source(src, str(exe), ["{input}"])
