"""Tests for digest, affected and changed: exact output on realistic Maven, Gradle and JUnit text."""

import io
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dxit import worktree
from dxit.cli import main
from dxit.common import DxError

FIXTURES = Path(__file__).parent / "fixtures" / "outcomes"
WIDGET = "src/main/java/com/acme/Widget.java"
WIDGET_TEST = "src/test/java/com/acme/WidgetTest.java"
WIDGET_SRC = 'package com.acme;\npublic class Widget {\n  void run() {}\n  String check() {\n    return "bad";\n  }\n}\n'
TEST_SRC = "package com.acme;\npublic class WidgetTest {\n  void testWidget() { new Widget().check(); }\n}\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    for rel, text in ((WIDGET, WIDGET_SRC), (WIDGET_TEST, TEST_SRC),
                      ("src/main/java/com/other/Widget.java", "package com.other;\nclass Widget {}\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree, "head_files", lambda r: {})
    return root


def digest(capsys, monkeypatch, *argv, stdin=""):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode("utf-8"))))
    assert main(["digest", *argv]) == 0
    return capsys.readouterr().out.splitlines()


FRAMES = [f"frame: {WIDGET}:4  in String check()", f"frame: {WIDGET_TEST}:3  in void testWidget()"]


@pytest.mark.parametrize("name,counts", [
    ("maven-surefire3.txt", "counts: Tests run: 2, Failures: 1, Errors: 0, Skipped: 0"),
    ("maven-surefire2.txt", "counts: Tests run: 2, Failures: 1, Errors: 0, Skipped: 0"),
    ("junit-console.txt", "counts: found: 2, successful: 1, failed: 1"),
])
def test_digest_one_failure_its_frames_and_counts(repo, capsys, monkeypatch, name, counts):
    out = digest(capsys, monkeypatch, stdin=(FIXTURES / name).read_text(encoding="utf-8"))
    assert out[0] == "# digest  1 failing test(s)  2 repository frame(s)  syntax  fresh"
    assert [l for l in out if l.startswith("test: ")] == ["test: com.acme.WidgetTest.testWidget"]
    assert [l for l in out if l.startswith("frame: ")] == FRAMES  # com.other.Widget and org.junit frames are not ours
    assert any(l.startswith("message: ") and "expected" in l for l in out)
    assert out[-1] == counts


def test_digest_gradle(repo, capsys, monkeypatch):
    out = digest(capsys, monkeypatch, stdin=(FIXTURES / "gradle.txt").read_text(encoding="utf-8"))
    assert out[0] == "# digest  1 failing test(s)  0 repository frame(s)  syntax  fresh"
    assert [l for l in out if l.startswith("test: ")] == ["test: WidgetTest.testWidget"]
    assert out[-1] == "counts: Tests run: 2, Failures: 1"


def test_digest_reports_and_file(repo, capsys, monkeypatch, tmp_path):
    reports = tmp_path / "out" / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    shutil.copy(FIXTURES / "surefire.xml", reports / "TEST-com.acme.WidgetTest.xml")
    out = digest(capsys, monkeypatch, "--reports", str(tmp_path / "out"))
    assert out[0] == "# digest  1 failing test(s)  2 repository frame(s)  syntax  fresh"
    assert out[1] == "test: com.acme.WidgetTest.testWidget"
    assert out[-1] == "counts: Tests run: 2, Failures: 1, Errors: 0, Skipped: 0"
    out = digest(capsys, monkeypatch, "--file", str(FIXTURES / "maven-surefire3.txt"))
    assert out[0] == "# digest  1 failing test(s)  2 repository frame(s)  syntax  fresh"


def test_digest_without_input_says_so_and_scans_nothing(repo, capsys, monkeypatch):
    (repo / "target" / "surefire-reports").mkdir(parents=True)
    shutil.copy(FIXTURES / "surefire.xml", repo / "target" / "surefire-reports" / "TEST-x.xml")
    out = digest(capsys, monkeypatch)
    assert out[0] == "# digest  no input  syntax  fresh" and len(out) == 2


def test_digest_over_mcp_has_no_input_and_invents_nothing(repo):
    from dxit import mcpserver

    text, is_error = mcpserver.call_tool("digest", {}, mcpserver.CORE_TOOL_NAMES)
    assert not is_error and text.startswith("# digest  no input")


def test_digest_unrecognized_text_shows_the_last_40_lines(repo, capsys, monkeypatch):
    out = digest(capsys, monkeypatch, stdin="\n".join(f"noise-{i}" for i in range(45)))
    assert out[0] == "# digest  unrecognized output  syntax  fresh"
    assert out[1] == "noise-5" and out[-2] == "noise-44" and out[-1].startswith("note: ")


def test_digest_bad_reports_folder_is_a_dx_error(repo, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert main(["digest", "--reports", str(tmp_path / "missing")]) == 1
    assert capsys.readouterr().err.startswith("dx: ")


def affected(capsys, *argv):
    assert main(["affected", *argv]) == 0
    return capsys.readouterr().out.splitlines()


def test_affected_names_the_test_by_convention(repo, capsys):
    out = affected(capsys, WIDGET)
    assert out[0] == "# affected  1 changed file(s)  1 test(s)  convention  fresh"
    assert f"{WIDGET_TEST}  convention" in out
    assert out[-1] == "not a proof that no other test is needed"


def test_affected_reports_uncovered_changed_lines_and_never_says_exact(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [(WIDGET, "0" * 40)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(3, 2)])  # lines 3 and 4
    out = affected(capsys, "--coverage", str(FIXTURES / "jacoco.xml"))
    assert f"coverage: {WIDGET}: 1 of 2 changed code lines covered; not covered by any test: L4" in out
    assert not any(l.endswith("  exact") for l in out)


def test_affected_says_when_dependents_are_missing(repo, capsys, monkeypatch):
    import dxit.symindex

    def broken(root):
        raise RuntimeError("index unreadable")

    monkeypatch.setattr(dxit.symindex, "open_index", broken)
    out = affected(capsys, WIDGET)
    assert f"note: dependents of {WIDGET} unavailable (RuntimeError); only names were matched" in out


def test_affected_refuses_a_file_outside_the_repository(repo, capsys, tmp_path):
    outside = tmp_path / "Elsewhere.java"
    outside.write_text("class Elsewhere {}\n", encoding="utf-8")
    assert main(["affected", str(outside)]) == 1
    assert capsys.readouterr().err.startswith("dx: not inside this repository")


def test_changed_maps_changed_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [(WIDGET, "0" * 40), ("notes.txt", None)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(5, 1)])
    assert main(["changed"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["# changed  1 file(s)  syntax  fresh",
                   f"{WIDGET}  public class Widget  L2-L7", f"{WIDGET}  String check()  L4-L6"]


# --------------------------------------------------------------------------- real git (slow)

def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.mark.slow
def test_worktree_finds_changes_without_git_diff(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not found")
    root = tmp_path / "w"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    (root / "A.java").write_text("class A {\n  int a() { return 1; }\n}\n", encoding="utf-8")
    (root / "B.java").write_text("class B {}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    (root / "A.java").write_text("class A {\n  int a() { return 2; }\n}\n", encoding="utf-8")
    (root / "B.java").write_bytes(b"class B {}\r\n")  # line endings only: not a change
    (root / "C.java").write_text("class C {}\n", encoding="utf-8")
    files = worktree.changed_files(root)
    assert [rel for rel, _ in files] == ["A.java", "C.java"]
    blobs = dict(files)
    assert worktree.changed_ranges(root, "A.java", blobs["A.java"]) == [(2, 1)]
    assert worktree.changed_ranges(root, "C.java", None) == [(1, 2)]
