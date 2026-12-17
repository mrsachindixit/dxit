"""Python in the read hook, the edit check, changed, affected and digest."""

import io
import sys

import pytest

from dxit import hooks, worktree
from dxit.cli import main

CALC = "pkg/calc.py"
CALC_SRC = ("def add(a, b):\n    return a + b\n\n\nclass Calc:\n    def div(self, a, b):\n"
            "        return a / b\n")
TEST_CALC = "tests/test_calc.py"
TEST_SRC = "from pkg.calc import Calc\n\n\ndef test_div():\n    assert Calc().div(1, 0) == 0\n"
USES_CALC = "tests/test_report.py"
USES_SRC = "from pkg import calc\n\n\ndef test_report():\n    assert calc.add(1, 2) == 3\n"
LONG_PY = "".join(f"def f{i}():\n" + "    x = 1\n" * 8 + "\n" for i in range(60))

PYTEST_OUT = """============================= test session starts =============================
collected 3 items

tests/test_calc.py F.                                                    [ 66%]
tests/test_report.py .                                                   [100%]

================================== FAILURES ===================================
__________________________________ test_div ___________________________________

    def test_div():
>       assert Calc().div(1, 0) == 0

tests/test_calc.py:5:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

self = <pkg.calc.Calc object at 0x0000>, a = 1, b = 0

    def div(self, a, b):
>       return a / b
E       ZeroDivisionError: division by zero

pkg/calc.py:7: ZeroDivisionError
=========================== short test summary info ===========================
FAILED tests/test_calc.py::test_div - ZeroDivisionError: division by zero
========================= 1 failed, 2 passed in 0.05s =========================
"""

TRACEBACK = """Traceback (most recent call last):
  File "{root}/pkg/calc.py", line 7, in div
    return a / b
  File "/usr/lib/python3.12/runpy.py", line 88, in _run_code
ZeroDivisionError: division by zero
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git" / "info").mkdir(parents=True)
    for rel, text in ((CALC, CALC_SRC), ("pkg/__init__.py", ""), (TEST_CALC, TEST_SRC), (USES_CALC, USES_SRC),
                      ("pkg/long.py", LONG_PY), ("pkg/bad.py", "def broken(:\n    pass\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(worktree, "head_files", lambda r: {})
    return root.resolve()


def run(capsys, *argv):
    assert main(list(argv)) == 0
    return capsys.readouterr().out.splitlines()


# --------------------------------------------------------------------------- hooks

def test_a_whole_read_of_a_long_python_file_gets_its_outline(repo):
    out = hooks.Hooks(repo, limit=400, read_guard=True).answer(
        {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Read",
         "tool_input": {"file_path": str(repo / "pkg/long.py")}})["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert "pkg/long.py has 600 lines" in out["permissionDecisionReason"]
    assert "def f59()" in out["permissionDecisionReason"]


def test_a_python_edit_that_breaks_the_syntax_reaches_the_model(repo):
    out = hooks.Hooks(repo).answer({"hook_event_name": "PostToolUse", "tool_name": "Edit",
                                    "tool_input": {"file_path": str(repo / "pkg/bad.py")}})
    text = out["hookSpecificOutput"]["additionalContext"]
    assert text.startswith("dx: this edit left a syntax error") and "pkg/bad.py:1" in text


def test_a_python_edit_that_parses_is_silent(repo):
    assert hooks.Hooks(repo).answer({"hook_event_name": "PostToolUse", "tool_name": "Write",
                                     "tool_input": {"file_path": str(repo / CALC)}}) == {}


def test_python_grep_hits_get_their_member(repo):
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Grep", "cwd": str(repo),
               "tool_response": {"content": f"{CALC}:7:        return a / b\n"}}
    text = hooks.Hooks(repo, grep=True).answer(payload)["hookSpecificOutput"]["additionalContext"]
    assert text.splitlines()[1] == f"{CALC}:7  in def div(self, a, b)"


# --------------------------------------------------------------------------- changed and affected

def test_changed_maps_python_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda r: [(CALC, "0" * 40), ("notes.txt", None)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda r, rel, blob: [(7, 1)])
    assert run(capsys, "changed") == ["# changed  1 file(s)  syntax  fresh",
                                      f"{CALC}  class Calc  L5-L7", f"{CALC}  def div(self, a, b)  L6-L7"]


def test_affected_finds_python_tests_by_name_and_by_import(repo, capsys):
    out = run(capsys, "affected", CALC)
    assert out[0] == "# affected  1 changed file(s)  2 test(s)  convention  fresh"
    assert f"{TEST_CALC}  convention" in out
    assert f"{USES_CALC}  import-resolved" in out
    assert out[-1] == "not a proof that no other test is needed"


def test_a_changed_python_test_is_listed_itself(repo, capsys):
    assert f"{TEST_CALC}  changed" in run(capsys, "affected", TEST_CALC)


# --------------------------------------------------------------------------- digest

def digest(capsys, monkeypatch, *argv, stdin=""):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode("utf-8"))))
    return run(capsys, "digest", *argv)


def test_digest_reads_pytest_output(repo, capsys, monkeypatch):
    out = digest(capsys, monkeypatch, stdin=PYTEST_OUT)
    assert out[0] == "# digest  1 failing test(s)  2 repository frame(s)  syntax  fresh"
    assert "test: tests/test_calc.py::test_div" in out
    assert "message: ZeroDivisionError: division by zero" in out
    assert [l for l in out if l.startswith("frame: ")] == [
        f"frame: {TEST_CALC}:5  in def test_div()", f"frame: {CALC}:7  in def div(self, a, b)"]
    assert out[-1] == "counts: 1 failed, 2 passed"


def test_digest_reads_a_plain_traceback_and_skips_frames_outside_the_repository(repo, capsys, monkeypatch):
    out = digest(capsys, monkeypatch, stdin=TRACEBACK.format(root=repo.as_posix()))
    assert [l for l in out if l.startswith("frame: ")] == [f"frame: {CALC}:7  in def div(self, a, b)"]


def test_digest_reads_one_pytest_junit_xml_file(repo, capsys, monkeypatch, tmp_path):
    report = tmp_path / "junit.xml"
    report.write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="3" failures="1" errors="0" skipped="0">'
        '<testcase classname="tests.test_calc" name="test_div"><failure message="ZeroDivisionError: division by zero">'
        f'pkg/calc.py:7: ZeroDivisionError</failure></testcase></testsuite></testsuites>', encoding="utf-8")
    out = digest(capsys, monkeypatch, "--reports", str(report))
    assert "test: tests.test_calc.test_div" in out
    assert f"frame: {CALC}:7  in def div(self, a, b)" in out
    assert out[-1] == "counts: Tests run: 3, Failures: 1, Errors: 0, Skipped: 0"
