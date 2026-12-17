"""An unwritable `.dixit/` folder: every command answers from what it computed, promptly.

The folder exists (as after an earlier run) but every attempt to create or open a file in it for
writing is refused, the way Windows refuses a folder whose permissions deny writing. Each command
must try once, skip the cache write, and answer; nothing may retry in a loop.
"""

import builtins
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from dxit import bytecode, common
from dxit.cli import main

CANNED = Path(__file__).parent / "fixtures" / "exact_canned"
SYMBOLS = Path(__file__).parent / "fixtures" / "symbols"
PROMPT = 30  # seconds; the old retry loop ran for minutes


def _under_dixit(path) -> bool:
    try:
        return ".dixit" in Path(os.fsdecode(path)).parts
    except TypeError:
        return False  # a file descriptor


@pytest.fixture
def unwritable(monkeypatch):
    """Refuse every write under a `.dixit` folder; returns the list of refused attempts."""
    refused: list[str] = []

    def deny(path):
        refused.append(os.fsdecode(path))
        raise PermissionError(13, "Access is denied", os.fsdecode(path))

    real_open, real_os_open, real_connect = builtins.open, os.open, sqlite3.connect
    real_mkdir, real_write_bytes = Path.mkdir, Path.write_bytes

    def open_(file, mode="r", *a, **kw):
        if _under_dixit(file) and any(c in mode for c in "wxa+"):
            deny(file)
        return real_open(file, mode, *a, **kw)

    def os_open(path, flags, *a, **kw):
        if _under_dixit(path) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            deny(path)
        return real_os_open(path, flags, *a, **kw)

    def connect(database, *a, **kw):
        if _under_dixit(database):
            refused.append(os.fsdecode(database))
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(database, *a, **kw)

    def mkdir(self, *a, **kw):
        if _under_dixit(self) and not self.is_dir():
            deny(self)
        return real_mkdir(self, *a, **kw)

    def write_bytes(self, data):
        if _under_dixit(self):
            deny(self)
        return real_write_bytes(self, data)

    monkeypatch.setattr(builtins, "open", open_)
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    return refused


def prepared(root: Path) -> Path:
    """`.dixit/` as an earlier run left it: the folder and its .gitignore, nothing else."""
    (root / ".dixit").mkdir(parents=True)
    (root / ".dixit" / ".gitignore").write_bytes(b"*\n")
    return root


def timed(capsys, *argv) -> tuple[int, str, str, float]:
    started = time.monotonic()
    code = main(list(argv))
    elapsed = time.monotonic() - started
    cap = capsys.readouterr()
    return code, cap.out, cap.err, elapsed


@pytest.fixture
def history_repo(tmp_path, monkeypatch):
    """A working tree whose `git` answers from canned output (see tests/test_history.py)."""
    import dxit.githistory as githistory

    root = prepared(tmp_path / "repo")
    (root / ".git").mkdir()
    (root / "src").mkdir()
    for name in ("A.txt", "B.txt"):
        (root / "src" / name).write_text("x\n", encoding="utf-8")
    log = "".join(f"\x01Al\x00{d}T12:00:00+00:00\x02\x00\n" + "src/A.txt\x00src/B.txt\x00" for d in
                  ("2024-02-01", "2024-01-01"))

    def fake_git(root, *args):
        return (0, "true\n.git\n" + "a" * 40 + "\n") if args[0] == "rev-parse" else (0, log)

    monkeypatch.setattr(githistory, "git", fake_git)
    monkeypatch.chdir(root)
    return root


def test_history_answers_promptly(history_repo, unwritable, capsys):
    code, out, err, elapsed = timed(capsys, "history", "src/A.txt")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("  history  2 commits  git  fresh")
    assert elapsed < PROMPT
    assert 1 <= len(unwritable) <= 2  # tried once (and the folder check), never in a loop
    assert sorted(p.name for p in (history_repo / ".dixit").iterdir()) == [".gitignore"]


def test_hotspots_answers_promptly(history_repo, unwritable, capsys):
    code, out, err, elapsed = timed(capsys, "hotspots")
    assert (code, err) == (0, "")
    assert out.splitlines()[1:] == ["2  src/A.txt  1", "2  src/B.txt  1"]
    assert elapsed < PROMPT
    assert 1 <= len(unwritable) <= 2


@pytest.fixture
def java_repo(tmp_path, monkeypatch):
    root = prepared(tmp_path / "repo")
    shutil.copytree(SYMBOLS, root, dirs_exist_ok=True)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


def test_def_answers_promptly_from_memory(java_repo, unwritable, capsys):
    code, out, err, elapsed = timed(capsys, "def", "area")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert re.match(r"# def area  2 definition\(s\) in 1 file\(s\)  syntax  built  \d+\.\d\d s$", rows[0])
    assert rows[1] == "note: index cannot be stored; the whole repo is parsed on every call"
    assert elapsed < PROMPT


def test_export_names_the_path_it_cannot_write(java_repo, unwritable, capsys, tmp_path):
    code, out, err, elapsed = timed(capsys, "export")
    assert (code, out) == (1, "")
    assert err.startswith("dx: cannot write .dixit/export/dixit-metadata.json: ")
    assert elapsed < PROMPT
    elsewhere = tmp_path / "out" / "meta.json"
    code, out, err, elapsed = timed(capsys, "export", "--out", str(elsewhere))
    assert (code, err) == (0, "")
    assert elsewhere.is_file()
    assert elapsed < PROMPT


@pytest.fixture
def class_repo(tmp_path, monkeypatch):
    root = prepared(tmp_path / "repo")
    (root / ".git").mkdir()
    shutil.copytree(CANNED / "classes", root / "target" / "classes")
    monkeypatch.chdir(root)
    return root


def test_callers_answers_promptly_without_a_cache(class_repo, monkeypatch, unwritable, capsys):
    root = class_repo
    def fake_run_javap(javap, classpath, names):
        return "".join((CANNED / "javap" / (n.replace("/", "__") + ".txt")).read_text(encoding="utf-8")
                       for n in names)

    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: "canned-javap")
    monkeypatch.setattr(bytecode, "javap_identity", lambda javap: "canned")
    monkeypatch.setattr(bytecode, "_run_javap", fake_run_javap)
    code, out, err, elapsed = timed(capsys, "callers", "Util.fmt", "--desc", "(I)")
    assert (code, err) == (0, "")
    assert out.startswith("# callers fx.Util.fmt(int)  ")
    assert elapsed < PROMPT
    assert not bytecode.cache_path(root / ".dixit").exists()


def test_no_temporary_file_api_writes_under_dixit():
    """mkstemp and NamedTemporaryFile retry without end on Windows when a folder denies writing."""
    source = Path(common.__file__).parent
    offenders = [f"{p.name}:{n}" for p in source.rglob("*.py")
                 for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                 if "mkstemp" in line or "NamedTemporaryFile" in line]
    assert offenders == []


def test_stale_temporary_file_is_removed_and_a_fresh_one_kept(tmp_path):
    target = tmp_path / "history.sqlite"
    stale = tmp_path / "history.sqlite.999999.tmp"
    fresh = tmp_path / "history.sqlite.999998.tmp"
    for f in (stale, fresh):
        f.write_bytes(b"x")
    old = time.time() - 2 * 3600
    os.utime(stale, (old, old))
    common.replace_file(target, b"data")
    assert target.read_bytes() == b"data"
    assert not stale.exists()
    assert fresh.exists()  # another process may be writing it right now
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([fresh.name, target.name])


def test_replace_file_tries_once_and_leaves_nothing(tmp_path, monkeypatch):
    calls = []
    real_open = builtins.open

    def failing(file, mode="r", *a, **kw):
        if "x" in mode:
            calls.append(file)
            raise PermissionError(13, "Access is denied")
        return real_open(file, mode, *a, **kw)

    monkeypatch.setattr(builtins, "open", failing)
    with pytest.raises(PermissionError):
        common.replace_file(tmp_path / "t.json", b"{}")
    assert len(calls) == 1
    assert list(tmp_path.iterdir()) == []
