"""The C# outline (dxit.csharp_outline) against hand-written gold, and the outline, slice, at,
where and changed commands on a .cs fixture.

own-parser check pending: no csc on the build laptop.
"""

import json
import shutil
from pathlib import Path

import pytest

from dxit import worktree
from dxit.cli import main
from dxit.csharp_outline import parse_csharp

FIXTURES = Path(__file__).parent / "fixtures" / "csharp"


def rows(source: bytes) -> list[list]:
    return [[m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent]
            for m in parse_csharp(source).members]


@pytest.mark.parametrize("name", ["sample", "nested", "broken", "empty"])
def test_outline_matches_the_hand_gold(name):
    source = (FIXTURES / f"{name}.cs").read_bytes()
    gold = json.loads((FIXTURES / f"{name}.outline.json").read_text(encoding="utf-8"))
    assert rows(source) == gold


def test_broken_file_is_partial_and_keeps_what_parsed():
    o = parse_csharp((FIXTURES / "broken.cs").read_bytes())
    assert o.partial
    assert [m.name for m in o.members] == ["Good", "Ok", "Bad", "Broken"]
    assert not parse_csharp((FIXTURES / "sample.cs").read_bytes()).partial


def test_signatures():
    sig = {(m.name, m.start_line): m.signature for m in parse_csharp((FIXTURES / "sample.cs").read_bytes()).members}
    assert sig[("Greeter", 6)] == "public class Greeter<T> : Base, IThing"
    assert sig[("Name", 10)] == "public string Name"
    assert sig[("_count", 12)] == "private int _count"
    assert sig[("Greeter", 15)] == "public Greeter(string name)"
    assert sig[("Greet", 21)] == "public string Greet(string prefix, params string[] more)"
    assert sig[("Green", 53)] == "Green = 2"
    assert sig[("Person", 57)] == "public record Person(string Name, int Age)"
    assert sig[("Adder", 60)] == "public delegate int Adder(int a, int b)"


def test_doc_comments_and_attributes():
    doc = {(m.name, m.start_line): (m.doc_start, m.doc_end)
           for m in parse_csharp((FIXTURES / "sample.cs").read_bytes()).members}
    assert doc[("Greeter", 6)] == (5, 5)
    assert doc[("Name", 10)] == (9, 9)
    assert doc[("Green", 53)] == (None, None)
    greeter = next(m for m in parse_csharp((FIXTURES / "sample.cs").read_bytes()).members if m.name == "Greeter")
    assert (greeter.start_line, greeter.end_line) == (6, 31)  # the [Obsolete] attribute is included


def test_nested_types_get_depth_and_parent():
    rows_ = rows((FIXTURES / "nested.cs").read_bytes())
    assert ["method", "Method", 5, 5, 2, "Outer.Inner"] in rows_
    assert ["field", "Field", 10, 10, 2, "Outer.Nested"] in rows_


def test_crlf_and_bom_give_the_same_rows():
    source = (FIXTURES / "sample.cs").read_bytes()
    assert rows(source.replace(b"\n", b"\r\n")) == rows(source)
    assert rows(b"\xef\xbb\xbf" + source) == rows(source)


def test_empty_file():
    assert parse_csharp(b"").members == () and parse_csharp(b"").line_count == 0


# --------------------------------------------------------------------------- the commands


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    shutil.copy(FIXTURES / "sample.cs", root / "sample.cs")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree, "head_files", lambda r: {})
    return root


def test_outline_command(repo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.cs")
    assert code == 0
    assert out.splitlines()[0] == "# sample.cs  61 lines  syntax  fresh"
    assert "public class Greeter<T> : Base, IThing  L6-L31" in out
    assert "  public string Greet(string prefix, params string[] more)  L21-L24" in out


def test_slice_and_where_and_at(repo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.cs", "Greeter.Greet")
    assert code == 0 and out.splitlines()[0] == "# sample.cs  Greeter.Greet  2 candidates  syntax  fresh"
    code, out, _ = dx(capsys, "slice", "sample.cs", "Greeter.Greet:27")
    assert code == 0 and out.splitlines()[0] == "# sample.cs  Greeter.Greet:27  L27-L30  syntax  cached  doc:L26"
    code, out, _ = dx(capsys, "where", "sample.cs", "Point.X")
    assert code == 0 and out.splitlines()[1] == "X:37  public int X  L37  doc:L36"
    code, out, _ = dx(capsys, "at", "sample.cs:10")
    assert code == 0
    assert "public class Greeter<T> : Base, IThing  L6-L31" in out and "public string Name  L10" in out


def test_changed_maps_csharp_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [("sample.cs", "0" * 40)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(10, 1)])
    code, out, _ = dx(capsys, "changed")
    assert code == 0
    assert "sample.cs  public class Greeter<T> : Base, IThing  L6-L31" in out
    assert "sample.cs  public string Name  L10" in out
