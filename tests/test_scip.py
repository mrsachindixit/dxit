"""Tests for the pure-Python SCIP reader, cache, staleness checks, and CLI integration."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from dxit import scip
from dxit.cli import main
from dxit.common import DxError


# --------------------------------------------------------------------------- minimal protobuf encoder for fixtures


def _varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field_varint(fnum: int, val: int) -> bytes:
    return _varint((fnum << 3) | 0) + _varint(val)


def _field_bytes(fnum: int, data: bytes) -> bytes:
    return _varint((fnum << 3) | 2) + _varint(len(data)) + data


def _field_str(fnum: int, text: str) -> bytes:
    return _field_bytes(fnum, text.encode("utf-8"))


def _packed_ints(fnum: int, vals: list[int]) -> bytes:
    payload = b"".join(_varint(v) for v in vals)
    return _field_bytes(fnum, payload)


def _occ(rng: list[int], symbol: str, roles: int = 0, enclosing: list[int] | None = None) -> bytes:
    out = _packed_ints(1, rng) + _field_str(2, symbol)
    if roles:
        out += _field_varint(3, roles)
    if enclosing:
        out += _packed_ints(7, enclosing)
    return out


def _sym_info(symbol: str, *, display: str = "", implements: list[str] | None = None) -> bytes:
    out = _field_str(1, symbol)
    for base in implements or []:
        rel = _field_str(1, base) + _field_varint(3, 1)  # is_implementation = True
        out += _field_bytes(3, rel)
    if display:
        out += _field_str(5, display)
    return out


def _doc(rel: str, language: str, occs: list[bytes], syms: list[bytes] | None = None) -> bytes:
    out = _field_str(1, rel) + _field_str(4, language)
    for o in occs:
        out += _field_bytes(2, o)
    for s in syms or []:
        out += _field_bytes(3, s)
    return out


def _build_scip(tool_name: str, tool_ver: str, docs: list[bytes]) -> bytes:
    tool_info = _field_str(1, tool_name) + _field_str(2, tool_ver)
    meta = _field_bytes(2, tool_info)
    out = _field_bytes(1, meta)
    for d in docs:
        out += _field_bytes(2, d)
    return out


def _dx(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


# --------------------------------------------------------------------------- fixture repository


@pytest.fixture
def ts_repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "tsapp"
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "shape.ts").write_text(
        "export interface Shape {\n  area(): number;\n}\n"
        "export class Circle implements Shape {\n  area(): number { return 1; }\n}\n"
        "export class FancyCircle extends Circle {}\n",
        encoding="utf-8",
    )
    (root / "src" / "app.ts").write_text(
        "import { Shape } from './shape';\n"
        "export function render(s: Shape): number {\n  return s.area();\n}\n",
        encoding="utf-8",
    )

    sym_shape = "scip-typescript npm tsapp 1.0.0 src/`shape.ts`/Shape#"
    sym_area = "scip-typescript npm tsapp 1.0.0 src/`shape.ts`/Shape#area()."
    sym_circle = "scip-typescript npm tsapp 1.0.0 src/`shape.ts`/Circle#"
    sym_fancy = "scip-typescript npm tsapp 1.0.0 src/`shape.ts`/FancyCircle#"
    sym_render = "scip-typescript npm tsapp 1.0.0 src/`app.ts`/render()."

    doc_shape = _doc(
        "src/shape.ts", "typescript",
        [
            _occ([0, 17, 22], sym_shape, scip.ROLE_DEFINITION, [0, 0, 2, 1]),
            _occ([1, 2, 6], sym_area, scip.ROLE_DEFINITION, [1, 2, 1, 18]),
            _occ([3, 13, 19], sym_circle, scip.ROLE_DEFINITION, [3, 0, 5, 1]),
            _occ([5, 13, 24], sym_fancy, scip.ROLE_DEFINITION, [5, 0, 5, 42]),
        ],
        [
            _sym_info(sym_shape, display="Shape"),
            _sym_info(sym_circle, display="Circle", implements=[sym_shape]),
            _sym_info(sym_fancy, display="FancyCircle", implements=[sym_circle]),
        ],
    )
    doc_app = _doc(
        "src/app.ts", "typescript",
        [
            _occ([0, 9, 14], sym_shape, scip.ROLE_IMPORT),
            _occ([1, 16, 22], sym_render, scip.ROLE_DEFINITION, [1, 0, 3, 1]),
            _occ([2, 11, 15], sym_area, scip.ROLE_READ_ACCESS),
        ],
        [_sym_info(sym_render, display="render")],
    )
    raw = _build_scip("scip-typescript", "0.4.0", [doc_shape, doc_app])
    scip_file = root / "index.scip"
    scip_file.write_bytes(raw)
    # Ensure index.scip mtime is slightly newer than source files so it starts fresh.
    now = time.time() + 2.0
    os.utime(scip_file, (now, now))
    monkeypatch.chdir(root)
    return root


# --------------------------------------------------------------------------- tests


def test_display_symbol_parses_scip_descriptors():
    assert scip.display_symbol("scip-python python pkg 1.0 pkg/core/Calc#area().") == ("pkg.core.Calc.area()", "area", "method")
    assert scip.display_symbol("scip-typescript npm app 1.0 src/`utils.ts`/Shape#") == ("src.utils.Shape", "Shape", "type")
    assert scip.display_symbol("local 7") == ("", "", "local")


def test_scip_callers_implementers_and_cache(ts_repo, capsys):
    # Auto-detects index.scip when no Java compiled classes exist!
    code, out, err = _dx(capsys, "callers", "Shape.area")
    assert (code, err) == (0, "")
    assert out.startswith("# callers src.shape.Shape.area()  1 call site(s) in 1 caller(s)  exact  fresh\n")
    assert "scip-typescript 0.4.0" in out
    assert "src.app.render()  1 call(s)  scip-ref  src/app.ts:3" in out

    # Second query hits SQLite cache!
    code, out2, err = _dx(capsys, "callers", "Shape.area")
    assert (code, err) == (0, "")
    assert out2.splitlines()[0].endswith("  exact  cached")

    # Implementers (transitive & direct)
    code, out_impl, err = _dx(capsys, "implementers", "Shape")
    assert (code, err) == (0, "")
    assert "src.shape.Circle" in out_impl
    assert "src.shape.FancyCircle  via src.shape.Circle" in out_impl

    code, out_direct, err = _dx(capsys, "implementers", "Shape", "--direct")
    assert (code, err) == (0, "")
    assert "src.shape.Circle" in out_direct
    assert "FancyCircle" not in out_direct


def test_scip_staleness_flag_and_impact_integration(ts_repo, monkeypatch, capsys):
    # Touch src/shape.ts newer than index.scip so staleness is flagged clearly!
    future = time.time() + 10.0
    os.utime(ts_repo / "src" / "shape.ts", (future, future))

    code, out, err = _dx(capsys, "callers", "Shape.area", "--scip", "index.scip")
    assert (code, err) == (0, "")
    assert "note: index.scip is stale (1 indexed file(s) modified" in out

    # dx impact integrates SCIP automatically for non-Java symbols!
    from dxit import githistory
    monkeypatch.setattr(githistory, "git", lambda r, *a: (1, ""))
    code, imp_out, err = _dx(capsys, "impact", "Shape.area")
    assert (code, err) == (0, "")
    assert "exact  fresh" in imp_out.splitlines()[0]
    assert "src.app.render() -> src.shape.Shape.area()" in imp_out
    assert "src.shape.Circle implements src.shape.Shape" in imp_out
    assert "index.scip is stale" in imp_out


def test_scip_rejects_corrupt_and_traversal_paths(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    bad = root / "bad.scip"
    bad.write_bytes(b"\x07\x07\x07")  # invalid wire type 7
    with pytest.raises(DxError, match="corrupt SCIP"):
        scip.load_scip(root, bad)

    # Path traversal document is silently skipped during parse
    evil_doc = _doc("../escape.ts", "typescript", [
        _occ([0, 0, 4], "scip-ts npm p 1 x#y().", scip.ROLE_DEFINITION)
    ])
    trav = root / "trav.scip"
    trav.write_bytes(_build_scip("test", "1", [evil_doc]))
    loaded = scip.load_scip(root, trav)
    assert loaded.documents == {}
