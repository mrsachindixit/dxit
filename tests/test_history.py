import argparse
import os
import shutil
import subprocess

import pytest

from dxit import githistory
from dxit.common import DxError
from dxit.commands import history



def git(repo, *args, env=None):
    full = {**os.environ, **(env or {})}
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=full, check=True, capture_output=True)


def commit(repo, author, date, changes):
    """changes maps a path to its new text, or to None to delete the file."""
    for path, text in changes.items():
        if text is None:
            (repo / path).unlink()
        else:
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "-A", "--", *changes)  # one call: git is slow to start on this machine
    stamp = f"{date}T12:00:00+00:00"
    env = {
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
        "GIT_AUTHOR_NAME": author,
        "GIT_COMMITTER_NAME": author,
        "GIT_AUTHOR_EMAIL": "secret@example.com",
        "GIT_COMMITTER_EMAIL": "secret@example.com",
    }
    git(repo, "commit", "-q", "-m", f"change {date}", env=env)


@pytest.fixture(scope="module")
def template_repo(tmp_path_factory):
    """Built once (git is slow to start here); each test gets its own copy."""
    tmp_path = tmp_path_factory.mktemp("template")
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Local")
    git(tmp_path, "config", "user.email", "local@example.com")
    commit(tmp_path, "Alice", "2024-01-01", {"src/A.txt": "a1\n", "src/B.txt": "b1\n", "D.txt": "d\n"})
    commit(
        tmp_path,
        "Bob",
        "2024-02-01",
        {"src/A.txt": "a1\na2\n", "src/B.txt": "b1\nb2\n", "odd/with space.txt": "s\n", "odd/été.txt": "e\n"},
    )
    commit(tmp_path, "Alice", "2024-03-01", {"src/A.txt": "a1\na2\na3\n", "src/C.txt": "c\n", "D.txt": None})
    big = {f"gen/f{i:02d}.txt": "x\n" for i in range(51)}
    big["src/A.txt"] = "a1\na2\na3\na4\n"
    commit(tmp_path, "Alice", "2024-04-01", big)
    return tmp_path


@pytest.fixture
def repo(template_repo, tmp_path):
    target = tmp_path / "repo"
    shutil.copytree(template_repo, target)
    return target


def run_history(repo, file, top=5):
    return history.run_history(argparse.Namespace(file=str(file), top=top))


def run_hotspots(repo, prefix=None, top=20, since=None, monkeypatch=None):
    monkeypatch.chdir(repo)
    return history.run_hotspots(argparse.Namespace(prefix=prefix, top=top, since=since))


@pytest.mark.slow
def test_history_counts_dates_authors_and_changes_with(repo):
    out = run_history(repo, repo / "src" / "A.txt")
    assert out == (
        "# src/A.txt  history  4 commits  git  fresh\n"
        "first: 2024-01-01  last: 2024-04-01\n"
        "authors:\n"
        "  3  Alice\n"
        "  1  Bob\n"
        "changes with (share of 4 commits):\n"
        "  (1 commit touching more than 50 files left out)\n"
        "  2  50%  D.txt\n"
        "  2  50%  src/B.txt\n"
        "  1  25%  odd/with space.txt\n"
        "  1  25%  odd/été.txt\n"
        "  1  25%  src/C.txt\n"
    )
    assert "secret@example.com" not in out


@pytest.mark.slow
def test_history_top_limits_lists(repo):
    out = run_history(repo, repo / "src" / "A.txt", top=1)
    assert "  1  Bob" not in out
    assert "src/C.txt" not in out
    assert "D.txt" in out


@pytest.mark.slow
def test_history_second_call_is_cached(repo):
    run_history(repo, repo / "src" / "A.txt")
    assert run_history(repo, repo / "src" / "A.txt").startswith("# src/A.txt  history  4 commits  git  cached\n")
    assert (repo / ".dixit" / ".gitignore").read_bytes() == b"*\n"
    assert b"secret@example.com" not in githistory.db_path(repo).read_bytes()


@pytest.mark.slow
def test_history_file_without_commits(repo):
    (repo / "new.txt").write_text("n\n")
    out = run_history(repo, repo / "new.txt")
    assert out.splitlines()[0] == "# new.txt  history  0 commits  git  fresh"


@pytest.mark.slow
def test_history_of_deleted_file_is_marked_deleted(repo):
    out = run_history(repo, repo / "D.txt")
    assert out.splitlines()[0] == "# D.txt  history  2 commits  deleted  git  fresh"


@pytest.mark.slow
def test_history_of_a_folder_is_an_error(repo):
    with pytest.raises(DxError, match=r"src is a folder; dx history takes a file \(try: dx hotspots src\)"):
        run_history(repo, repo / "src")


@pytest.mark.slow
def test_names_with_space_and_non_ascii_letter(repo):
    out = run_history(repo, repo / "odd" / "with space.txt")
    assert out.splitlines()[0] == "# odd/with space.txt  history  1 commit  git  fresh"
    assert "  1  100%  odd/été.txt" in out
    assert run_history(repo, repo / "odd" / "été.txt").splitlines()[0].startswith("# odd/été.txt  history  1 commit")


def test_parse_log_keeps_names_git_would_quote():
    text = "\x01Al\x002024-01-02T00:00:00+00:00\x02\x00\na b\tc\x00say \"hi\".txt\x00back\\slash\x00new\nline\x00\x01Bo\x002024-01-03T00:00:00+00:00\x02\x00\n"
    from dxit.githistory import parse_log

    assert parse_log(text) == [
        ("Al", "2024-01-02", ["a b\tc", 'say "hi".txt', "back\\slash", "new\nline"]),
        ("Bo", "2024-01-03", []),
    ]


@pytest.mark.slow
def test_cache_is_replaced_atomically_and_leaves_no_temp_files(repo):
    run_history(repo, repo / "src" / "A.txt")
    assert sorted(p.name for p in (repo / ".dixit").iterdir()) == [".gitignore", githistory.db_path(repo).name]


@pytest.mark.slow
def test_cache_with_missing_table_is_not_deleted_but_read_from_git(repo):
    import sqlite3

    (repo / ".dixit").mkdir()
    db = githistory.db_path(repo)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE other (x)")
    con.commit()
    con.close()
    assert run_history(repo, repo / "src" / "A.txt").startswith("# src/A.txt  history  4 commits  git  fresh\n")


@pytest.mark.slow
def test_shallow_flag_is_part_of_the_cache_key(repo):
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
    assert run_history(repo, repo / "src" / "A.txt").startswith("# src/A.txt  history  4 commits  git  fresh\n")
    (repo / ".git" / "shallow").write_text(head + "\n")  # what git fetch --depth 1 leaves behind
    out = run_history(repo, repo / "src" / "A.txt")
    assert out.splitlines()[0] == "# src/A.txt  history  1 commit  git shallow  fresh"
    (repo / ".git" / "shallow").unlink()  # what git fetch --unshallow does
    assert run_history(repo, repo / "src" / "A.txt").splitlines()[0] == "# src/A.txt  history  4 commits  git  fresh"


@pytest.mark.slow
def test_detached_head(repo):
    git(repo, "checkout", "-q", "--detach", "HEAD~1")
    out = run_history(repo, repo / "src" / "A.txt")
    assert out.splitlines()[0] == "# src/A.txt  history  3 commits  git  fresh"


@pytest.mark.slow
def test_amend_is_reflected_on_the_next_call(repo):
    run_history(repo, repo / "src" / "A.txt")
    (repo / "extra.txt").write_text("e\n")
    git(repo, "add", "extra.txt")
    git(repo, "commit", "-q", "--amend", "--no-edit", env={"GIT_COMMITTER_DATE": "2024-06-01T12:00:00+00:00"})
    assert run_history(repo, repo / "extra.txt").splitlines()[0] == "# extra.txt  history  1 commit  git  fresh"


@pytest.mark.slow
def test_repository_with_no_commits(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    (tmp_path / "f.txt").write_text("x\n")
    assert run_history(tmp_path, tmp_path / "f.txt") == "# f.txt  history  0 commits  git  fresh\n"
    assert run_hotspots(tmp_path, monkeypatch=monkeypatch) == f"# {tmp_path.name}  hotspots  top 0 of 0 files  git  fresh\n"


@pytest.mark.slow
def test_new_commit_is_picked_up_without_refresh(repo):
    run_history(repo, repo / "src" / "A.txt")
    commit(repo, "Carol", "2024-05-01", {"src/A.txt": "z\n"})
    out = run_history(repo, repo / "src" / "A.txt")
    assert out.splitlines()[0] == "# src/A.txt  history  5 commits  git  fresh"
    assert "last: 2024-05-01" in out
    assert "  1  Carol" in out


@pytest.mark.slow
def test_corrupt_cache_heals(repo):
    run_history(repo, repo / "src" / "A.txt")
    githistory.db_path(repo).write_bytes(b"not a database")
    assert run_history(repo, repo / "src" / "A.txt").startswith("# src/A.txt  history  4 commits  git  fresh\n")


@pytest.mark.slow
def test_hotspots(repo, monkeypatch):
    out = run_hotspots(repo, top=3, monkeypatch=monkeypatch)
    # 56 current files: A, B, C, two odd-named and 51 generated ones (D.txt is deleted)
    assert out == (
        "# repo  hotspots  top 3 of 56 files  git  fresh\n"
        "4  src/A.txt  4\n"
        "2  src/B.txt  2\n"
        "1  gen/f00.txt  1\n"
    )


@pytest.mark.slow
def test_hotspots_prefix_and_since(repo, monkeypatch):
    out = run_hotspots(repo, prefix="src", since="2024-02-01", monkeypatch=monkeypatch)
    assert out == (
        "# repo  hotspots  top 3 of 3 files under src  git  fresh\n"
        "3  src/A.txt  4\n"
        "1  src/B.txt  2\n"
        "1  src/C.txt  1\n"
    )


@pytest.mark.slow
def test_hotspots_bad_since(repo, monkeypatch):
    with pytest.raises(DxError, match="--since"):
        run_hotspots(repo, since="yesterday", monkeypatch=monkeypatch)


def test_outside_a_repository(tmp_path, monkeypatch):
    (tmp_path / "f.txt").write_text("x\n")
    with pytest.raises(DxError, match="not inside a repository"):
        run_history(tmp_path, tmp_path / "f.txt")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(DxError, match="not inside a repository"):
        history.run_hotspots(argparse.Namespace(prefix=None, top=20, since=None))
    (tmp_path / "pom.xml").write_text("<project/>\n")  # a repository by its build file, but not git
    with pytest.raises(DxError, match="not a git repository"):
        run_history(tmp_path, tmp_path / "f.txt")
    with pytest.raises(DxError, match="not a git repository"):
        history.run_hotspots(argparse.Namespace(prefix=None, top=20, since=None))


@pytest.mark.slow
def test_missing_git(repo, monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(DxError, match="git not found on PATH"):
        run_history(repo, repo / "src" / "A.txt")


@pytest.mark.slow
def test_cli_runs_both_commands(repo, monkeypatch, capsys):
    from dxit.cli import main

    monkeypatch.chdir(repo)
    assert main(["history", "src/A.txt", "--top", "1"]) == 0
    assert capsys.readouterr().out.startswith("# src/A.txt  history  4 commits  git  fresh\n")
    assert main(["hotspots", "src", "--top", "1"]) == 0
    assert capsys.readouterr().out == "# repo  hotspots  top 1 of 3 files under src  git  cached\n4  src/A.txt  4\n"


# --- fast tests: the same logic driven with canned `git` output, no process started ---------------

CANNED = [  # newest first, as `git log` prints them
    ("Alice", "2024-04-01", [f"gen/f{i:02d}.txt" for i in range(51)] + ["src/A.txt"]),
    ("Alice", "2024-03-01", ["src/A.txt", "src/C.txt", "D.txt"]),
    ("Bob", "2024-02-01", ["src/A.txt", "src/B.txt", "odd/with space.txt", "odd/été.txt"]),
    ("Alice", "2024-01-01", ["src/A.txt", "src/B.txt", "D.txt"]),
]


def canned_log(commits=CANNED) -> str:
    return "".join(
        f"\x01{a}\x00{d}T12:00:00+00:00\x02\x00\n" + "".join(f"{f}\x00" for f in files)
        for a, d, files in commits
    )


GIT_CALLS: list[str] = []


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    """A working tree with an empty .git folder and a `git` that answers from CANNED (D.txt is deleted)."""
    import dxit.githistory as githistory

    (tmp_path / ".git").mkdir()
    for _a, _d, files in CANNED:
        for f in files:
            if f != "D.txt":
                (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path / f).write_text("x\n", encoding="utf-8")
    GIT_CALLS.clear()

    def fake_git(root, *args):
        GIT_CALLS.append(args[0])
        if args[0] == "rev-parse":
            return 0, "true\n.git\n" + "a" * 40 + "\n"
        return 0, canned_log()

    monkeypatch.setattr(githistory, "git", fake_git)
    return tmp_path


def test_canned_history_counts_dates_authors_and_changes_with(fake_repo):
    out = run_history(fake_repo, fake_repo / "src" / "A.txt")
    assert out == (
        "# src/A.txt  history  4 commits  git  fresh\n"
        "first: 2024-01-01  last: 2024-04-01\n"
        "authors:\n"
        "  3  Alice\n"
        "  1  Bob\n"
        "changes with (share of 4 commits):\n"
        "  (1 commit touching more than 50 files left out)\n"
        "  2  50%  D.txt\n"
        "  2  50%  src/B.txt\n"
        "  1  25%  odd/with space.txt\n"
        "  1  25%  odd/été.txt\n"
        "  1  25%  src/C.txt\n"
    )


def test_canned_history_top_deleted_and_second_call_cached(fake_repo):
    assert "src/C.txt" not in run_history(fake_repo, fake_repo / "src" / "A.txt", top=1)
    again = run_history(fake_repo, fake_repo / "src" / "A.txt")
    assert again.startswith("# src/A.txt  history  4 commits  git  cached\n")
    assert GIT_CALLS.count("log") == 1
    assert run_history(fake_repo, fake_repo / "D.txt").splitlines()[0] == "# D.txt  history  2 commits  deleted  git  cached"
    with pytest.raises(DxError, match="is a folder"):
        run_history(fake_repo, fake_repo / "src")


def test_canned_hotspots_prefix_since_and_bad_since(fake_repo, monkeypatch):
    out = run_hotspots(fake_repo, top=2, monkeypatch=monkeypatch)
    assert out == f"# {fake_repo.name}  hotspots  top 2 of 56 files  git  fresh\n4  src/A.txt  1\n2  src/B.txt  1\n"
    out = run_hotspots(fake_repo, prefix="src", since="2024-02-01", monkeypatch=monkeypatch)
    assert out == (
        f"# {fake_repo.name}  hotspots  top 3 of 3 files under src  git  cached\n"
        "3  src/A.txt  1\n"
        "1  src/B.txt  1\n"
        "1  src/C.txt  1\n"
    )
    with pytest.raises(DxError, match="--since"):
        run_hotspots(fake_repo, since="yesterday", monkeypatch=monkeypatch)


def test_canned_corrupt_cache_heals_and_no_repo_and_no_git(fake_repo, monkeypatch, tmp_path_factory):
    run_history(fake_repo, fake_repo / "src" / "A.txt")
    githistory.db_path(fake_repo).write_bytes(b"not a database")
    assert run_history(fake_repo, fake_repo / "src" / "A.txt").startswith("# src/A.txt  history  4 commits  git  fresh\n")
    outside = tmp_path_factory.mktemp("outside")
    (outside / "f.txt").write_text("x\n")
    (outside / "pom.xml").write_text("<project/>\n")  # a repository by its build file, but not git
    with pytest.raises(DxError, match="not a git repository"):
        run_history(outside, outside / "f.txt")
    monkeypatch.undo()  # the real git again, found nowhere
    monkeypatch.setenv("PATH", "")
    with pytest.raises(DxError, match="git not found on PATH"):
        run_history(fake_repo, fake_repo / "src" / "A.txt")
