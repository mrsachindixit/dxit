"""Which folder a repository-scoped command treats as the repository (dxit.common.find_root)."""

from pathlib import Path

import pytest

from dxit import symindex
from dxit.cli import main
from dxit.common import BUILD_FILES, DxError, find_root

JAVA = "package p;\n\npublic class A {\n    void run() {}\n}\n"


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """A folder with Java files but no .git, no build file and no .dixit, as the current folder."""
    folder = tmp_path / "bare"
    (folder / "src" / "p").mkdir(parents=True)
    (folder / "src" / "p" / "A.java").write_text(JAVA, encoding="utf-8")
    assert not any((p / ".git").exists() or any((p / b).exists() for b in BUILD_FILES)
                   for p in (folder, *folder.parents)), "a marker above the temp folder"
    monkeypatch.chdir(folder)
    return folder


TAKE_A_FOLDER = ("index", "commands", "modules")


def message(folder: Path, command: str) -> str:
    """The error, which suggests passing a folder only to the commands that take one."""
    advice = "run it from a project folder" + (" or pass the folder" if command in TAKE_A_FOLDER else "")
    return f"dx: not inside a repository (no .git and no build file above {folder.resolve().as_posix()}); {advice}\n"


def test_git_root_from_a_subfolder(tmp_path, monkeypatch):
    (tmp_path / "r" / ".git").mkdir(parents=True)
    (tmp_path / "r" / "a" / "b").mkdir(parents=True)
    (tmp_path / "r" / "a" / "pom.xml").write_text("<project/>")  # git wins over a nearer build file
    monkeypatch.chdir(tmp_path / "r" / "a" / "b")
    assert find_root() == (tmp_path / "r").resolve()
    assert find_root(str(tmp_path / "r" / "a")) == (tmp_path / "r").resolve()


@pytest.mark.parametrize("marker", [*BUILD_FILES, ".dixit"])
def test_nearest_build_file_or_dixit_folder(bare, marker):
    if marker == ".dixit":
        (bare / ".dixit").mkdir()
    else:
        (bare / marker).write_text("", encoding="utf-8")
    assert find_root() == bare.resolve()
    assert find_root(str(bare / "src" / "p" / "A.java")) == bare.resolve()


def test_explicit_folder_is_the_root_only_when_nothing_marks_one(bare):
    assert find_root(str(bare / "src"), explicit=True) == (bare / "src").resolve()
    with pytest.raises(DxError, match="not inside a repository"):
        find_root(str(bare / "src"))
    with pytest.raises(DxError, match="not inside a repository"):
        find_root(explicit=True)  # no folder named: the current folder is not taken


def test_missing_path(bare):
    with pytest.raises(DxError, match="path not found: nope"):
        find_root("nope")
    (bare / "pom.xml").write_text("")
    assert find_root("src/p/Gone.java", must_exist=False) == bare.resolve()


@pytest.mark.parametrize("argv", [
    ["def", "A"], ["refs", "A"], ["index"], ["export"], ["import", "--list"], ["repos"],
    ["callers", "A.run"], ["implementers", "A"], ["deps", "src/p/A.java"], ["dependents", "src/p/A.java"],
    ["commands"], ["modules"], ["history", "src/p/A.java"], ["hotspots"],
], ids=lambda a: a[0])
def test_every_repository_command_refuses_a_bare_folder(bare, capsys, argv):
    code = main(argv)
    cap = capsys.readouterr()
    looked_from = bare / "src" / "p" if "src/p/A.java" in argv else bare  # a file argument's folder
    assert (code, cap.out, cap.err) == (1, "", message(looked_from, argv[0]))
    assert not (bare / ".dixit").exists()


def test_a_named_folder_is_used_by_the_commands_that_take_one(bare, capsys):
    assert main(["index", "src"]) == 0
    assert capsys.readouterr().out.startswith("# src  index  1 file  ")
    assert symindex.db_path(bare / "src").is_file()
    assert main(["commands", "src"]) == 0
    assert capsys.readouterr().out.startswith("# src  commands  0 build systems  ")
    assert main(["modules", "src"]) == 0
    assert capsys.readouterr().out.startswith("# src  modules  0 modules  ")


def test_a_build_file_makes_a_bare_folder_a_repository(bare, capsys):
    (bare / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    assert main(["def", "A"]) == 0
    assert capsys.readouterr().out.startswith("# def A  1 definition(s) in 1 file(s)  syntax  built")
    assert symindex.db_path(bare).is_file()


def test_history_needs_git_even_where_a_build_file_marks_the_root(bare, capsys):
    (bare / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    assert main(["history", "src/p/A.java"]) == 1
    assert capsys.readouterr().err == "dx: not a git repository: bare\n"
