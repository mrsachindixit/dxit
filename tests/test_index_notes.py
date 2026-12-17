"""Every command that reads the symbol index says when its answer is degraded (section E)."""

import json
import os
import re
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest

from dxit import symindex
from dxit.cli import main

DEPS = Path(__file__).parent / "fixtures" / "deps"
APP = "src/com/a/App.java"
TOOL = "src/com/b/Tool.java"
NEW = "src/com/a/New.java"


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"  built  \d+\.\d\d s", "  built", cap.out), cap.err


@pytest.fixture
def repo(tmp_path, monkeypatch, capsys):
    """The deps fixture, indexed once, then a new file added so the next refresh must write."""
    root = tmp_path / "repo"
    shutil.copytree(DEPS, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    assert dx(capsys, "index")[0] == 0
    (root / NEW).write_text("package com.a;\n\nclass New {\n    App app;\n}\n", encoding="utf-8")
    return root


@pytest.fixture
def read_only(repo):
    db = symindex.db_path(repo)
    os.chmod(db, stat.S_IREAD)
    yield
    os.chmod(db, stat.S_IREAD | stat.S_IWRITE)


@pytest.fixture
def busy(repo, monkeypatch):
    monkeypatch.setattr(symindex, "BUSY_TIMEOUT", 0.3)
    blocker = sqlite3.connect(symindex.db_path(repo), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    yield
    blocker.close()


READ_ONLY = f"note: {symindex.NOTE_READ_ONLY}"
BUSY = f"note: {symindex.NOTE_BUSY}"


def test_status_helper():
    stats = symindex.RefreshStats(1, 2, 0, 0, "built", 1.234, 0, "")
    assert symindex.answer_status(stats) == ("built  1.23 s", [])
    stats = symindex.RefreshStats(1, 2, 0, 1, "refreshed 1", 0.1, 0, symindex.NOTE_READ_ONLY)
    assert symindex.answer_status(stats) == ("refreshed 1", [READ_ONLY])


@pytest.mark.parametrize("argv, header", [
    (["deps", APP], f"# {APP}  deps  4 file(s)  import-resolved  refreshed 1"),
    (["dependents", APP], f"# {APP}  dependents  1 file(s)  import-resolved  refreshed 1"),
], ids=["deps", "dependents"])
def test_read_only_index(repo, read_only, capsys, argv, header):
    code, out, err = dx(capsys, *argv)
    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == [header, READ_ONLY]
    code, out, _ = dx(capsys, *argv, "--json")
    assert json.loads(out)["note"] == symindex.NOTE_READ_ONLY


@pytest.mark.parametrize("argv, header", [
    (["deps", APP], f"# {APP}  deps  4 file(s)  import-resolved  cached"),
    (["dependents", APP], f"# {APP}  dependents  0 file(s)  import-resolved  cached"),
], ids=["deps", "dependents"])
def test_busy_writer(repo, busy, capsys, argv, header):
    code, out, err = dx(capsys, *argv)
    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == [header, BUSY]


def test_export_read_only_index_notes_it(repo, read_only, capsys):
    code, out, err = dx(capsys, "export")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert rows[0].endswith("  syntax  refreshed 1")
    assert rows[1] == READ_ONLY
    doc = json.loads((repo / ".dixit" / "export" / "dixit-metadata.json").read_text(encoding="utf-8"))
    assert any(d["name"] == "New" for d in doc["definitions"])


def test_export_refuses_while_another_dx_rebuilds(repo, busy, capsys):
    assert dx(capsys, "export") == (1, "", "dx: the index is being rebuilt by another dx; try again\n")
    assert not (repo / ".dixit" / "export").exists()


def test_repos_read_only_index(repo, read_only, capsys):
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    assert out.splitlines()[1] == READ_ONLY


def test_repos_busy_writer(repo, busy, capsys):
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("  import-resolved  cached")
    assert out.splitlines()[1] == BUSY
