"""One header rule and one error shape for every command (section F)."""

import argparse
import hashlib
import re
import shutil
from pathlib import Path

import pytest

from dxit.cli import main

SYMBOLS = Path(__file__).parent / "fixtures" / "symbols"


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


# --- limits -------------------------------------------------------------------------

LIMITS = [
    (["refs", "x", "--limit", "{n}"], "--limit"),
    (["dependents", "A.java", "--limit", "{n}"], "--limit"),
    (["dependents", "A.java", "--depth", "{n}"], "--depth"),
    (["callers", "A.b", "--limit", "{n}"], "--limit"),
    (["history", "f.txt", "--top", "{n}"], "--top"),
    (["hotspots", "--top", "{n}"], "--top"),
]


@pytest.mark.parametrize("n", ["0", "-3"])
@pytest.mark.parametrize("argv, option", LIMITS, ids=[f"{a[0]} {o}" for a, o in LIMITS])
def test_limits_must_be_1_or_more(capsys, argv, option, n):
    assert dx(capsys, *[a.format(n=n) for a in argv]) == (1, "", f"dx: {option} must be 1 or more\n")


# --- argument errors and --version -----------------------------------------------------


@pytest.mark.parametrize("argv, message", [
    (["outline"], "dx: the following arguments are required: file (see: dx outline --help)\n"),
    (["refs", "x", "--limit", "many"], "dx: argument --limit: invalid int value: 'many' (see: dx refs --help)\n"),
    (["callers", "A.b", "--relation", "bogus"], None),
    (["nosuchcommand"], None),
])
def test_argument_errors_are_one_line_with_exit_code_1(capsys, argv, message):
    code, out, err = dx(capsys, *argv)
    assert (code, out) == (1, "")
    assert err.count("\n") == 1 and err.startswith("dx: ")
    if message is not None:
        assert err == message
    else:
        assert err.endswith(f"(see: dx{' callers' if argv[0] == 'callers' else ''} --help)\n")


def test_help_is_unchanged(capsys):
    with pytest.raises(SystemExit) as ei:
        main(["refs", "--help"])
    assert ei.value.code == 0
    assert capsys.readouterr().out.startswith("usage: dx refs ")


def test_version(capsys):
    from importlib.metadata import version

    with pytest.raises(SystemExit) as ei:
        main(["--version"])
    assert ei.value.code == 0
    assert capsys.readouterr().out == f"dx {version('dxit')}\n"


@pytest.mark.parametrize("word", ["names-target", "resolves-to-target", "may-dispatch", "resolves"])
def test_callers_relation_takes_the_printed_words(tmp_path, monkeypatch, capsys, word):
    monkeypatch.chdir(tmp_path)  # no repository: the arguments parse, then the root check refuses
    code, out, err = dx(capsys, "callers", "A.b", "--relation", word)
    assert (code, out) == (1, "")
    assert err.startswith("dx: not inside a repository")


# --- no absolute local path in headers and bodies ------------------------------------------


def test_repository_headers_name_the_root_folder_not_its_path(tmp_path, monkeypatch, capsys):
    root = tmp_path / "myrepo"
    shutil.copytree(SYMBOLS, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    outputs = []
    for argv in (["index"], ["export"], ["import", ".dixit/export/dixit-metadata.json", "--as", "copy"],
                 ["import", "--list"], ["repos"], ["commands"], ["modules"]):
        code, out, err = dx(capsys, *argv)
        assert (code, err) == (0, ""), argv
        assert out.startswith("# myrepo  "), out
        outputs.append(out)
    everything = "\n".join(outputs)
    for local in {str(tmp_path), tmp_path.as_posix(), str(tmp_path.resolve()), tmp_path.resolve().as_posix()}:
        lines = [ln for ln in everything.splitlines() if local in ln and not ln.startswith("  ")]
        assert lines == []  # only the tools: section of dx commands (indented) may name local paths


# --- counts --------------------------------------------------------------------------------


@pytest.fixture
def history_repo(tmp_path, monkeypatch):
    import dxit.githistory as githistory

    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    for rel in ("a.txt", "b.txt"):
        (root / rel).write_text("x\n", encoding="utf-8")
    log = "\x01Al\x002024-02-01T12:00:00+00:00\x02\x00\na.txt\x00b.txt\x00"
    monkeypatch.setattr(githistory, "git", lambda root, *a: (0, "true\n.git\n" + "a" * 40 + "\n")
                        if a[0] == "rev-parse" else (0, log))
    monkeypatch.chdir(root)
    return root


def test_history_says_1_commit_and_leaves_out_an_empty_left_out_line(history_repo, capsys):
    code, out, _ = dx(capsys, "history", "a.txt")
    assert code == 0
    assert out == (
        "# a.txt  history  1 commit  git  fresh\n"
        "first: 2024-02-01  last: 2024-02-01\n"
        "authors:\n"
        "  1  Al\n"
        "changes with (share of 1 commit):\n"
        "  1  100%  b.txt\n"
    )


def test_hotspots_top_is_never_larger_than_the_total(history_repo, capsys):
    code, out, _ = dx(capsys, "hotspots")
    assert out.splitlines()[0] == "# proj  hotspots  top 2 of 2 files  git  fresh"
    code, out, _ = dx(capsys, "hotspots", "a.txt")
    assert out.splitlines()[0] == "# proj  hotspots  top 1 of 1 file under a.txt  git  cached"


def test_history_cache_key_holds_a_hash_of_its_source():
    from dxit import githistory

    digest = hashlib.sha256(Path(githistory.__file__).read_bytes()).hexdigest()
    assert githistory._SCHEMA == f"{githistory.SCHEMA_VERSION}:{digest}"
