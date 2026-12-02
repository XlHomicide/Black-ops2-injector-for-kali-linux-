"""Unit tests for bo2inject/menu_library.py's scan of a local SPOMEN-style
library/ folder. Uses a small synthetic library built in tmp_path - not the
real SPOMEN checkout, which may not be present on every machine running
this suite - but the same layout: <root>/{mp,zm,gm}/<Pack Name>/... .gsc
(+ optional NOTES.txt), one relative "maps/..." path per script.
"""
from __future__ import annotations

from pathlib import Path

from bo2inject import menu_library as ml
from sim_console import build_t6


def _write_pack(root: Path, mode: str, name: str, files: dict[str, bytes], notes: str | None = None) -> Path:
    pack_dir = root / mode / name
    for rel, data in files.items():
        p = pack_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    if notes is not None:
        (pack_dir / "NOTES.txt").write_text(notes, encoding="utf-8")
    return pack_dir


def test_scan_missing_root_returns_empty_not_an_error(tmp_path):
    out = ml.scan(tmp_path / "does_not_exist")
    assert out == {"mp": [], "zm": [], "gm": []}


def test_scan_no_root_configured(tmp_path):
    assert ml.scan("") == {"mp": [], "zm": [], "gm": []}
    assert ml.scan(None) == {"mp": [], "zm": [], "gm": []}


def test_scan_finds_a_valid_pack_with_notes(tmp_path):
    script = build_t6(seed=1)
    _write_pack(tmp_path, "mp", "Example Menu",
               {"maps/mp/gametypes/_clientids.gsc": script},
               notes="Example Menu  [Multiplayer]\nSome notes here.\n")
    out = ml.scan(tmp_path)
    assert len(out["mp"]) == 1
    pack = out["mp"][0]
    assert pack.name == "Example Menu"
    assert pack.mode == "mp"
    assert pack.mode_label == "Multiplayer"
    assert not pack.has_problems
    assert len(pack.scripts) == 1
    s = pack.scripts[0]
    assert s.valid and s.target == "maps/mp/gametypes/_clientids.gsc"
    assert pack.total_bytes == len(script)
    assert "Some notes here." in pack.notes
    assert out["zm"] == [] and out["gm"] == []


def test_scan_multi_file_pack_lists_every_file(tmp_path):
    a, b = build_t6(seed=2), build_t6(seed=3, body_len=0x500)
    _write_pack(tmp_path, "mp", "Multi Pack", {
        "maps/mp/_development_dvars.gsc": a,
        "maps/mp/gametypes/_rank.gsc": b,
    })
    pack = ml.scan(tmp_path)["mp"][0]
    assert {s.target for s in pack.scripts} == {"maps/mp/_development_dvars.gsc", "maps/mp/gametypes/_rank.gsc"}
    assert all(s.valid for s in pack.scripts)
    assert pack.total_bytes == len(a) + len(b)


def test_scan_reports_invalid_script_without_dropping_it(tmp_path):
    """A corrupt/non-T6 .gsc file must still be LISTED (never silently
    skipped), just marked invalid with a reason - "report any missing or
    unsupported files" means they still show up in the pack."""
    _write_pack(tmp_path, "zm", "Broken Pack", {
        "maps/mp/gametypes_zm/_clientids.gsc": b"not a real compiled script",
    })
    pack = ml.scan(tmp_path)["zm"][0]
    assert pack.has_problems
    assert pack.valid_scripts == []
    s = pack.scripts[0]
    assert not s.valid
    assert "T6 magic" in s.problem or "magic" in s.problem


def test_scan_reports_non_maps_prefixed_target_as_unsupported(tmp_path):
    script = build_t6(seed=4)
    _write_pack(tmp_path, "gm", "Odd Pack", {"not_a_slot/weird.gsc": script})
    pack = ml.scan(tmp_path)["gm"][0]
    s = pack.scripts[0]
    assert not s.valid
    assert "maps/" in s.problem


def test_scan_skips_pack_folder_with_no_gsc_files(tmp_path):
    """A pack directory with only a NOTES.txt (or nothing usable) is not
    reported as a pack at all - never invented from nothing."""
    empty = tmp_path / "mp" / "Empty"
    empty.mkdir(parents=True)
    (empty / "NOTES.txt").write_text("nothing here")
    assert ml.scan(tmp_path)["mp"] == []


def test_scan_three_modes_independent(tmp_path):
    script = build_t6(seed=5)
    _write_pack(tmp_path, "mp", "MP Pack", {"maps/mp/gametypes/_clientids.gsc": script})
    _write_pack(tmp_path, "zm", "ZM Pack", {"maps/mp/gametypes_zm/_clientids.gsc": script})
    _write_pack(tmp_path, "gm", "GM Pack", {"maps/mp/_development_dvars.gsc": script})
    out = ml.scan(tmp_path)
    assert [p.name for p in out["mp"]] == ["MP Pack"]
    assert [p.name for p in out["zm"]] == ["ZM Pack"]
    assert [p.name for p in out["gm"]] == ["GM Pack"]


def test_scan_sorts_packs_case_insensitively(tmp_path):
    script = build_t6(seed=6)
    for name in ("zebra", "Apple", "mango"):
        _write_pack(tmp_path, "mp", name, {"maps/mp/gametypes/_clientids.gsc": script})
    names = [p.name for p in ml.scan(tmp_path)["mp"]]
    assert names == ["Apple", "mango", "zebra"]
