"""The Kotlin outline (dxit.kotlin_outline) against hand-written gold, and the outline, slice,
at, where and changed commands on a .kt fixture (and a .kts script).

own-parser check pending: no kotlinc on the build laptop.
"""

import json
import shutil
from pathlib import Path

import pytest

from dxit import worktree
from dxit.cli import main
from dxit.kotlin_outline import parse_kotlin

FIXTURES = Path(__file__).parent / "fixtures" / "kotlin"


def rows(source: bytes) -> list[list]:
    return [[m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent]
            for m in parse_kotlin(source).members]


def gold(name: str) -> list[list]:
    return json.loads((FIXTURES / f"{name}.outline.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name,ext", [("sample", "kt"), ("broken", "kt"), ("script", "kts"), ("empty", "kt")])
def test_outline_matches_the_hand_gold(name, ext):
    assert rows((FIXTURES / f"{name}.{ext}").read_bytes()) == gold(name)


def test_broken_file_is_partial_and_keeps_what_parsed():
    o = parse_kotlin((FIXTURES / "broken.kt").read_bytes())
    assert o.partial
    assert [m.name for m in o.members] == ["good", "broken"]
    assert not parse_kotlin((FIXTURES / "sample.kt").read_bytes()).partial


def test_signatures():
    sig = {(m.name, m.start_line): m.signature for m in parse_kotlin((FIXTURES / "sample.kt").read_bytes()).members}
    assert sig[("Greeter", 6)] == "class Greeter<T>(val name: String)"
    assert sig[("upper", 7)] == "val upper: String"
    assert sig[("Greeter", 14)] == "constructor(name: String, n: Int) : this(name)"
    assert sig[("greet", 21)] == "fun greet(prefix: String, vararg more: String): String"
    assert sig[("Named", 33)] == "interface Named"
    assert sig[("Point", 41)] == "data class Point(val x: Int, val y: Int)"
    assert sig[("Color", 46)] == "enum class Color"
    assert sig[("Str", 63)] == "typealias Str = String"


def test_doc_comments():
    doc = {(m.name, m.start_line): (m.doc_start, m.doc_end)
           for m in parse_kotlin((FIXTURES / "sample.kt").read_bytes()).members}
    assert doc[("Greeter", 6)] == (3, 5)
    assert doc[("greet", 21)] == (18, 20)
    assert doc[("upper", 7)] == (None, None)


def test_crlf_and_bom_give_the_same_rows():
    source = (FIXTURES / "sample.kt").read_bytes()
    assert rows(source.replace(b"\n", b"\r\n")) == rows(source)
    assert rows(b"\xef\xbb\xbf" + source) == rows(source)


def test_empty_file():
    assert parse_kotlin(b"").members == () and parse_kotlin(b"").line_count == 0


# --------------------------------------------------------------------------- the commands


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    shutil.copy(FIXTURES / "sample.kt", root / "sample.kt")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree, "head_files", lambda r: {})
    return root


def test_outline_command(repo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.kt")
    assert code == 0
    assert out.splitlines()[0] == "# sample.kt  68 lines  syntax  fresh"
    assert "class Greeter<T>(val name: String)  L6-L28" in out
    assert "  fun greet(prefix: String, vararg more: String): String  L21" in out


def test_slice_and_where_and_at(repo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.kt", "Greeter.greet")
    assert code == 0 and out.splitlines()[0] == "# sample.kt  Greeter.greet  2 candidates  syntax  fresh"
    code, out, _ = dx(capsys, "where", "sample.kt", "Named.name")
    assert code == 0 and out.splitlines()[1] == "name:34  val name: String  L34"
    code, out, _ = dx(capsys, "at", "sample.kt:7")
    assert code == 0
    assert "class Greeter<T>(val name: String)  L6-L28" in out and "val upper: String  L7" in out


def test_changed_maps_kotlin_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [("sample.kt", "0" * 40)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(7, 1)])
    code, out, _ = dx(capsys, "changed")
    assert code == 0
    assert "sample.kt  class Greeter<T>(val name: String)  L6-L28" in out
    assert "sample.kt  val upper: String  L7" in out
