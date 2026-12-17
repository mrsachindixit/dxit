"""Path arguments given from a subfolder are read relative to the current folder (section D)."""

import re
import shutil
from pathlib import Path

import pytest

from dxit.cli import main

SYMBOLS = Path(__file__).parent / "fixtures" / "symbols"
DEPS = Path(__file__).parent / "fixtures" / "deps"


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"  built  \d+\.\d\d s", "  built", cap.out), cap.err


@pytest.fixture
def symbols(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(SYMBOLS, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root / "src" / "org")
    return root


def test_def_in_is_relative_to_the_current_folder(symbols, capsys):
    code, out, err = dx(capsys, "def", "abbreviate", "--in", "demo")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "# def abbreviate  1 definition(s) in 1 file(s) under src/org/demo  syntax  built",
        "src/org/demo/Util.java  Util  public static String abbreviate(String s, int max)  L4-L6",
    ]
    code, out, err = dx(capsys, "def", "abbreviate", "--in", "demo/Util.java")
    assert (code, out.splitlines()[0]) == (0, "# def abbreviate  1 definition(s) in 1 file(s) under src/org/demo/Util.java  syntax  cached")
    code, out, err = dx(capsys, "def", "Script", "--in", ".")
    assert (code, out) == (1, "")
    assert err == "dx: no definition named 'Script' under 'src/org'\n"
    code, out, err = dx(capsys, "def", "Script", "--in", "../..")  # the root itself: no narrowing
    assert (code, out.splitlines()[0]) == (0, "# def Script  1 definition(s) in 1 file(s)  syntax  cached")


def test_a_prefix_that_names_nothing_is_an_error(symbols, capsys):
    assert dx(capsys, "def", "area", "--in", "core") == (1, "", "dx: no such path in the repository: core\n")
    assert dx(capsys, "refs", "area", "--in", "app") == (1, "", "dx: no such path in the repository: app\n")
    code, out, err = dx(capsys, "refs", "area", "--in", "../../..")
    assert (code, out) == (1, "")
    assert err == "dx: not inside the repository repo: ../../..\n"


def test_refs_in_is_relative_to_the_current_folder(symbols, capsys):
    code, out, err = dx(capsys, "refs", "area", "--in", "demo/Util.java")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "# refs area  1 line(s) in 1 file(s) under src/org/demo/Util.java  name-match  built",
        "matches by name only; 2 definition(s) of this name exist",
        "src/org/demo/Util.java:9  in twice  return shapes.area(2) * 2;",
    ]


@pytest.fixture
def deps(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(DEPS, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root / "src" / "com" / "b")
    return root


def test_deps_and_dependents_take_the_file_relative_to_the_current_folder(deps, capsys):
    code, out, err = dx(capsys, "deps", "Meter.java")
    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == ["# src/com/b/Meter.java  deps  1 file(s)  import-resolved  built",
                                    "src/com/b/Tool.java  Tool"]
    code, out, err = dx(capsys, "dependents", "../b/Tool.java")
    assert (code, err) == (0, "")
    assert out.splitlines()[0] == "# src/com/b/Tool.java  dependents  2 file(s)  import-resolved  cached"


@pytest.fixture
def history_repo(tmp_path, monkeypatch):
    import dxit.githistory as githistory

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for rel in ("src/a/A.txt", "src/a/B.txt", "docs/D.txt"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n", encoding="utf-8")
    log = ("\x01Al\x002024-02-01T12:00:00+00:00\x02\x00\nsrc/a/A.txt\x00src/a/B.txt\x00"
           "\x01Al\x002024-01-01T12:00:00+00:00\x02\x00\nsrc/a/A.txt\x00docs/D.txt\x00")
    monkeypatch.setattr(githistory, "git", lambda root, *a: (0, "true\n.git\n" + "a" * 40 + "\n")
                        if a[0] == "rev-parse" else (0, log))
    monkeypatch.chdir(root / "src")
    return root


def test_history_takes_the_file_relative_to_the_current_folder(history_repo, capsys):
    code, out, err = dx(capsys, "history", "a/A.txt")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].startswith("# src/a/A.txt  history  2 commit")
    assert "  1  50%  docs/D.txt" in out.splitlines()


def test_hotspots_prefix_is_relative_to_the_current_folder(history_repo, capsys):
    code, out, err = dx(capsys, "hotspots", "a")
    assert (code, err) == (0, "")
    assert out.splitlines()[1:] == ["2  src/a/A.txt  1", "1  src/a/B.txt  1"]
    assert "src/a" in out.splitlines()[0]
    assert dx(capsys, "hotspots", "nothing") == (1, "", "dx: no such path in the repository: nothing\n")
