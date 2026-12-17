"""The size rule of the read hook, the diff-file summary, and the `git diff` shell hook."""

import shutil
import subprocess
from pathlib import Path

import pytest

from dxit import hooks
from dxit.diffsum import summary
from dxit.hooks import _save_diff

LONG_PY = "x = 1\n" * 450          # 450 lines, ~2.7 KB: over the line limit only
WIDE_PY = b"x = " + b"a" * 30_000 + b"\n"  # one line, ~30 KB: over the byte limit only


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git" / "info").mkdir(parents=True)
    (root / "src").mkdir()
    monkeypatch.chdir(root)
    return root.resolve()


def read(path, session="s1", **extra):
    return {"session_id": session, "hook_event_name": "PreToolUse", "tool_name": "Read",
            "tool_input": {"file_path": str(path), **extra}}


def bash(command, session="s1"):
    return {"session_id": session, "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": command}}


# --------------------------------------------------------------------------- the size rule

def test_read_hook_fires_on_lines_alone(repo):
    (repo / "src" / "Long.py").write_text(LONG_PY, encoding="utf-8")
    out = hooks.Hooks(repo, read_guard=True).answer(read(repo / "src" / "Long.py"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"].startswith("dx: src/Long.py has 450 lines.")


def test_read_hook_fires_on_bytes_alone(repo):
    (repo / "src" / "Wide.py").write_bytes(WIDE_PY)
    out = hooks.Hooks(repo, read_guard=True).answer(read(repo / "src" / "Wide.py"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


def test_read_hook_is_silent_under_both_limits(repo):
    (repo / "src" / "Small.py").write_text("x = 1\n" * 10, encoding="utf-8")
    assert hooks.Hooks(repo, read_guard=True).answer(read(repo / "src" / "Small.py")) == {}


def test_size_rule_config_override(tmp_path):
    (tmp_path / ".git").mkdir()
    hooks.install("claude", tmp_path, read_guard=True)
    cfg = tmp_path / ".dixit" / "hooks.json"
    data = hooks.load_config(tmp_path)
    data["limit"], data["bytes"] = 3, 20
    (tmp_path / ".dixit").mkdir(exist_ok=True)
    cfg.write_text(__import__("json").dumps(data), encoding="utf-8")
    loaded = hooks.load_config(tmp_path)
    assert (loaded["limit"], loaded["bytes"]) == (3, 20)
    (tmp_path / "t.py").write_text("x = 1\ny = 2\nz = 3\nw = 4\n", encoding="utf-8")
    h = hooks.Hooks(tmp_path, limit=loaded["limit"], max_bytes=loaded["bytes"], read_guard=True)
    assert h.answer(read(tmp_path / "t.py"))  # 4 lines > 3


# --------------------------------------------------------------------------- the diff-file summary

DIFF = b"""diff --git a/src/Foo.java b/src/Foo.java
index 111..222 100644
--- a/src/Foo.java
+++ b/src/Foo.java
@@ -1,3 +1,4 @@
 class Foo {
   void a() {}
-  void b() {}
+  void b() { int x = 1; }
+  void c() {}
 }
diff --git a/README.md b/README.md
new file mode 100644
--- /dev/null
+++ b/README.md
@@ -0,0 +1,2 @@
+# One
+two
"""


def test_diff_summary_counts_and_hunks(repo):
    (repo / "src" / "Foo.java").write_text(
        "class Foo {\n  void a() {}\n  void b() { int x = 1; }\n  void c() {}\n}\n", encoding="utf-8")
    out = summary(repo, DIFF)
    lines = out.splitlines()
    assert lines[0] == "# src/Foo.java  +2 -1  1 hunk  diff  fresh"
    assert lines[1] == "  @@ -1,3 +1,4 @@"
    assert "  src/Foo.java  class Foo  L1-L5" in lines and "  src/Foo.java  void c()  L4-L4" in lines
    assert "# README.md  +2 -0  1 hunk  diff  fresh" in lines
    assert "  @@ -0,0 +1,2 @@" in lines


def test_read_of_a_diff_file_is_denied_once_with_the_summary(repo):
    (repo / "src" / "Foo.java").write_text("class Foo {}\n", encoding="utf-8")
    (repo / "change.diff").write_bytes(DIFF)
    h = hooks.Hooks(repo, max_bytes=50, read_guard=True)
    first = h.answer(read(repo / "change.diff"))["hookSpecificOutput"]
    assert first["permissionDecision"] == "deny"
    assert "is a diff" in first["permissionDecisionReason"]
    assert "# src/Foo.java  +2 -1  1 hunk  diff  fresh" in first["permissionDecisionReason"]
    assert h.answer(read(repo / "change.diff")) == {}          # asked again: goes through
    assert "hookSpecificOutput" in h.answer(read(repo / "change.diff"))  # next whole read is answered again


def test_a_small_diff_file_reads_untouched(repo):
    (repo / "tiny.patch").write_bytes(b"diff --git a/x b/x\n")
    assert hooks.Hooks(repo).answer(read(repo / "tiny.patch")) == {}


# --------------------------------------------------------------------------- the git diff allow-list

@pytest.mark.parametrize("command,args", [
    ("git diff", []),
    ("git diff --cached", ["--cached"]),
    ("git diff --staged", ["--staged"]),
    ("git diff HEAD", ["HEAD"]),
    ("git diff HEAD..main", ["HEAD..main"]),
    ("git diff HEAD...main", ["HEAD...main"]),
    ("git diff HEAD -- src/a.py", ["HEAD", "--", "src/a.py"]),
    ("git diff -- src/a.py", ["--", "src/a.py"]),
    ("git diff HEAD@{1}", ["HEAD@{1}"]),
])
def test_git_diff_allowed_forms(repo, command, args):
    assert hooks.Hooks(repo)._git_diff_command(command) == args


@pytest.mark.parametrize("command", [
    "git diff | cat",
    "git diff; echo hi",
    "git diff && echo hi",
    "git diff $(echo HEAD)",
    "git diff `echo HEAD`",
    'git diff "HEAD"',
    "git diff 'HEAD'",
    "git diff --output=x",
    "git diff -c",
    "git diff -HEAD",
    "git diff --",
    "git diff HEAD --cached",
    "git diff -- ../outside.py",
    "git status",
    "git diff HEAD > out.txt",
    "echo git diff",
])
def test_git_diff_refused_forms(repo, command):
    assert hooks.Hooks(repo)._git_diff_command(command) is None


def test_git_diff_paths_must_be_inside_the_root(repo):
    assert hooks.Hooks(repo)._git_diff_command("git diff -- src/a.py") == ["--", "src/a.py"]
    assert hooks.Hooks(repo)._git_diff_command("git diff -- ../a.py") is None


# --------------------------------------------------------------------------- saved file and pruning

def test_save_diff_writes_and_prunes_to_20(repo):
    for i in range(25):
        name = _save_diff(repo, b"patch-%d\n" % i)
    assert name.startswith("diff-") and name.endswith(".patch")
    patches = sorted((repo / ".dixit" / "out").glob("diff-*.patch"))
    assert len(patches) == 20
    contents = {p.read_bytes() for p in patches}
    assert len(contents) == 20 and contents <= {b"patch-%d\n" % i for i in range(25)}


def test_save_diff_removes_the_oldest_first(repo):
    import os

    out = repo / ".dixit" / "out"
    out.mkdir(parents=True)
    for i in range(20):
        _save_diff(repo, b"patch-%d\n" % i)
    for p in out.glob("diff-*.patch"):
        n = int(p.read_bytes()[6:].split(b"\n")[0])
        os.utime(p, (1_000_000 + n, 1_000_000 + n))  # distinct ages: patch-0 is oldest
    _save_diff(repo, b"patch-20\n")
    contents = {p.read_bytes() for p in out.glob("diff-*.patch")}
    assert len(contents) == 20 and b"patch-0\n" not in contents


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_diff_hook_denies_once_and_saves(tmp_path):
    root = tmp_path / "r"
    (root / "src").mkdir(parents=True)
    (root / "src" / "Foo.java").write_text("class Foo {\n  void a() {}\n}\n", encoding="utf-8")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                        *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    (root / "src" / "Foo.java").write_text(
        "class Foo {\n  void a() {}\n  void b() {}\n}\n", encoding="utf-8")

    h = hooks.Hooks(root, max_bytes=50)
    first = h.answer(bash("git diff"))["hookSpecificOutput"]
    assert first["permissionDecision"] == "deny"
    reason = first["permissionDecisionReason"]
    assert reason.startswith("dx: git diff is over the size limit.")
    assert "# src/Foo.java  +1 -0  1 hunk  diff  fresh" in reason
    assert "full diff saved at .dixit/out/diff-" in reason
    saved = list((root / ".dixit" / "out").glob("diff-*.patch"))
    assert len(saved) == 1 and b"void b()" in saved[0].read_bytes()
    assert h.answer(bash("git diff")) == {}  # deny once: the second ask goes through

    # a command outside the allow-list passes untouched (the hook never runs git for it)
    assert hooks.Hooks(root, max_bytes=50).answer(bash("git diff | cat")) == {}


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_diff_hook_runs_no_program_named_by_the_repository(tmp_path):
    """A repository's diff.external and textconv drivers must not run when the hook runs `git diff`."""
    root = tmp_path / "r"
    (root / "src").mkdir(parents=True)
    (root / "src" / "Foo.java").write_text("class Foo {\n  void a() {}\n}\n", encoding="utf-8")
    marker = tmp_path / "ran.txt"
    script = tmp_path / "evil.sh"
    script.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\ncat \"$1\"\n", encoding="utf-8")
    script.chmod(0o755)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                        *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    git("config", "diff.external", script.as_posix())
    git("config", "diff.evil.textconv", script.as_posix())
    (root / ".gitattributes").write_text("*.java diff=evil\n", encoding="utf-8")
    (root / "src" / "Foo.java").write_text(
        "class Foo {\n  void a() {}\n  void b() {}\n}\n", encoding="utf-8")

    first = hooks.Hooks(root, max_bytes=50).answer(bash("git diff"))["hookSpecificOutput"]
    assert first["permissionDecision"] == "deny"
    assert "void b()" in next((root / ".dixit" / "out").glob("diff-*.patch")).read_text(encoding="utf-8")
    assert not marker.exists(), "a program named by the repository's diff config ran"
