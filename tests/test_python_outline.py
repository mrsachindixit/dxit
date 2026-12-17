"""The Python outline (dxit.python_outline) against a gold independent of tree-sitter: Python's own
`ast` module, on fixtures and on real files of this repository."""

import ast
import re
import shutil
from pathlib import Path

import pytest

from dxit.cli import main
from dxit.python_outline import parse_python
from dxit.render import render_outline

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures" / "python"
CONSTANT = re.compile(r"_*[A-Z][A-Z0-9_]*")
REAL_FILES = [
    "src/dxit/network.py",
    "src/dxit/symindex.py",
    "src/dxit/common.py",
    "src/dxit/cli.py",
    "src/dxit/filedeps.py",
    "src/dxit/commands/symbols.py",
    "src/dxit/python_outline.py",
    "src/dxit/pyindex.py",
    "tests/conftest.py",
    "tests/test_symbols.py",
]


def ast_gold(source: bytes) -> list[tuple]:
    """(kind, name, start, end, depth, parent) of every class and def, and of the module-level
    UPPER_CASE assignments with a value, read with `ast`. A decorated definition starts at its first
    decorator."""
    tree = ast.parse(source)
    out = []

    def visit(node, parents: list[str], in_class: bool):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                is_class = isinstance(child, ast.ClassDef)
                kind = "class" if is_class else ("method" if in_class else "function")
                start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                out.append((kind, child.name, start, child.end_lineno, len(parents), ".".join(parents)))
                visit(child, [*parents, child.name], is_class)
            elif isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)):
                visit(child, parents, in_class)  # if, try, with, for ... keep the enclosing scope

    visit(tree, [], False)
    for stmt in tree.body:
        targets = []
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                targets += t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        for t in targets:
            if isinstance(t, ast.Name) and CONSTANT.fullmatch(t.id):
                out.append(("constant", t.id, stmt.lineno, stmt.end_lineno, 0, ""))
    return sorted(out, key=lambda r: (r[2], r[3], r[1]))


def rows(source: bytes) -> list[tuple]:
    o = parse_python(source)
    return sorted(((m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent) for m in o.members),
                  key=lambda r: (r[2], r[3], r[1]))


@pytest.mark.parametrize("rel", REAL_FILES)
def test_outline_matches_ast_on_real_files(rel):
    source = (ROOT / rel).read_bytes()
    assert rows(source) == ast_gold(source)
    assert not parse_python(source).partial


def test_outline_matches_ast_on_the_fixture():
    source = (FIXTURES / "sample.py").read_bytes()
    gold = ast_gold(source)
    assert rows(source) == gold
    names = [r[1] for r in gold]
    assert {"decorated", "fetch", "helper", "Inner", "method", "conditional", "json", "A", "B"} <= set(names)


SAMPLE_OUTLINE = """\
# tests/fixtures/python/sample.py  75 lines  syntax  fresh
MAX_SIZE  L6
DEFAULT_NAME: str  L7
A  L8
B  L8
FIRST  L9
SECOND  L9
TABLE  L11-L14
T  L16
def plain(a, b=2, *args, **kwargs)  L19-L20
def decorated(x: int) -> int  L23-L26
async def fetch(url: str, timeout: float = 1.0) -> bytes  L29-L32
class Outer(Generic[T], metaclass=type)  L35-L54
  def __init__(self, value: T) -> None  L40-L41
  def name(self) -> str  L43-L45
  async def run(self)  L47-L50
    def helper()  L48-L49
  class Inner  L52-L54
    def method(self)  L53-L54
def conditional()  L61-L62
def conditional()  L64-L65
class json  L70-L71
def plain(a)  L74-L75
"""


def test_outline_text_of_the_fixture():
    outline = parse_python((FIXTURES / "sample.py").read_bytes())
    assert render_outline("tests/fixtures/python/sample.py", outline, "fresh") == SAMPLE_OUTLINE


def test_trailing_comments_are_not_part_of_a_member():
    outline = parse_python((FIXTURES / "sample.py").read_bytes())
    inner = next(m for m in outline.members if m.name == "Inner")
    assert (inner.start_line, inner.end_line) == (52, 54)  # line 55 is a comment


def test_syntax_error_is_partial_and_keeps_what_parsed():
    source = (FIXTURES / "broken.py").read_bytes()
    with pytest.raises(SyntaxError):
        ast.parse(source)
    outline = parse_python(source)
    assert outline.partial
    assert [(m.name, m.start_line, m.end_line) for m in outline.members][:3] == [
        ("good", 4, 5), ("broken", 8, 9), ("After", 12, 14)]
    text = render_outline("broken.py", outline, "fresh")
    assert text.splitlines()[0] == "# broken.py  22 lines  syntax  fresh  partial"


def test_empty_and_bom_and_crlf():
    assert parse_python(b"").members == () and parse_python(b"").line_count == 0
    o = parse_python(b"\xef\xbb\xbfdef f():\r\n    return 1\r\n")
    assert [(m.signature, m.start_line, m.end_line) for m in o.members] == [("def f()", 1, 2)]


def test_signature_spanning_lines_and_comments():
    src = b"def f(\n    a,  # first\n    b: int = 2,\n) -> dict[\n    str, int\n]:\n    pass\n"
    (m,) = parse_python(src).members
    assert m.signature == "def f(a, b: int = 2) -> dict[str, int]"
    assert (m.start_line, m.end_line) == (1, 7)


def test_class_level_and_nested_constants_are_not_listed():
    src = b"class C:\n    LIMIT = 1\n\nif True:\n    INNER = 2\nx = OUTER = 3\n"
    assert [(m.kind, m.name) for m in parse_python(src).members] == [("class", "C"), ("constant", "OUTER")]


# --- the commands on a .py file -------------------------------------------------------------------


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def pyrepo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    shutil.copy(FIXTURES / "sample.py", tmp_path / "sample.py")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_outline_command_caches_python(pyrepo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.py")
    assert code == 0 and out == SAMPLE_OUTLINE.replace("tests/fixtures/python/sample.py", "sample.py")
    code, out, _ = dx(capsys, "outline", "sample.py")
    assert out.splitlines()[0] == "# sample.py  75 lines  syntax  cached"


def test_slice_selectors(pyrepo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.py", "Outer.Inner.method")
    assert code == 0 and out == ("# sample.py  Outer.Inner.method  L53-L54  syntax  fresh\n"
                                 "53\t        def method(self):\n54\t            pass\n")
    code, out, _ = dx(capsys, "slice", "sample.py", "plain")
    assert out.splitlines() == ["# sample.py  plain  2 candidates  syntax  cached",
                                "plain:19  def plain(a, b=2, *args, **kwargs)  L19-L20",
                                "plain:74  def plain(a)  L74-L75"]
    code, out, _ = dx(capsys, "slice", "sample.py", "plain:74")
    assert out.splitlines()[0] == "# sample.py  plain:74  L74-L75  syntax  cached"
    code, out, _ = dx(capsys, "slice", "sample.py", "decorated")
    assert out.splitlines()[1] == "23\t@functools.lru_cache(maxsize=None)"
    code, out, _ = dx(capsys, "slice", "sample.py", "TABLE")
    assert out.splitlines()[0] == "# sample.py  TABLE  L11-L14  syntax  cached"


def test_at_and_where(pyrepo, capsys):
    code, out, _ = dx(capsys, "at", "sample.py:49")
    assert out == ("# sample.py  line 49  syntax  fresh\nclass Outer(Generic[T], metaclass=type)  L35-L54\n"
                   "  async def run(self)  L47-L50\n    def helper()  L48-L49\n")
    code, out, _ = dx(capsys, "where", "sample.py", "Outer.name")
    assert out == "# sample.py  Outer.name  1 match  syntax  cached\nname:43  def name(self) -> str  L43-L45\n"


def test_unsupported_file_type(pyrepo, capsys):
    (pyrepo / "notes.txt").write_text("x")
    code, _, err = dx(capsys, "outline", "notes.txt")
    assert code == 1 and err == ("dx: unsupported file type '.txt' (only .java and .py and .ts and .tsx and .js "
                                 "and .jsx and .mjs and .cjs and .go and .rs and .cs and .kt and .kts and .md "
                                 "and .markdown): notes.txt\n")


def test_broken_file_outline_command(pyrepo, capsys):
    shutil.copy(FIXTURES / "broken.py", pyrepo / "broken.py")
    code, out, _ = dx(capsys, "outline", "broken.py")
    assert code == 0 and out.splitlines()[0] == "# broken.py  22 lines  syntax  fresh  partial"


def test_very_deep_nesting_is_partial_not_a_crash():
    from dxit.python_outline import parse_python

    src = "".join("    " * i + f"class C{i}:\n" for i in range(1500)) + "    " * 1500 + "pass\n"
    outline = parse_python(src.encode())
    assert outline.partial and len(outline.members) > 100  # no RecursionError; what was found is kept
