"""The Go outline (dxit.go_outline) against hand-written gold, and the outline, slice, at,
where and changed commands on a .go fixture.

own-parser check pending: no go tool on the build laptop.
"""

import json
import shutil
from pathlib import Path

import pytest

from dxit import worktree
from dxit.cli import main
from dxit.go_outline import parse_go
from dxit.render import render_outline

FIXTURES = Path(__file__).parent / "fixtures" / "go"


def rows(source: bytes) -> list[list]:
    return [[m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent]
            for m in parse_go(source).members]


@pytest.mark.parametrize("name", ["sample", "signature", "broken", "empty"])
def test_outline_matches_the_hand_gold(name):
    source = (FIXTURES / f"{name}.go").read_bytes()
    gold = json.loads((FIXTURES / f"{name}.outline.json").read_text(encoding="utf-8"))
    assert rows(source) == gold


def test_broken_file_is_partial_and_keeps_what_parsed():
    o = parse_go((FIXTURES / "broken.go").read_bytes())
    assert o.partial
    assert [m.name for m in o.members] == ["Good", "Broken"]
    assert not parse_go((FIXTURES / "sample.go").read_bytes()).partial


def test_signatures():
    sig = {(m.name, m.start_line): m.signature for m in parse_go((FIXTURES / "sample.go").read_bytes()).members}
    assert sig[("Greeter", 15)] == "type Greeter struct"
    assert sig[("Name", 17)] == "Name string"
    assert sig[("Base", 19)] == "*Base"
    assert sig[("Greet", 23)] == "func (g *Greeter) Greet(prefix string, times ...int) string"
    assert sig[("Greet", 32)] == "func Greet(name string) string"
    assert sig[("Box", 37)] == "type Box[T any] struct"
    assert sig[("Alias", 47)] == "type Alias = Greeter"
    assert sig[("Stringer", 50)] == "type Stringer interface"
    assert sig[("String", 52)] == "String() string"
    join = {m.name: m.signature for m in parse_go((FIXTURES / "signature.go").read_bytes()).members}
    assert join["Join"] == "func Join(separator string, parts ...string) (result string, count int)"
    assert join["A"] == "A int" and join["B"] == "B int"


def test_doc_comments_are_recorded():
    doc = {(m.name, m.start_line): (m.doc_start, m.doc_end)
           for m in parse_go((FIXTURES / "sample.go").read_bytes()).members}
    assert doc[("MaxSize", 6)] == (5, 5)
    assert doc[("Greeter", 15)] == (14, 14)
    assert doc[("Name", 17)] == (16, 16)
    assert doc[("Greet", 23)] == (22, 22)
    assert doc[("String", 52)] == (51, 51)
    assert doc[("Count", 18)] == (None, None)
    assert doc[("Len", 53)] == (None, None)


def test_crlf_and_bom_give_the_same_rows():
    source = (FIXTURES / "sample.go").read_bytes()
    assert rows(source.replace(b"\n", b"\r\n")) == rows(source)
    assert rows(b"\xef\xbb\xbf" + source) == rows(source)


def test_empty_and_members_line_count():
    assert parse_go(b"").members == () and parse_go(b"").line_count == 0
    assert parse_go((FIXTURES / "sample.go").read_bytes()).line_count == 54


# --------------------------------------------------------------------------- the commands


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    shutil.copy(FIXTURES / "sample.go", root / "sample.go")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree, "head_files", lambda r: {})
    return root


def test_outline_command(repo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.go")
    assert code == 0
    assert out.splitlines()[0] == "# sample.go  54 lines  syntax  fresh"
    assert "type Greeter struct  L15-L20" in out
    assert "  func (g *Greeter) Greet(prefix string, times ...int) string  L23-L25" in out


def test_slice_and_where_and_at(repo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.go", "Greeter.Greet")
    assert code == 0 and out.splitlines()[0] == "# sample.go  Greeter.Greet  L23-L25  syntax  fresh  doc:L22"
    code, out, _ = dx(capsys, "where", "sample.go", "Greeter.Name")
    assert code == 0 and out.splitlines()[0] == "# sample.go  Greeter.Name  1 match  syntax  cached"
    assert out.splitlines()[1] == "Name:17  Name string  L17  doc:L16"
    code, out, _ = dx(capsys, "at", "sample.go:17")
    assert code == 0
    assert "type Greeter struct  L15-L20" in out and "Name string  L17" in out


def test_changed_maps_go_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [("sample.go", "0" * 40)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(17, 1)])
    code, out, _ = dx(capsys, "changed")
    assert code == 0
    assert "sample.go  type Greeter struct  L15-L20" in out
    assert "sample.go  Name string  L17" in out
