"""The robustness matrix of item 29: every persistent store dx writes against a broken or busy file.

Each case asserts that the command still answers correctly (from a rebuilt store or from memory)
and that a good store is never deleted. Cases already covered elsewhere (test_cache, test_symbols,
test_history, test_exact, test_index_notes, test_unwritable, test_stats, test_xrepo) are not
duplicated; this file fills the gaps and pins the two-builder and two-version fixes.
"""

import errno
import json
import os
import shutil
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dxit import bytecode, githistory, hooks, links, pyindex, stats, symindex
from dxit.cli import main
from dxit.common import DxError

FIXTURES = Path(__file__).parent / "fixtures"
DEPS = FIXTURES / "deps"
PYPROJ = FIXTURES / "pyproj"
CANNED = FIXTURES / "exact_canned"


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def write_sqlite(path: Path, statements) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        for statement in statements:
            con.execute(statement)
        con.commit()
    finally:
        con.close()


def age(path: Path, seconds: int) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


SHAPES = {
    "zero-byte": lambda b: b"",
    "truncated": lambda b: b[: max(1, len(b) // 2)],
    "not-sqlite": lambda b: b"this is not a database\n" * 40,
    "corrupt-middle": lambda b: b[: len(b) // 2] + b"\x00garbage" * 50 + b[len(b) // 2 + 350:],
}


def corrupt(path: Path, shape: str) -> None:
    path.write_bytes(SHAPES[shape](path.read_bytes()))


# --------------------------------------------------------------------------- outline cache


@pytest.fixture
def cache_repo(tmp_repo):
    return tmp_repo


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_outline_cache_survives_a_broken_file(cache_repo, shape):
    from dxit import cache
    from dxit.cache import load_outline

    file = cache_repo / "src" / "Sample.java"
    assert load_outline(file)[1] == "fresh"
    db = cache.db_path(cache_repo)
    corrupt(db, shape)
    outline, origin = load_outline(file)
    assert outline.line_count == 59
    assert origin == "fresh"
    assert load_outline(file)[1] == "cached"  # the store healed


def test_outline_cache_is_one_file_per_version(cache_repo):
    from dxit import cache
    from dxit.cache import load_outline

    file = cache_repo / "src" / "Sample.java"
    load_outline(file)
    current = cache.db_path(cache_repo)
    assert current.name.startswith("cache.") and current.name.endswith(".sqlite")
    other = cache_repo / ".dixit" / "cache.00000000.sqlite"
    write_sqlite(other, ["CREATE TABLE outlines (key TEXT PRIMARY KEY, outline TEXT NOT NULL)"])
    assert load_outline(file)[1] == "cached"
    assert other.exists()  # a recent other version keeps its own file


def test_outline_cache_prunes_another_version_after_seven_days(cache_repo):
    from dxit import cache
    from dxit.cache import load_outline

    file = cache_repo / "src" / "Sample.java"
    load_outline(file)
    other = cache_repo / ".dixit" / "cache.00000000.sqlite"
    write_sqlite(other, ["CREATE TABLE outlines (key TEXT PRIMARY KEY, outline TEXT NOT NULL)"])
    age(other, 8 * 24 * 3600)
    assert load_outline(file)[1] == "cached"
    assert not other.exists()


def test_outline_cache_keeps_rows_of_another_schema_key(cache_repo):
    from dxit.cache import _write
    from dxit.cache import db_path, load_outline

    file = cache_repo / "src" / "Sample.java"
    db = db_path(cache_repo)
    outline = load_outline(file)[0]
    _write(db, "old:0:parser", outline)
    _write(db, "future:9:parser", outline)
    assert load_outline(file)[1] == "cached"  # the current key is already there
    with sqlite3.connect(db) as con:
        keys = {row[0] for row in con.execute("SELECT key FROM outlines")}
    assert {"old:0:parser", "future:9:parser"} <= keys  # a different schema key is a miss, not a delete


def test_outline_cache_locked_by_a_writer_is_not_deleted(cache_repo, monkeypatch):
    from dxit import cache
    from dxit.cache import db_path, load_outline

    monkeypatch.setattr(cache, "BUILD_WAIT", 0.1)
    file = cache_repo / "src" / "Sample.java"
    db = db_path(cache_repo)
    assert load_outline(file)[1] == "fresh"
    blocker = sqlite3.connect(db, isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        file.write_bytes(file.read_bytes() + b"\n// change\n")
        outline, origin = load_outline(file)
    finally:
        blocker.close()
    assert (outline.line_count, origin) == (61, "fresh")
    assert db.exists()


def test_outline_cache_second_builder_answers_from_memory(cache_repo, monkeypatch):
    from dxit import cache
    from dxit.cache import db_path, load_outline

    monkeypatch.setattr(cache, "BUILD_WAIT", 0.1)
    file = cache_repo / "src" / "Sample.java"
    db = db_path(cache_repo)
    db.parent.mkdir(exist_ok=True)
    blocker = sqlite3.connect(db, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        outline, origin = load_outline(file)
    finally:
        blocker.close()
    assert (outline.line_count, origin) == (59, "fresh")


def test_outline_cache_leaves_by_a_killed_write_heals(cache_repo):
    from dxit.cache import db_path, load_outline

    file = cache_repo / "src" / "Sample.java"
    db = db_path(cache_repo)
    assert load_outline(file)[1] == "fresh"
    db.with_name(f"{db.name}-journal").write_bytes(b"not a journal at all")
    outline, origin = load_outline(file)
    assert (outline.line_count, origin) == (59, "cached")  # SQLite ignores a journal it cannot use
    assert load_outline(file)[1] == "cached"


def test_outline_cache_disk_full_still_answers(cache_repo, monkeypatch):
    from dxit.cache import load_outline

    import dxit.cache as cache_module

    file = cache_repo / "src" / "Sample.java"

    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cache_module, "_write", full)
    outline, origin = load_outline(file)
    assert (outline.line_count, origin) == (59, "fresh")


def test_outline_cache_two_builders_agree(cache_repo):
    from dxit.cache import load_outline

    file = cache_repo / "src" / "Sample.java"

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: load_outline(file), range(8)))
    assert {outline for outline, _ in answers} == {answers[0][0]}
    assert answers[0][0].line_count == 59


# --------------------------------------------------------------------------- Java index


@pytest.fixture
def java_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(DEPS, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_index_survives_a_broken_file(java_repo, capsys, shape):
    assert dx(capsys, "def", "Shape")[0] == 0
    db = symindex.db_path(java_repo)
    corrupt(db, shape)
    code, out, err = dx(capsys, "def", "Shape")
    assert (code, err) == (0, "")
    assert out.startswith("# def Shape  ") and " built" in out.splitlines()[0]
    code, out, _ = dx(capsys, "def", "Shape")
    assert " cached" in out.splitlines()[0]  # the store healed


def test_index_older_or_newer_schema_in_its_own_file_is_rebuilt(java_repo, capsys):
    assert dx(capsys, "def", "Shape")[0] == 0
    db = symindex.db_path(java_repo)
    write_sqlite(db, ["DROP TABLE meta", "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                      "INSERT INTO meta VALUES ('version', '999:future')"])
    code, out, err = dx(capsys, "def", "Shape")
    assert (code, err) == (0, "")
    assert out.startswith("# def Shape  ") and " built" in out.splitlines()[0]
    assert db.exists()  # rebuilt in place, never deleted


def test_index_keeps_another_versions_file_and_prunes_it_after_seven_days(java_repo, capsys):
    assert dx(capsys, "def", "Shape")[0] == 0
    other = java_repo / ".dixit" / "index.00000000.sqlite"
    write_sqlite(other, ["CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                         "INSERT INTO meta VALUES ('version', '0:older')"])
    assert dx(capsys, "def", "Shape")[0] == 0
    assert other.exists()  # a recently used other version keeps its cache

    age(other, 8 * 24 * 3600)
    assert dx(capsys, "def", "Shape")[0] == 0
    assert not other.exists()  # only after 7 quiet days


def test_index_read_only_folder_answers_from_memory(java_repo, capsys, monkeypatch):
    assert dx(capsys, "def", "Shape")[0] == 0
    db = symindex.db_path(java_repo)
    os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    (java_repo / "src/com/b/New.java").write_text("package com.b;\nclass New { Shape s; }\n", encoding="utf-8")
    os.chmod(db, stat.S_IREAD)
    try:
        code, out, err = dx(capsys, "def", "New")
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    if os.name == "nt":
        # Windows may still allow the write through a read-only file; the answer must be right either way.
        assert (code, err) == (0, "")
        assert out.startswith("# def New  ")


def test_index_read_only_file_answers_from_memory_with_the_note(java_repo, capsys):
    assert dx(capsys, "def", "Shape")[0] == 0
    db = symindex.db_path(java_repo)
    os.chmod(db, stat.S_IREAD)
    try:
        denied = not os.access(db, os.W_OK)
        if not denied:
            pytest.skip("this OS still allows writing a file marked read-only")
        (java_repo / "src/com/b/New.java").write_text(
            "package com.b;\nclass New { Shape s; }\n", encoding="utf-8")
        code, out, err = dx(capsys, "def", "New")
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == [
        "# def New  1 definition(s) in 1 file(s)  syntax  refreshed 1",
        f"note: {symindex.NOTE_READ_ONLY}",
    ]


def test_index_killed_mid_write_journal_is_not_read_as_data(java_repo, capsys):
    assert dx(capsys, "def", "Shape")[0] == 0
    db = symindex.db_path(java_repo)
    Path(str(db) + "-journal").write_bytes(b"\x00" * 512)
    code, out, err = dx(capsys, "def", "Shape")
    assert (code, err) == (0, "")
    assert out.startswith("# def Shape  ")


def test_index_disk_full_answers_from_a_memory_copy(java_repo, capsys, monkeypatch):
    assert dx(capsys, "def", "Shape")[0] == 0
    (java_repo / "src/com/b/New.java").write_text("package com.b;\nclass New { Shape s; }\n", encoding="utf-8")
    real = symindex.Index._write_changes
    calls = []

    def write(self):
        calls.append(self._is_file_db())
        if self._is_file_db():
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self)

    monkeypatch.setattr(symindex.Index, "_write_changes", write)
    code, out, err = dx(capsys, "def", "New")
    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == [
        "# def New  1 definition(s) in 1 file(s)  syntax  refreshed 1",
        f"note: {symindex.NOTE_WRITE_FAILED}",
    ]
    assert calls[0] is True


def test_index_second_builder_of_a_fresh_repository_answers_from_memory(java_repo, capsys, monkeypatch):
    monkeypatch.setattr(symindex, "BUILD_WAIT", 0.1)
    db = symindex.db_path(java_repo)
    db.parent.mkdir(exist_ok=True)
    blocker = sqlite3.connect(db, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        code, out, err = dx(capsys, "def", "Shape")
    finally:
        blocker.close()
    assert (code, err) == (0, "")
    header, note = out.splitlines()[:2]
    assert header.startswith("# def Shape  2 definition(s) in 2 file(s)  syntax  built")
    assert note == f"note: {symindex.NOTE_BUSY_MEMORY}"


def test_index_two_builders_in_threads_agree(java_repo, capsys):
    def build(_):
        with symindex.open_index(java_repo) as index:
            stats_ = index.refresh()
            return stats_.files, index.definitions("Shape")

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(build, range(4)))
    assert {files for files, _ in answers} == {answers[0][0]}
    assert all(defs for _, defs in answers)


# --------------------------------------------------------------------------- Python index


@pytest.fixture
def py_repo(tmp_path, monkeypatch):
    root = tmp_path / "pyproj"
    shutil.copytree(PYPROJ, root)
    (root / ".git").mkdir()  # git fails there, so the walk lists the files
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("shape", ["zero-byte", "truncated", "not-sqlite", "corrupt-middle"])
def test_python_index_survives_a_broken_file(py_repo, capsys, shape):
    assert dx(capsys, "def", "helper")[0] == 0
    db = pyindex.db_path(py_repo)
    corrupt(db, shape)
    code, out, err = dx(capsys, "def", "helper")
    assert (code, err) == (0, "")
    assert "def helper" in out and " built" in out.splitlines()[0]
    assert " cached" in dx(capsys, "def", "helper")[1].splitlines()[0]


def test_python_index_keeps_another_versions_file_then_prunes_it(py_repo, capsys):
    assert dx(capsys, "def", "helper")[0] == 0
    other = py_repo / ".dixit" / "pyindex.00000000.sqlite"
    write_sqlite(other, ["CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                         "INSERT INTO meta VALUES ('version', 'py0:older')"])
    assert dx(capsys, "def", "helper")[0] == 0
    assert other.exists()
    age(other, 8 * 24 * 3600)
    assert dx(capsys, "def", "helper")[0] == 0
    assert not other.exists()


# --------------------------------------------------------------------------- compiled classes


@pytest.fixture
def classes_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    shutil.copytree(CANNED / "classes", root / "target" / "classes")
    monkeypatch.chdir(root)

    def fake_javap(javap, classpath, names):
        return "".join((CANNED / "javap" / (n.replace("/", "__") + ".txt")).read_text(encoding="utf-8")
                       for n in names)

    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: "canned-javap")
    monkeypatch.setattr(bytecode, "javap_identity", lambda javap: "canned")
    monkeypatch.setattr(bytecode, "_run_javap", fake_javap)
    return root


@pytest.mark.parametrize("shape", ["zero-byte", "truncated", "not-sqlite", "corrupt-middle"])
def test_bytecode_cache_survives_a_broken_file(classes_repo, capsys, shape):
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    db = bytecode.cache_path(classes_repo / ".dixit")
    corrupt(db, shape)
    code, out, err = dx(capsys, "implementers", "Shape", "--direct")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")
    assert " cached" in dx(capsys, "implementers", "Shape", "--direct")[1].splitlines()[0]


def test_bytecode_cache_older_or_newer_schema_in_its_own_file_is_rebuilt(classes_repo, capsys):
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    db = bytecode.cache_path(classes_repo / ".dixit")
    write_sqlite(db, ["DROP TABLE meta", "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)",
                      "INSERT INTO meta VALUES ('version', '999:future')"])
    code, out, err = dx(capsys, "implementers", "Shape", "--direct")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")
    assert db.exists()


def test_bytecode_cache_keeps_another_versions_file_then_prunes_it(classes_repo, capsys):
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    other = classes_repo / ".dixit" / "bytecode.00000000.sqlite"
    write_sqlite(other, ["CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)"])
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    assert other.exists()
    age(other, 8 * 24 * 3600)
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    assert not other.exists()


def test_bytecode_cache_locked_by_a_writer_is_not_deleted(classes_repo, capsys):
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    db = bytecode.cache_path(classes_repo / ".dixit")
    blocker = sqlite3.connect(db, isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        code, out, err = dx(capsys, "implementers", "Shape", "--direct")
    finally:
        blocker.close()
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")
    assert db.exists()


def test_bytecode_cache_disk_full_still_answers(classes_repo, capsys, monkeypatch):
    def full(self, upserts, removed):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(bytecode._Cache, "save", full)
    code, out, err = dx(capsys, "implementers", "Shape", "--direct")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")


def test_bytecode_cache_killed_mid_write_still_answers(classes_repo, capsys):
    assert dx(capsys, "implementers", "Shape", "--direct")[0] == 0
    db = bytecode.cache_path(classes_repo / ".dixit")
    Path(str(db) + "-journal").write_bytes(b"\x00" * 512)
    code, out, err = dx(capsys, "implementers", "Shape", "--direct")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith(("fresh", "cached"))


def test_bytecode_cache_two_builders_agree(classes_repo):
    classes = classes_repo / "target" / "classes"

    def load(_):
        return bytecode.load_classes(classes_repo, [classes]).classes

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(load, range(4)))
    assert all(answer for answer in answers)
    assert all(set(answer) == set(answers[0]) for answer in answers)


# --------------------------------------------------------------------------- git history


def hist_repo_fixture(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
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


@pytest.fixture
def hist_repo(tmp_path, monkeypatch):
    return hist_repo_fixture(tmp_path, monkeypatch)


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_history_cache_survives_a_broken_file(hist_repo, capsys, shape):
    assert dx(capsys, "history", "src/A.txt")[0] == 0
    db = githistory.db_path(hist_repo)
    corrupt(db, shape)
    code, out, err = dx(capsys, "history", "src/A.txt")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")
    assert " cached" in dx(capsys, "history", "src/A.txt")[1].splitlines()[0]


def test_history_cache_keeps_another_versions_file_then_prunes_it(hist_repo, capsys):
    assert dx(capsys, "history", "src/A.txt")[0] == 0
    other = hist_repo / ".dixit" / "history.00000000.sqlite"
    write_sqlite(other, ["CREATE TABLE history (head TEXT PRIMARY KEY, schema TEXT NOT NULL, commits TEXT NOT NULL)",
                         "INSERT INTO history VALUES ('x', '0:older', '[]')"])
    assert dx(capsys, "history", "src/A.txt")[0] == 0
    assert other.exists()
    age(other, 8 * 24 * 3600)
    assert dx(capsys, "history", "src/A.txt")[0] == 0
    assert not other.exists()


def test_history_cache_with_an_older_schema_is_read_from_git_again(hist_repo, capsys):
    db = githistory.db_path(hist_repo)
    write_sqlite(db, ["CREATE TABLE history (head TEXT PRIMARY KEY, schema TEXT NOT NULL, commits TEXT NOT NULL)",
                      "INSERT INTO history VALUES ('x', '0:older', '[]')"])
    code, out, err = dx(capsys, "history", "src/A.txt")
    assert (code, err) == (0, "")
    assert out.startswith("# src/A.txt  history  2 commits  git  fresh")
    assert db.exists()


def test_history_cache_locked_by_a_writer_is_not_deleted(hist_repo, capsys):
    assert dx(capsys, "history", "src/A.txt")[0] == 0
    db = githistory.db_path(hist_repo)
    blocker = sqlite3.connect(db, isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        code, out, err = dx(capsys, "history", "src/A.txt")
    finally:
        blocker.close()
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")
    assert db.exists()


def test_history_cache_disk_full_still_answers(hist_repo, capsys, monkeypatch):
    def full(target, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(githistory, "replace_file", full)
    code, out, err = dx(capsys, "history", "src/A.txt")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].endswith("fresh")


def test_history_cache_stale_temp_from_a_killed_write_is_removed(hist_repo, capsys):
    db = githistory.db_path(hist_repo)
    db.parent.mkdir(exist_ok=True)
    stale = db.with_name(f"{db.name}.999999.1.tmp")
    stale.write_bytes(b"partial")
    age(stale, 2 * 3600)
    assert dx(capsys, "history", "src/A.txt")[0] == 0
    assert not stale.exists() and db.exists()


def test_history_cache_two_builders_agree(hist_repo):
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: githistory.load_history(hist_repo), range(4)))
    assert all(commits == answers[0][0] for commits, _origin, _shallow in answers)
    assert len(answers[0][0]) == 2


# --------------------------------------------------------------------------- hooks.json


@pytest.fixture
def hook_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git" / "info").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


def test_hooks_config_corrupt_files_are_rebuilt_by_install(hook_repo, capsys):
    assert dx(capsys, "hooks", "install", "--host", "opencode")[0] == 0
    path = hook_repo / ".dixit" / "hooks.json"
    for broken in (b"", b"{", b"not json at all", b'{"port": 1}'):
        path.write_bytes(broken)
        code, out, err = dx(capsys, "hooks", "install", "--host", "opencode")
        assert (code, err) == (0, "")
        config = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(config["port"], int) and len(config["token"]) >= 32


def test_hooks_config_tolerates_older_and_newer_keys(hook_repo, capsys):
    from dxit.hooks import ensure_config, load_config

    config = ensure_config(hook_repo, grep=False)
    path = hook_repo / ".dixit" / "hooks.json"
    path.write_text(json.dumps({**config, "format": 99, "future": True}), encoding="utf-8")
    assert load_config(hook_repo)["port"] == config["port"]
    path.write_text(json.dumps({"port": config["port"], "token": config["token"]}), encoding="utf-8")
    older = load_config(hook_repo)
    assert older["limit"] == hooks.DEFAULT_LIMIT and older["grep"] is False


def test_hooks_config_disk_full_leaves_the_good_file(hook_repo, capsys, monkeypatch):
    assert dx(capsys, "hooks", "install", "--host", "opencode")[0] == 0
    path = hook_repo / ".dixit" / "hooks.json"
    before = path.read_bytes()

    def full(target, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(hooks, "CONFIG", hooks.CONFIG)
    import dxit.common as common

    monkeypatch.setattr(common, "replace_file", full)
    code, out, err = dx(capsys, "hooks", "install", "--host", "opencode")
    assert code == 1 and out == ""
    assert err.startswith("dx: ")
    assert path.read_bytes() == before


def test_hooks_config_two_installers_leave_valid_json(hook_repo):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: hooks.install("opencode", hook_repo), range(2)))
    config = json.loads((hook_repo / ".dixit" / "hooks.json").read_text(encoding="utf-8"))
    assert isinstance(config["port"], int) and len(config["token"]) >= 32
    assert not list((hook_repo / ".dixit").glob("hooks.json.*.tmp"))


# --------------------------------------------------------------------------- stats.jsonl


@pytest.fixture
def stats_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".dixit").mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("DXIT_STATS", "1")
    return root


def test_stats_zero_byte_and_truncated_lines_answer(stats_repo, capsys):
    path = stats_repo / ".dixit" / "stats.jsonl"
    path.write_bytes(b"")
    code, out, err = dx(capsys, "stats")
    assert (code, err) == (0, "")
    assert "no answers recorded yet" in out

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    good = {"time": now, "surface": "cli", "command": "outline", "answer_bytes": 10,
            "stood_in_bytes": 100, "ms": 1}
    line = json.dumps(good)
    path.write_text(line + "\n" + line[: len(line) // 2], encoding="utf-8")
    code, out, err = dx(capsys, "stats")
    assert (code, err) == (0, "")
    assert "1 answer(s)" in out.splitlines()[0]
    assert "note: 1 line(s) of .dixit/stats.jsonl are not entries and were left out" in out


def test_stats_disk_full_never_fails_a_command(stats_repo, capsys, monkeypatch):
    (stats_repo / "src").mkdir()
    (stats_repo / "src" / "A.java").write_text("class A {}\n", encoding="utf-8")

    def full(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(stats.os, "write", full)
    code, out, err = dx(capsys, "outline", "src/A.java")
    assert (code, err) == (0, "")
    assert out.startswith("# src/A.java  ")


def test_stats_two_writers_leave_only_whole_entries(stats_repo):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def write(_):
        for _ in range(20):
            stats.record("cli", "outline", "answer", time.perf_counter(), root=stats_repo, cwd=stats_repo,
                         stood=100)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(write, range(4)))
    entries, bad = stats.read_entries(stats_repo)
    assert (len(entries), bad) == (80, 0)


# --------------------------------------------------------------------------- links.json


@pytest.fixture
def links_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".dixit").mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("broken", [b"", b"{", b"not json at all"])
def test_links_corrupt_files_answer_and_are_not_deleted(links_repo, capsys, broken):
    path = links_repo / ".dixit" / "links.json"
    path.write_bytes(broken)
    code, out, err = dx(capsys, "link", "--list")
    assert (code, err) == (0, "")
    assert "skipped: the links file is not valid JSON" in out
    assert path.read_bytes() == broken


@pytest.mark.parametrize("format_version", [0, 2, 99])
def test_links_older_or_newer_format_is_a_problem_not_a_delete(links_repo, capsys, format_version):
    path = links_repo / ".dixit" / "links.json"
    data = json.dumps({"format": format_version, "links": []}).encode()
    path.write_bytes(data)
    code, out, err = dx(capsys, "link", "--list")
    assert (code, err) == (0, "")
    assert "skipped: the links file has an unknown format" in out
    assert path.read_bytes() == data


def test_links_disk_full_keeps_the_good_file(links_repo, monkeypatch):
    from dxit.common import DxError
    from dxit.links import Link, write_links

    path = links_repo / ".dixit" / "links.json"
    write_links(links_repo, [Link("lib", str(links_repo.resolve().parent / "lib"))])
    before = path.read_bytes()

    def full(target, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(links, "replace_file", full)
    with pytest.raises(DxError):
        write_links(links_repo, [Link("mid", str(links_repo.resolve().parent / "mid"))])
    assert path.read_bytes() == before


def test_links_stale_temp_from_a_killed_write_is_removed(links_repo):
    from dxit.links import Link, write_links

    path = links_repo / ".dixit" / "links.json"
    stale = path.with_name(f"{path.name}.999999.1.tmp")
    stale.write_bytes(b"partial")
    age(stale, 2 * 3600)
    write_links(links_repo, [Link("lib", str(links_repo.resolve().parent / "lib"))])
    assert not stale.exists() and path.exists()


def test_links_two_writers_leave_valid_json(links_repo):
    from dxit.links import Link, read_links, write_links

    targets = [Link(f"r{i}", str(links_repo.resolve().parent / f"r{i}")) for i in range(4)]

    def write(link):
        write_links(links_repo, [link])

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(write, targets))
    got = read_links(links_repo)
    assert got.present and len(got.links) == 1  # one whole set, never a mixed or broken file
    assert got.links[0].name in {link.name for link in targets}


# --------------------------------------------------------------------------- dx setup host files


@pytest.fixture
def setup_repo(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / ".git" / "info").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


JSON_TARGETS = [
    ("claude", ".mcp.json"),
    ("opencode", "opencode.json"),
    ("copilot", ".mcp.json"),
    ("claude", ".claude/settings.local.json"),
]


@pytest.mark.parametrize("host,rel", JSON_TARGETS)
@pytest.mark.parametrize("broken", [b"", b"{", b"not json at all", b"[]", b'"a string"'])
def test_setup_refuses_a_file_it_cannot_parse(setup_repo, host, rel, broken):
    from dxit.setup import run_setup

    path = setup_repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(broken)
    with pytest.raises(DxError) as caught:
        run_setup(host, setup_repo, mcp=True)
    assert rel in str(caught.value)
    assert path.read_bytes() == broken
    assert not (setup_repo / ".dixit").exists()
    if rel == ".claude/settings.local.json":
        assert not (setup_repo / ".mcp.json").exists()


@pytest.mark.parametrize("host,rel", JSON_TARGETS)
def test_setup_keeps_unknown_keys(setup_repo, host, rel):
    from dxit.setup import run_setup

    path = setup_repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"future": {"a": 1}, "unknownList": [1, 2, 3]}), encoding="utf-8")
    run_setup(host, setup_repo, mcp=True)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["future"] == {"a": 1} and data["unknownList"] == [1, 2, 3]


@pytest.mark.parametrize("host,rel", [("claude", ".mcp.json"), ("copilot", "AGENTS.md"),
                                      ("opencode", "opencode.json")])
def test_setup_dry_run_changes_nothing_on_a_read_only_host(setup_repo, host, rel):
    from dxit.setup import run_setup

    path = setup_repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}" if rel != "AGENTS.md" else "# Project\n", encoding="utf-8")
    before = path.read_bytes()
    os.chmod(path, stat.S_IREAD)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("this OS still allows writing a file marked read-only")
        out = run_setup(host, setup_repo, dry_run=True, mcp=True)
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    assert "dry run" in out.splitlines()[0]
    assert path.read_bytes() == before


@pytest.mark.parametrize("host,rel", [("claude", ".mcp.json"), ("copilot", "AGENTS.md"),
                                      ("opencode", "opencode.json")])
def test_setup_refuses_a_read_only_host_file_before_writing(setup_repo, host, rel):
    from dxit.setup import run_setup

    path = setup_repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{}" if rel != "AGENTS.md" else b"# Project\n")
    before = path.read_bytes()
    os.chmod(path, stat.S_IREAD)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("this OS still allows writing a file marked read-only")
        with pytest.raises(DxError) as caught:
            run_setup(host, setup_repo, mcp=True)
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    assert rel in str(caught.value) and "cannot be written" in str(caught.value)
    assert path.read_bytes() == before
    assert not (setup_repo / ".dixit").exists()
    if rel != ".mcp.json":
        assert not (setup_repo / ".mcp.json").exists()


def test_setup_refuses_a_locked_host_file_before_writing(setup_repo, monkeypatch):
    import dxit.common as common
    from dxit.setup import run_setup

    path = setup_repo / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    before = path.read_bytes()
    real = common.replace_file

    def locked(target, data):
        if Path(target) == path:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real(target, data)

    monkeypatch.setattr(common, "replace_file", locked)
    with pytest.raises(DxError) as caught:
        run_setup("copilot", setup_repo, mcp=True)
    assert ".mcp.json" in str(caught.value) and "cannot be written" in str(caught.value)
    assert path.read_bytes() == before
    assert not (setup_repo / "AGENTS.md").exists()
    assert not (setup_repo / ".dixit").exists()


# --------------------------------------------------------------------------- per-user cache


@pytest.fixture
def per_user(tmp_path, monkeypatch):
    folder = tmp_path / "user-cache"
    monkeypatch.setenv("LOCALAPPDATA", str(folder))
    monkeypatch.setenv("XDG_CACHE_HOME", str(folder))
    return folder / "dixit"


@pytest.mark.parametrize("broken", [b"", b"{", b"not json at all", b"[]", b'"text"', b'{"x": 1}'])
def test_javap_memory_survives_a_broken_file(per_user, monkeypatch, broken):
    memory = per_user / "javap.json"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_bytes(broken)
    monkeypatch.setattr(bytecode, "find_program", lambda *a, **k: None)
    monkeypatch.delenv("JAVA_HOME", raising=False)
    assert bytecode.find_javap(None) is None
    assert memory.read_bytes() == broken


def test_javap_memory_write_failure_never_fails(per_user):
    memory = per_user / "javap.json"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text("{}", encoding="utf-8")
    os.chmod(memory, stat.S_IREAD)
    try:
        bytecode._write_memory(memory, {"x": "y"})
    finally:
        os.chmod(memory, stat.S_IREAD | stat.S_IWRITE)
    assert memory.exists()


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_per_user_bytecode_cache_survives_a_broken_file(classes_repo, per_user, shape):
    folder = per_user / "bytecode" / "one"
    classes = classes_repo / "target" / "classes"
    assert bytecode.load_classes(None, [classes], folder).classes
    corrupt(bytecode.cache_path(folder), shape)
    loaded = bytecode.load_classes(None, [classes], folder)
    assert loaded.classes
    assert loaded.origin in ("fresh", "cached") or loaded.origin.startswith("refreshed")


def test_per_user_bytecode_cache_read_only_still_answers(classes_repo, per_user):
    folder = per_user / "bytecode" / "one"
    classes = classes_repo / "target" / "classes"
    assert bytecode.load_classes(None, [classes], folder).classes
    db = bytecode.cache_path(folder)
    os.chmod(db, stat.S_IREAD)
    try:
        loaded = bytecode.load_classes(None, [classes], folder)
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    assert loaded.classes


@pytest.mark.parametrize("host,rel", [("claude", "CLAUDE.md"), ("opencode", "AGENTS.md")])
def test_setup_refuses_a_read_only_note_before_writing(setup_repo, host, rel):
    from dxit.setup import run_setup

    path = setup_repo / rel
    path.write_text("# Project\n\nOwn text.\n", encoding="utf-8")
    before = path.read_bytes()
    os.chmod(path, stat.S_IREAD)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("this OS still allows writing a file marked read-only")
        with pytest.raises(DxError) as caught:
            run_setup(host, setup_repo, note=True)
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    assert rel in str(caught.value) and "cannot be written" in str(caught.value)
    assert path.read_bytes() == before
    assert not (setup_repo / ".mcp.json").exists()
    assert not (setup_repo / "opencode.json").exists()
    assert not (setup_repo / ".dixit").exists()


def test_setup_refuses_a_locked_settings_file_naming_it(setup_repo, monkeypatch):
    import dxit.common as common
    from dxit.setup import run_setup

    path = setup_repo / ".claude" / "settings.local.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"permissions": {"allow": ["Read"]}}), encoding="utf-8")
    before = path.read_bytes()
    real = common.replace_file

    def locked(target, data):
        if Path(target) == path:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real(target, data)

    monkeypatch.setattr(common, "replace_file", locked)
    with pytest.raises(DxError) as caught:
        run_setup("claude", setup_repo)
    assert ".claude/settings.local.json" in str(caught.value) and "cannot be written" in str(caught.value)
    assert path.read_bytes() == before


def test_javap_memory_locked_file_never_fails(per_user, monkeypatch):
    memory = per_user / "javap.json"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text("{}", encoding="utf-8")

    def locked(source, target):
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(bytecode.os, "replace", locked)
    bytecode._write_memory(memory, {"x": "y"})
    assert memory.read_text(encoding="utf-8") == "{}"
