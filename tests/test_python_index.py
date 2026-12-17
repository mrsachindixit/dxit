"""dx def, refs, index, deps and dependents on Python files (dxit.pyindex)."""

import json
import shutil
from pathlib import Path

import pytest

from dxit.cli import main
from dxit import pyindex
from dxit.pyindex import list_python_files, module_name, open_py_index, parse_python_file

FIXTURES = Path(__file__).parent / "fixtures"
PYPROJ = FIXTURES / "pyproj"


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def pyrepo(tmp_path, monkeypatch):
    """The pyproj fixture (src layout, a package with __init__.py, scripts without) with an empty
    .git (git fails there, so the walk lists the files)."""
    root = tmp_path / "pyproj"
    shutil.copytree(PYPROJ, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def mixed(pyrepo):
    """pyproj plus the Java fixtures of dx def / refs."""
    shutil.copytree(FIXTURES / "symbols" / "src", pyrepo / "java")
    return pyrepo


def test_listing_and_module_names(pyrepo):
    files = list_python_files(pyrepo)
    assert files == ["scripts/sibling.py", "scripts/tool.py", "src/app/__init__.py", "src/app/core.py",
                     "src/app/models.py", "src/app/sub/__init__.py", "src/app/sub/deep.py", "src/app/util.py"]
    known = set(files)
    assert module_name("src/app/sub/deep.py", known) == "app.sub.deep"
    assert module_name("src/app/__init__.py", known) == "app"
    assert module_name("scripts/tool.py", known) == "tool"


def test_parse_stores_imports_and_occurrences():
    parsed = parse_python_file((PYPROJ / "src/app/sub/deep.py").read_bytes())
    assert [(i.name, i.static, i.wildcard, i.line) for i in parsed.imports] == [
        ("json", False, False, 1), ("app.models", False, False, 3), ("..:core", True, False, 4),
        ("..util:helper", True, False, 5), ("...outside:nothing", True, False, 6)]
    assert parsed.occurrences[("Deep", 9)] == 1  # the class's name line
    assert parsed.occurrences[("helper", 11)] == 0
    assert ("Model", 9) in parsed.occurrences  # an attribute name


def test_def_python(pyrepo, capsys):
    code, out, _ = dx(capsys, "def", "helper")
    assert code == 0
    assert out.splitlines()[0].startswith("# def helper  1 definition(s) in 1 file(s)  syntax  built  ")
    assert out.splitlines()[1:] == ["src/app/util.py  -  def helper(x, *rest)  L4-L6"]
    code, out, _ = dx(capsys, "def", "Model.save", "--fqn")
    assert out == ("# def Model.save  1 definition(s) in 1 file(s)  syntax  cached\n"
                   "src/app/models.py  Model  def save(self)  L2-L3  app.models.Model#save\n")
    code, out, _ = dx(capsys, "def", "LIMIT", "--kind", "constant")
    assert out.splitlines()[1:] == ["src/app/util.py  -  LIMIT  L1"]
    code, out, _ = dx(capsys, "def", "app.core.run")
    assert out.splitlines()[1:] == ["src/app/core.py  -  def run()  L8-L10"]
    code, _, err = dx(capsys, "def", "HELPER")
    assert code == 1 and err == "dx: no definition named 'HELPER' (differs only in letter case: helper)\n"


def test_refs_python_skip_comments_strings_and_definition_line(pyrepo, capsys):
    code, out, _ = dx(capsys, "refs", "helper")
    assert code == 0
    assert out.splitlines()[1:] == [
        "matches by name only; 1 definition(s) of this name exist",
        "src/app/core.py:3  in -  from app.util import LIMIT, helper",
        "src/app/core.py:10  in run  return helper(models.Model(), LIMIT, os.sep)",
        "src/app/sub/deep.py:5  in -  from ..util import helper",
        "src/app/sub/deep.py:11  in go  return helper(core.run(), json.dumps({}))",
    ]
    assert out.splitlines()[0].startswith("# refs helper  4 line(s) in 2 file(s)  name-match  ")


def test_refs_in_narrows(pyrepo, capsys):
    code, out, _ = dx(capsys, "refs", "run", "--in", "scripts")
    assert out.splitlines()[0].startswith("# refs run  2 line(s) in 1 file(s) under scripts  name-match  built  ")
    assert out.splitlines()[1:] == [
        "matches by name only; 1 definition(s) of this name exist",
        "scripts/tool.py:2  in -  from app.core import run",
        "scripts/tool.py:6  in main  return run(), sibling.f()",
    ]


def test_mixed_repository_answers_both_languages(mixed, capsys):
    code, out, _ = dx(capsys, "index")
    lines = out.splitlines()
    assert lines[0].startswith("# pyproj  index  11 files  ")  # 3 Java, 8 Python
    assert "python: 8 files  11 definitions" in lines
    code, out, _ = dx(capsys, "def", "area")  # a Java name: Java rows only, Python adds nothing
    assert out.splitlines()[0] == "# def area  2 definition(s) in 1 file(s)  syntax  cached"
    code, out, _ = dx(capsys, "def", "helper")
    assert out.splitlines()[1:] == ["src/app/util.py  -  def helper(x, *rest)  L4-L6"]


def test_index_refresh_after_edit(pyrepo, capsys):
    dx(capsys, "def", "helper")
    (pyrepo / "src/app/util.py").write_text("LIMIT = 3\n\n\ndef helper2(x):\n    return x\n")
    code, out, _ = dx(capsys, "def", "helper2")
    assert out.splitlines()[0] == "# def helper2  1 definition(s) in 1 file(s)  syntax  refreshed 1"


DEPS_CORE = """\
# src/app/core.py  deps  2 file(s)  import-resolved  {origin}
src/app/models.py  models
src/app/util.py  LIMIT, helper
external: 1 import(s) from 1 package(s) outside this repo
  os  1
"""


def test_deps_python(pyrepo, capsys):
    code, out, _ = dx(capsys, "deps", "src/app/core.py")
    assert code == 0 and out.splitlines()[1:] == DEPS_CORE.splitlines()[1:]
    code, out, _ = dx(capsys, "deps", "src/app/core.py")
    assert out == DEPS_CORE.format(origin="cached")


def test_deps_relative_and_namespace(pyrepo, capsys):
    code, out, _ = dx(capsys, "deps", "src/app/sub/deep.py")
    assert out.splitlines()[1:] == [
        "src/app/core.py  core",
        "src/app/models.py  app.models",
        "src/app/util.py  helper",
        "external: 1 import(s) from 1 package(s) outside this repo",
        "  json  1",
        "unresolved: 1 relative import(s)",
    ]
    code, out, _ = dx(capsys, "deps", "scripts/tool.py")
    assert out.splitlines()[1:] == ["scripts/sibling.py  sibling", "src/app/core.py  run",
                                    "external: 0 import(s) from 0 package(s) outside this repo"]


def test_dependents_python(pyrepo, capsys):
    code, out, _ = dx(capsys, "dependents", "src/app/util.py", "--depth", "3")
    assert out.splitlines()[1:] == [
        "src/app/core.py  LIMIT, helper",
        "src/app/sub/deep.py  helper",
        "depth 2: 1 file(s)",
        "scripts/tool.py  via src/app/core.py",
    ]
    assert out.splitlines()[0].startswith("# src/app/util.py  dependents  3 file(s)  import-resolved  ")
    code, out, _ = dx(capsys, "dependents", "src/app/core.py", "--json")
    data = json.loads(out)
    assert [(d["path"], d["names"]) for d in data["dependents"]] == [
        ("scripts/tool.py", ["run"]), ("src/app/sub/deep.py", ["core"])]


def test_deps_python_errors(pyrepo, capsys):
    code, _, err = dx(capsys, "deps", "src/app/core.py", "--repo", "all")
    assert code == 1 and err == "dx: --repo answers for Java files only; leave it out for a .py file\n"
    code, _, err = dx(capsys, "deps", "missing.py")
    assert code == 1 and err == "dx: file not found: missing.py\n"


def test_python_index_is_its_own_file(pyrepo):
    with open_py_index(pyrepo) as index:
        stats = index.refresh()
    assert (stats.files, stats.origin) == (8, "built")
    assert pyindex.db_path(pyrepo).is_file()
