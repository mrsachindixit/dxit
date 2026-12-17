"""The Rust outline (dxit.rust_outline) against hand-written gold, and the outline, slice, at,
where and changed commands on a .rs fixture.

own-parser check pending: no rustc on the build laptop.
"""

import json
import shutil
from pathlib import Path

import pytest

from dxit import worktree
from dxit.cli import main
from dxit.rust_outline import parse_rust

FIXTURES = Path(__file__).parent / "fixtures" / "rust"


def rows(source: bytes) -> list[list]:
    return [[m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent]
            for m in parse_rust(source).members]


@pytest.mark.parametrize("name", ["sample", "generics", "broken", "empty"])
def test_outline_matches_the_hand_gold(name):
    source = (FIXTURES / f"{name}.rs").read_bytes()
    gold = json.loads((FIXTURES / f"{name}.outline.json").read_text(encoding="utf-8"))
    assert rows(source) == gold


def test_broken_file_is_partial_and_keeps_what_parsed():
    o = parse_rust((FIXTURES / "broken.rs").read_bytes())
    assert o.partial
    assert [m.name for m in o.members] == ["good", "broken"]
    assert not parse_rust((FIXTURES / "sample.rs").read_bytes()).partial


def test_signatures():
    sig = {(m.name, m.start_line): m.signature for m in parse_rust((FIXTURES / "sample.rs").read_bytes()).members}
    assert sig[("Point", 4)] == "pub struct Point<T>"
    assert sig[("x", 7)] == "pub x: T"
    assert sig[("Point", 13)] == "impl<T> Point<T>"
    assert sig[("new", 15)] == "pub fn new(x: T, y: i32) -> Self"
    assert sig[("area", 28)] == "fn area(&self) -> f64"
    assert sig[("Blue", 42)] == "Blue = 3"
    assert sig[("Alias", 46)] == "type Alias = Point<i32>"
    assert sig[("MAX", 49)] == "const MAX: i32 = 100"
    gen = {(m.name, m.start_line): m.signature for m in parse_rust((FIXTURES / "generics.rs").read_bytes()).members}
    assert gen[("Holder", 5)] == "pub struct Holder<T> where T: Clone"
    assert gen[("Holder", 18)] == "impl<T: Clone> Get for Holder<T>"
    assert gen[("Output", 19)] == "type Output = T"


def test_doc_comments_and_attributes():
    doc = {(m.name, m.start_line): (m.doc_start, m.doc_end)
           for m in parse_rust((FIXTURES / "sample.rs").read_bytes()).members}
    assert doc[("Point", 4)] == (3, 3)  # the doc is above the #[derive] attribute
    assert doc[("x", 7)] == (6, 6)
    assert doc[("Red", 39)] == (38, 38)
    assert doc[("Blue", 42)] == (None, None)
    # the attribute is part of the member's start line
    point = next(m for m in parse_rust((FIXTURES / "sample.rs").read_bytes()).members if m.name == "Point")
    assert (point.start_line, point.end_line) == (4, 11)


def test_crlf_and_bom_give_the_same_rows():
    source = (FIXTURES / "sample.rs").read_bytes()
    assert rows(source.replace(b"\n", b"\r\n")) == rows(source)
    assert rows(b"\xef\xbb\xbf" + source) == rows(source)


def test_empty_file():
    assert parse_rust(b"").members == () and parse_rust(b"").line_count == 0


# --------------------------------------------------------------------------- the commands


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    shutil.copy(FIXTURES / "sample.rs", root / "sample.rs")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree, "head_files", lambda r: {})
    return root


def test_outline_command(repo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.rs")
    assert code == 0
    assert out.splitlines()[0] == "# sample.rs  52 lines  syntax  fresh"
    assert "pub struct Point<T>  L4-L11" in out
    assert "  pub fn new(x: T, y: i32) -> Self  L15-L17" in out


def test_slice_and_where_and_at(repo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.rs", "Point.new")
    assert code == 0 and out.splitlines()[0] == "# sample.rs  Point.new  L15-L17  syntax  fresh  doc:L14"
    code, out, _ = dx(capsys, "where", "sample.rs", "Color.Green")
    assert code == 0 and out.splitlines()[1] == "Green:41  Green  L41  doc:L40"
    code, out, _ = dx(capsys, "at", "sample.rs:7")
    assert code == 0
    assert "pub struct Point<T>  L4-L11" in out and "pub x: T  L7" in out


def test_changed_maps_rust_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [("sample.rs", "0" * 40)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(7, 1)])
    code, out, _ = dx(capsys, "changed")
    assert code == 0
    assert "sample.rs  pub struct Point<T>  L4-L11" in out
    assert "sample.rs  pub x: T  L7" in out
