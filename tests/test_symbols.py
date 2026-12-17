import os
import re
import sys
import threading
import time
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

from dxit import symindex
from dxit.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "symbols"
SHAPES = "src/org/demo/Shapes.java"
UTIL = "src/org/demo/Util.java"
COLOR = "src/org/demo/Color.java"


def _copy(dest: Path) -> Path:
    shutil.copytree(FIXTURE, dest)
    return dest


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """The four fixture files in a folder with an empty .git (git fails there, so the walk is used)."""
    root = _copy(tmp_path / "repo")
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def plain(tmp_path, monkeypatch):
    """The four fixture files in a folder that is not a git repository; a build file marks it as a
    repository (without one, dx refuses the folder)."""
    root = _copy(tmp_path / "plain")
    (root / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def dx(capsys, *argv):
    """Run dx. A query header's `built  <seconds> s` is returned as `built`."""
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"  built  \d+\.\d\d s$", "  built", cap.out, flags=re.M), cap.err


def lines(out: str) -> list[str]:
    return out.splitlines()


# --- dx def ---------------------------------------------------------------


def test_def_simple_name_overloads(repo, capsys):
    code, out, err = dx(capsys, "def", "area")
    assert (code, err) == (0, "")
    assert out == (
        "# def area  2 definition(s) in 1 file(s)  syntax  built\n"
        f"{SHAPES}  Shapes  public int area(int side)  L16-L18\n"
        f"{SHAPES}  Shapes  public int area(int w, int h)  L20-L24\n"
    )


def test_def_second_query_is_cached(repo, capsys):
    dx(capsys, "def", "area")
    _, out, _ = dx(capsys, "def", "area")
    assert lines(out)[0] == "# def area  2 definition(s) in 1 file(s)  syntax  cached"


def test_def_dotted_name(repo, capsys):
    _, out, _ = dx(capsys, "def", "Brush.paint")
    assert lines(out) == [
        "# def Brush.paint  1 definition(s) in 1 file(s)  syntax  built",
        f"{COLOR}  Color.Brush  public void paint(Color color)  L11-L12",
    ]
    _, out, _ = dx(capsys, "def", "Color.Painter.paint")
    assert lines(out)[1:] == [f"{COLOR}  Color.Painter  void paint(Color color)  L7"]
    _, out, _ = dx(capsys, "def", "paint")
    assert lines(out)[0] == "# def paint  2 definition(s) in 1 file(s)  syntax  cached"


def test_def_top_level_type_container_dash_and_constructor(repo, capsys):
    _, out, _ = dx(capsys, "def", "Shapes")
    assert lines(out)[1:] == [
        f"{SHAPES}  -  public class Shapes  L8-L29",
        f"{SHAPES}  Shapes  public Shapes()  L11-L13",
    ]
    _, out, _ = dx(capsys, "def", "Shapes", "--kind", "constructor")
    assert lines(out)[1:] == [f"{SHAPES}  Shapes  public Shapes()  L11-L13"]


def test_def_kind_and_in(repo, capsys):
    _, out, _ = dx(capsys, "def", "Painter", "--kind", "interface")
    assert lines(out)[1:] == [f"{COLOR}  Color  public interface Painter  L6-L8"]
    code, out, err = dx(capsys, "def", "Script", "--in", "src/")
    assert (code, out) == (1, "")
    assert err.startswith("dx: no definition named 'Script'")
    code, _, _ = dx(capsys, "def", "Painter", "--kind", "class")
    assert code == 1


def test_def_in_prefix(repo, capsys):
    _, out, _ = dx(capsys, "def", "abbreviate", "--in", "src/org")
    assert lines(out)[1:] == [f"{UTIL}  Util  public static String abbreviate(String s, int max)  L4-L6"]
    (repo / "lib").mkdir()
    code, out, err = dx(capsys, "def", "abbreviate", "--in", "lib/")
    assert code == 1
    assert err == "dx: no definition named 'abbreviate' under 'lib'\n"
    code, out, err = dx(capsys, "def", "abbreviate", "--in", "nowhere/")  # names nothing: an error
    assert (code, err) == (1, "dx: no such path in the repository: nowhere/\n")


def test_def_missing_is_error_with_case_hints(repo, capsys):
    code, out, err = dx(capsys, "def", "nothing")
    assert (code, out, err) == (1, "", "dx: no definition named 'nothing'\n")
    code, out, err = dx(capsys, "def", "shapes")
    assert code == 1
    assert err == "dx: no definition named 'shapes' (differs only in letter case: Shapes)\n"


def test_def_fqn(repo, capsys):
    _, out, _ = dx(capsys, "def", "paint", "--fqn")
    assert lines(out)[1:] == [
        f"{COLOR}  Color.Painter  void paint(Color color)  L7  org.demo.Color.Painter#paint",
        f"{COLOR}  Color.Brush  public void paint(Color color)  L11-L12  org.demo.Color.Brush#paint",
    ]
    _, out, _ = dx(capsys, "def", "Script", "--fqn")
    assert lines(out)[1:] == ["Script.java  -  class Script  L3-L7  Script"]
    _, out, _ = dx(capsys, "def", "Brush", "--fqn")
    assert lines(out)[1:] == [f"{COLOR}  Color  public static class Brush implements Painter  L10-L13  org.demo.Color.Brush"]


# --- dx refs --------------------------------------------------------------


def test_refs_skip_comments_strings_and_signature_lines(repo, capsys):
    code, out, err = dx(capsys, "refs", "area")
    assert (code, err) == (0, "")
    assert out == (
        "# refs area  2 line(s) in 2 file(s)  name-match  built\n"
        "matches by name only; 2 definition(s) of this name exist\n"
        f"{SHAPES}:17  in area  return area(side, side);\n"
        f"{UTIL}:9  in twice  return shapes.area(2) * 2;\n"
    )


def test_refs_enclosing_member_types_and_imports(repo, capsys):
    _, out, _ = dx(capsys, "refs", "Util")
    assert lines(out) == [
        "# refs Util  2 line(s) in 1 file(s)  name-match  built",
        "matches by name only; 1 definition(s) of this name exist",
        "Script.java:1  in -  import org.demo.Util;",
        "Script.java:5  in run  return Util.abbreviate(\"hello\", 3);",
    ]
    _, out, _ = dx(capsys, "refs", "count")
    assert lines(out)[2:] == [
        f"{SHAPES}:12  in Shapes  count = 0;",
        f"{SHAPES}:22  in area  count = max(count, w * h);",
    ]
    _, out, _ = dx(capsys, "refs", "Painter")
    assert lines(out)[2:] == [f"{COLOR}:10  in Brush  public static class Brush implements Painter {{"]


def test_refs_zero_is_not_an_error(repo, capsys):
    code, out, err = dx(capsys, "refs", "nowhere")
    assert (code, err) == (0, "")
    assert out == (
        "# refs nowhere  0 line(s) in 0 file(s)  name-match  built\n"
        "matches by name only; 0 definition(s) of this name exist\n"
    )


def test_refs_in_and_limit(repo, capsys):
    _, out, _ = dx(capsys, "refs", "Color", "--in", "src/")
    assert lines(out)[0] == "# refs Color  2 line(s) in 1 file(s) under src  name-match  built"
    _, out, _ = dx(capsys, "refs", "Color", "--in", "Script.java")
    assert lines(out)[0] == "# refs Color  0 line(s) in 0 file(s) under Script.java  name-match  cached"
    code, out, err = dx(capsys, "refs", "Color", "--in", "Script")  # a path now, not a string prefix
    assert (code, out, err) == (1, "", "dx: no such path in the repository: Script\n")
    _, out, _ = dx(capsys, "refs", "max", "--limit", "1")
    assert lines(out) == [
        "# refs max  4 line(s) in 2 file(s)  name-match  cached",
        "matches by name only; 0 definition(s) of this name exist",
        f"{SHAPES}:4  in -  import static java.lang.Math.max;",
        f"{SHAPES}  1 more",
        f"{UTIL}  2 more",
    ]


def test_refs_rejects_dotted_name(repo, capsys):
    code, _, err = dx(capsys, "refs", "Util.abbreviate")
    assert code == 1
    assert err.startswith("dx: ")


# --- refresh --------------------------------------------------------------


def test_edit_delete_and_add_are_picked_up(repo, capsys):
    dx(capsys, "def", "area")
    util = repo / UTIL
    util.write_text(
        util.read_text(encoding="utf-8").replace("twice", "thrice").replace("* 2", "* 3"),
        encoding="utf-8", newline="\n",
    )
    (repo / "Script.java").unlink()
    (repo / "src" / "New.java").write_text("class New {\n    int area() { return 1; }\n}\n", encoding="utf-8", newline="\n")

    _, out, _ = dx(capsys, "refs", "area")
    assert lines(out) == [
        "# refs area  2 line(s) in 2 file(s)  name-match  refreshed 3",
        "matches by name only; 3 definition(s) of this name exist",
        f"{SHAPES}:17  in area  return area(side, side);",
        f"{UTIL}:9  in thrice  return shapes.area(2) * 3;",
    ]
    code, _, err = dx(capsys, "def", "Script")
    assert code == 1
    _, out, _ = dx(capsys, "def", "area", "--in", "src/New.java")
    assert lines(out)[1:] == ["src/New.java  New  int area()  L2"]


def test_touch_without_change_is_cached(repo, capsys):
    dx(capsys, "index")
    f = repo / SHAPES
    os.utime(f, (f.stat().st_atime + 10, f.stat().st_mtime + 10))
    _, out, _ = dx(capsys, "def", "area")
    assert lines(out)[0].endswith("  cached")


def test_index_command_and_rebuild(repo, capsys):
    code, out, err = dx(capsys, "index")
    assert (code, err) == (0, "")
    rows = lines(out)
    assert rows[0] == "# repo  index  4 files  18 definitions  syntax  built"
    assert rows[1].startswith("elapsed ") and " s  index " in rows[1]
    assert len(rows) == 2
    _, out, _ = dx(capsys, "index")
    assert lines(out)[0].endswith("  cached")
    _, out, _ = dx(capsys, "index", "--rebuild")
    assert lines(out)[0].endswith("  built")
    assert symindex.db_path(repo).is_file()
    assert (repo / ".dixit" / ".gitignore").read_text() == "*\n"


def test_index_path_argument_and_partial(repo, tmp_path, capsys):
    (repo / "src" / "Broken.java").write_text("class Broken {\n    void ok() {}\n    void bad( {\n}\n", encoding="utf-8")
    os.chdir(tmp_path)
    _, out, _ = dx(capsys, "index", str(repo / "src"))
    rows = lines(out)
    assert rows[0].startswith("# repo  index  5 files  ")
    assert rows[2] == "partial: 1 file(s)"
    os.chdir(repo)
    _, out, _ = dx(capsys, "def", "ok")
    assert lines(out)[1:] == ["src/Broken.java  Broken  void ok()  L2"]


def test_not_a_git_repo(plain, capsys):
    (plain / "target").mkdir()
    (plain / "target" / "Gen.java").write_text("class Gen {}\n", encoding="utf-8")
    (plain / ".hidden").mkdir()
    (plain / ".hidden" / "Hid.java").write_text("class Hid {}\n", encoding="utf-8")
    _, out, _ = dx(capsys, "index")
    assert lines(out)[0].startswith("# plain  index  4 files  ")
    assert dx(capsys, "def", "Gen")[0] == 1


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_repo_lists_tracked_and_untracked_not_ignored(tmp_path, monkeypatch, capsys):
    root = _copy(tmp_path / "g")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def git(*a):
        subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, env=env)

    git("init", "-q")
    (root / ".gitignore").write_text("gen/\n", encoding="utf-8")
    (root / "gen").mkdir()
    (root / "gen" / "Ignored.java").write_text("class Ignored {}\n", encoding="utf-8")
    git("add", "Script.java", "src")
    (root / "Untracked.java").write_text("class Untracked {}\n", encoding="utf-8")
    (root / "target").mkdir()
    (root / "target" / "Kept.java").write_text("class Kept {}\n", encoding="utf-8")  # not ignored by git
    monkeypatch.chdir(root)
    _, out, _ = dx(capsys, "index")
    assert lines(out)[0].startswith("# g  index  6 files  ")
    assert dx(capsys, "def", "Untracked")[0] == 0
    assert dx(capsys, "def", "Kept")[0] == 0
    assert dx(capsys, "def", "Ignored")[0] == 1


def test_corrupt_index_is_rebuilt(repo, capsys):
    dx(capsys, "index")
    symindex.db_path(repo).write_bytes(b"garbage" * 1000)
    code, out, err = dx(capsys, "def", "area")
    assert (code, err) == (0, "")
    assert lines(out)[0] == "# def area  2 definition(s) in 1 file(s)  syntax  built"


# --- the interface for other tasks -----------------------------------------


def test_open_index_interface(repo):
    from dxit.symindex import open_index

    with open_index(repo) as index:
        stats = index.refresh()
        assert (stats.files, stats.origin) == (4, "built")
        assert index.files() == ["Script.java", COLOR, SHAPES, UTIL]
        defs = index.definitions("Brush")
        assert [(d.kind, d.container, d.path, d.start_line, d.end_line) for d in defs] == [
            ("class", "Color", COLOR, 10, 13)
        ]
        assert defs[0].fqn == "org.demo.Color.Brush"
        (paint,) = [d for d in index.definitions("paint") if d.container == "Color.Brush"]
        assert paint.fqn == "org.demo.Color.Brush#paint"
        assert len(index.definitions()) == 18
        refs = index.references("area")
        assert [(r.path, r.line, r.enclosing) for r in refs] == [(SHAPES, 17, "area"), (UTIL, 9, "twice")]


def test_package_and_imports(repo):
    from dxit.symindex import Import, open_index

    with open_index(repo) as index:
        index.refresh()
        shapes = index.file_info(SHAPES)
        assert shapes.path == SHAPES
        assert shapes.package == "org.demo"
        assert shapes.imports == (
            Import(name="java.util.List", static=False, wildcard=False, line=3),
            Import(name="java.lang.Math.max", static=True, wildcard=False, line=4),
            Import(name="java.util.*", static=False, wildcard=True, line=5),
        )
        script = index.file_info("Script.java")
        assert script.package == ""
        assert script.imports == (Import("org.demo.Util", False, False, 1),)
        assert index.file_info(UTIL).imports == ()
        assert index.file_info("Missing.java") is None

    f = repo / "Script.java"
    f.write_text("package app;\nimport static org.demo.Util.*;\n" + f.read_text(encoding="utf-8"),
                 encoding="utf-8", newline="\n")
    with open_index(repo) as index:
        assert index.refresh().origin == "refreshed 1"
        script = index.file_info("Script.java")
        assert script.package == "app"
        assert script.imports == (
            Import("org.demo.Util.*", True, True, 2),
            Import("org.demo.Util", False, False, 3),
        )
        assert index.definitions("Script")[0].fqn == "app.Script"


# --- fix round 1 --------------------------------------------------------------


AREA_ROWS = [
    f"{SHAPES}  Shapes  public int area(int side)  L16-L18",
    f"{SHAPES}  Shapes  public int area(int w, int h)  L20-L24",
]
SHAPES_CLASS = f"{SHAPES}  -  public class Shapes  L8-L29"
SHAPES_CTOR = f"{SHAPES}  Shapes  public Shapes()  L11-L13"
BRUSH_PAINT = f"{COLOR}  Color.Brush  public void paint(Color color)  L11-L12"


@pytest.mark.parametrize("query, expected", [
    ("Shapes", [SHAPES_CLASS, SHAPES_CTOR]),
    ("org.demo.Shapes", [SHAPES_CLASS]),
    ("demo.Shapes", [SHAPES_CLASS]),
    ("Shapes.area", AREA_ROWS),
    ("demo.Shapes.area", AREA_ROWS),
    ("Shapes#area", AREA_ROWS),
    ("org.demo.Shapes#area", AREA_ROWS),
    ("Shapes#Shapes", [SHAPES_CTOR]),
    ("Color.Brush", [f"{COLOR}  Color  public static class Brush implements Painter  L10-L13"]),
    ("org.demo.Color.Brush#paint", [BRUSH_PAINT]),
    ("Brush#paint", [BRUSH_PAINT]),
    ("Script#run", ["Script.java  Script  String run()  L4-L6"]),
])
def test_def_accepts_every_printed_name_form(plain, capsys, query, expected):
    code, out, err = dx(capsys, "def", query)
    assert (code, err) == (0, "")
    assert lines(out)[1:] == expected


def test_def_rejects_partial_package_segments(plain, capsys):
    assert dx(capsys, "def", "emo.Shapes")[0] == 1
    assert dx(capsys, "def", "Color#Brush")[0] == 1  # `#` names a member, Brush is a type
    code, _, err = dx(capsys, "def", "org.demo.shapes#AREA")
    assert code == 1
    assert err == "dx: no definition named 'org.demo.shapes#AREA' (differs only in letter case: org.demo.Shapes#area)\n"


def test_def_fqn_round_trips(plain, capsys):
    from dxit.symindex import open_index

    with open_index(plain) as index:
        index.refresh()
        definitions = index.definitions()
    for d in definitions:
        rng = f"L{d.start_line}" if d.start_line == d.end_line else f"L{d.start_line}-L{d.end_line}"
        code, out, err = dx(capsys, "def", d.fqn)
        assert (code, err) == (0, ""), d.fqn
        assert f"{d.path}  {d.container or '-'}  {d.signature}  {rng}" in lines(out)[1:], d.fqn


def test_concurrent_refresh_waits_and_reuses_rows(plain, monkeypatch):
    from dxit import symindex

    real = symindex.Index._write_changes
    listing = threading.Event()

    def slow_write(self):
        # The second refresh has seen the changes without a lock; the other refresh
        # writes them in this window, before this one takes the lock.
        if threading.current_thread() is not threading.main_thread():
            listing.set()
            time.sleep(1.0)
        return real(self)

    monkeypatch.setattr(symindex.Index, "_write_changes", slow_write)
    with symindex.open_index(plain) as first:
        first.refresh()  # runs in the main thread: no pause
    for n in ("One", "Two"):  # two changes both refreshes will see
        (plain / f"{n}.java").write_text(f"class {n} {{}}\n", encoding="utf-8")
    results: dict = {}

    def second():
        try:
            with symindex.open_index(plain) as b:
                results["b"] = b.refresh()
        except BaseException as e:  # noqa: BLE001 - reported below
            results["b"] = e

    worker = threading.Thread(target=second)
    worker.start()
    assert listing.wait(10)
    with symindex.open_index(plain) as a:
        results["a"] = a.refresh()
    worker.join(30)
    # A wrote the four files; B read the stored state again under the lock and found nothing to do.
    assert (results["a"].files, results["a"].origin) == (6, "refreshed 2")
    assert (results["b"].files, results["b"].origin) == (6, "cached")


def test_same_size_rewrite_within_racy_window_is_seen(plain, capsys):
    f = plain / UTIL
    f.write_bytes(f.read_bytes())  # modified just now (copytree kept the fixture's old time)
    dx(capsys, "index")
    st = f.stat()
    f.write_bytes(f.read_bytes().replace(b"twice", b"twicE"))
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    code, out, _ = dx(capsys, "def", "twicE")
    assert code == 0
    assert lines(out)[0].endswith("  refreshed 1")


def test_same_size_rewrite_with_old_mtime_needs_rebuild(plain, capsys):
    f = plain / UTIL
    old = time.time_ns() - 3600 * 10**9
    os.utime(f, ns=(old, old))
    dx(capsys, "index")
    f.write_bytes(f.read_bytes().replace(b"twice", b"twicE"))
    os.utime(f, ns=(old, old))
    assert dx(capsys, "def", "twicE")[0] == 1  # the documented limit
    dx(capsys, "index", "--rebuild")
    assert dx(capsys, "def", "twicE")[0] == 0


@pytest.mark.skipif(sys.platform != "win32", reason="an open file blocks deletion only on Windows")
def test_rebuild_that_cannot_replace_the_index_is_an_error(plain, capsys):
    dx(capsys, "index")
    db = symindex.db_path(plain)
    db.write_bytes(b"garbage" * 1000)
    with open(db, "rb"):
        code, out, err = dx(capsys, "index", "--rebuild")
        assert (code, out) == (1, "")
        assert err.startswith("dx: cannot rebuild the index ")
        code, out, err = dx(capsys, "def", "area")  # a query still answers, from memory
        assert (code, err) == (0, "")
        assert lines(out)[0].endswith("  built")
        assert lines(out)[1] == "note: index cannot be stored; the whole repo is parsed on every call"


def test_query_that_builds_shows_built_and_seconds(plain, capsys):
    main(["def", "area"])
    out = capsys.readouterr().out
    assert re.match(r"# def area  2 definition\(s\) in 1 file\(s\)  syntax  built  \d+\.\d\d s\n", out)
    _, out, _ = dx(capsys, "index", "--rebuild")
    assert lines(out)[0].endswith("  built")


def test_version_key_covers_tree_sitter_versions(monkeypatch):
    import importlib.metadata

    from dxit import symindex

    symindex._version.cache_clear()
    before = symindex._version()
    symindex._version.cache_clear()
    monkeypatch.setattr(importlib.metadata, "version", lambda dist: "0.0.0-test")
    try:
        assert symindex._version() != before
    finally:
        symindex._version.cache_clear()


def test_refs_more_lines_are_capped(tmp_path, monkeypatch, capsys):
    (tmp_path / "pom.xml").write_text("<project/>\n", encoding="utf-8")  # marks the folder as a repository
    for i in range(25):
        (tmp_path / f"A{i:02}.java").write_text(f"class A{i:02} {{ Foo f; }}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    _, out, _ = dx(capsys, "refs", "Foo", "--limit", "1")
    rows = lines(out)
    assert rows[0] == "# refs Foo  25 line(s) in 25 file(s)  name-match  built"
    assert rows[2] == "A00.java:1  in f  class A00 { Foo f; }"
    assert rows[3:23] == [f"A{i:02}.java  1 more" for i in range(1, 21)]
    assert rows[23:] == ["4 more file(s), 4 more line(s)"]


# --- fix round 2 --------------------------------------------------------------


@pytest.fixture
def read_only_index(plain, capsys):
    """The fixture indexed once, then the index file made read-only."""
    dx(capsys, "index")
    db = symindex.db_path(plain)
    os.chmod(db, stat.S_IREAD)
    yield db
    os.chmod(db, stat.S_IREAD | stat.S_IWRITE)


def _no_parse(monkeypatch):
    from dxit import symindex

    def fail(data):
        raise AssertionError("the parser was called")

    monkeypatch.setattr(symindex, "_parse", fail)


def test_unchanged_query_does_not_write_the_index(plain, capsys, monkeypatch):
    dx(capsys, "index")
    db = symindex.db_path(plain)
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    _no_parse(monkeypatch)
    _, out, _ = dx(capsys, "def", "area")
    assert lines(out)[0].endswith("  cached")
    _, out, _ = dx(capsys, "refs", "area")
    assert lines(out)[0].endswith("  cached")
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before


def test_read_only_index_unchanged_answers_cached_without_parsing(plain, read_only_index, capsys, monkeypatch):
    _no_parse(monkeypatch)
    code, out, err = dx(capsys, "def", "area")
    assert (code, err) == (0, "")
    assert out == (
        "# def area  2 definition(s) in 1 file(s)  syntax  cached\n"
        f"{SHAPES}  Shapes  public int area(int side)  L16-L18\n"
        f"{SHAPES}  Shapes  public int area(int w, int h)  L20-L24\n"
    )


def test_read_only_index_with_a_change_answers_right_with_a_note(plain, read_only_index, capsys, monkeypatch):
    from dxit import symindex

    before = read_only_index.read_bytes()
    parsed = []
    real = symindex._parse
    monkeypatch.setattr(symindex, "_parse", lambda data: parsed.append(data) or real(data))
    (plain / "src" / "New.java").write_text("class New {\n    int area() { return 1; }\n}\n", encoding="utf-8")
    for _ in range(2):  # the change is re-read on every call
        code, out, err = dx(capsys, "def", "area")
        assert (code, err) == (0, "")
        assert lines(out) == [
            "# def area  3 definition(s) in 2 file(s)  syntax  refreshed 1",
            "note: index is read-only; changes are re-read on every call",
            "src/New.java  New  int area()  L2",
            f"{SHAPES}  Shapes  public int area(int side)  L16-L18",
            f"{SHAPES}  Shapes  public int area(int w, int h)  L20-L24",
        ]
    assert len(parsed) == 2  # only the new file, once per call: not the whole repo
    assert read_only_index.read_bytes() == before


def test_busy_writer_answers_from_last_committed_state(plain, capsys, monkeypatch):
    from dxit import symindex

    dx(capsys, "index")
    monkeypatch.setattr(symindex, "BUSY_TIMEOUT", 0.3)
    (plain / "src" / "New.java").write_text("class New {}\n", encoding="utf-8")
    blocker = sqlite3.connect(symindex.db_path(plain), isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        code, out, err = dx(capsys, "def", "area")
    finally:
        blocker.close()
    assert (code, err) == (0, "")
    assert lines(out)[:2] == [
        "# def area  2 definition(s) in 1 file(s)  syntax  cached",
        "note: another dx is rebuilding the index; this answer may be out of date",
    ]


def test_query_during_a_rebuild_reads_the_old_index_without_waiting(plain, capsys, monkeypatch):
    from dxit import symindex

    dx(capsys, "index")
    monkeypatch.setattr(symindex, "BUSY_TIMEOUT", 0.3)  # waiting at all would give a note
    real = symindex.Index._changes
    building = threading.Event()
    done = threading.Event()

    def slow_changes(self, *a):
        if threading.current_thread() is not threading.main_thread():
            building.set()
            done.wait(10)  # the rebuild holds its transaction until the query has answered
        return real(self, *a)

    monkeypatch.setattr(symindex.Index, "_changes", slow_changes)
    results: dict = {}

    def rebuild():
        try:
            with symindex.open_index(plain, rebuild=True) as index:
                results["rebuild"] = index.refresh()
        except BaseException as e:  # noqa: BLE001 - reported below
            results["rebuild"] = e

    worker = threading.Thread(target=rebuild)
    worker.start()
    try:
        assert building.wait(10)
        code, out, err = dx(capsys, "def", "area")
    finally:
        done.set()
        worker.join(30)
    assert (code, err) == (0, "")
    assert lines(out) == [
        "# def area  2 definition(s) in 1 file(s)  syntax  cached",
        f"{SHAPES}  Shapes  public int area(int side)  L16-L18",
        f"{SHAPES}  Shapes  public int area(int w, int h)  L20-L24",
    ]
    assert (results["rebuild"].files, results["rebuild"].origin) == (4, "built")


def test_second_builder_with_no_index_waits_briefly_then_answers_from_memory(plain, capsys, monkeypatch):
    from dxit import symindex

    monkeypatch.setattr(symindex, "BUILD_WAIT", 0.1)
    (plain / ".dixit").mkdir()
    blocker = sqlite3.connect(symindex.db_path(plain), isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        code, out, err = dx(capsys, "def", "area")
    finally:
        blocker.close()
    assert (code, err) == (0, "")
    assert lines(out) == [
        "# def area  2 definition(s) in 1 file(s)  syntax  built",
        "note: another dx is rebuilding the index; this answer was built from the files",
        f"{SHAPES}  Shapes  public int area(int side)  L16-L18",
        f"{SHAPES}  Shapes  public int area(int w, int h)  L20-L24",
    ]


def test_index_header_shows_the_build_seconds_like_the_query_headers(repo, capsys):
    assert main(["index"]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert re.search(r"  index  4 files  18 definitions  syntax  built  \d+\.\d\d s$", first)
    assert main(["index"]) == 0
    assert capsys.readouterr().out.splitlines()[0].endswith("  syntax  cached")


def test_dependency_map_accessors_read_the_index_and_leave_it_alone(repo):
    from dxit.symindex import open_index

    with open_index(repo) as index:
        index.refresh()
        before = symindex.db_path(repo).read_bytes()
        entries = index.file_entries()
        types = index.type_definitions()
        by_path = {e.path: e for e in entries}
        some = entries[0]
        occs = index.occurrences_in_file(some.id)
        names = sorted({n for n, _ in occs})[:3]
        using = index.files_using(names)
        everything = index.files_using([])
        many = index.files_using([f"no{i}" for i in range(1200)] + names)  # more than one chunk
    assert symindex.db_path(repo).read_bytes() == before

    # file_entries: every indexed file, ordered by id, with package and imports
    assert [e.path for e in entries] == [p for p in sorted(by_path, key=lambda p: by_path[p].id)]
    with open_index(repo) as index:
        assert sorted(e.path for e in entries) == index.files()
        info = index.file_info(some.path)
    assert (some.package, some.imports) == (info.package, info.imports)

    # type_definitions: only type kinds, each tied to a file id of file_entries
    ids = {e.id for e in entries}
    assert types and all(t.file_id in ids for t in types)
    with open_index(repo) as index:
        defs = [d for d in index.definitions() if d.kind in ("class", "interface", "enum", "record", "annotation")]
    assert sorted((by_path[d.path].id, d.name, d.container) for d in defs) == sorted(
        (t.file_id, t.name, t.container) for t in types)

    # occurrences_in_file and files_using agree with each other
    assert occs and all(isinstance(n, str) and line >= 1 for n, line in occs)
    assert some.id in using and using <= ids
    assert everything == set()
    assert some.id in many
