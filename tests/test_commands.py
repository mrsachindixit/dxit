import textwrap
from pathlib import Path

import pytest

import dxit.commands
from dxit.cli import main
from dxit.common import DxError, find_repo_root, open_java

FIXTURE = Path(__file__).parent / "fixtures" / "Sample.java"

HELLO = textwrap.dedent(
    """
    from dxit.common import DxError

    def register(sub):
        p = sub.add_parser("hello", help="throwaway")
        p.add_argument("--mode", default="ok")
        p.set_defaults(func=run)

    def run(args):
        if args.mode == "dx":
            raise DxError("nope")
        if args.mode == "boom":
            raise RuntimeError("boom")
        return "hi\\n"
    """
)


@pytest.fixture
def hello(tmp_path, monkeypatch):
    (tmp_path / "zz_hello.py").write_text(HELLO, encoding="utf-8")
    monkeypatch.setattr(dxit.commands, "__path__", [*dxit.commands.__path__, str(tmp_path)])
    yield
    import sys

    sys.modules.pop("dxit.commands.zz_hello", None)


def test_registered_command_dispatched(hello, capsys):
    assert main(["hello"]) == 0
    assert capsys.readouterr().out == "hi\n"


def test_registered_command_dx_error(hello, capsys):
    assert main(["hello", "--mode", "dx"]) == 1
    cap = capsys.readouterr()
    assert cap.err == "dx: nope\n"
    assert cap.out == ""


def test_registered_command_unexpected_error(hello, capsys):
    assert main(["hello", "--mode", "boom"]) == 1
    err = capsys.readouterr().err
    assert err == "dx: hello failed: RuntimeError: boom\n"
    assert "Traceback" not in err


def test_open_java_returns_five_values():
    file, shown, data, outline, origin = open_java(str(FIXTURE))
    assert file == FIXTURE
    assert shown.endswith("Sample.java")
    assert data == FIXTURE.read_bytes()
    assert outline.members
    assert origin in ("fresh", "cached")


def test_open_java_errors(tmp_path):
    expected = (r"^unsupported file type '\.txt' \(only \.java and \.py and \.ts and \.tsx and \.js "
                r"and \.jsx and \.mjs and \.cjs and \.go and \.rs and \.cs and \.kt and \.kts and \.md "
                r"and \.markdown\):")
    with pytest.raises(DxError, match=expected):
        open_java(str(tmp_path / "a.txt"))
    with pytest.raises(DxError, match=r"^file not found: "):
        open_java(str(tmp_path / "Missing.java"))


@pytest.fixture
def pkg(tmp_path, monkeypatch):
    """Point the dxit.commands package path at a temp folder that holds only the test's own
    modules; returns a writer(name, source). The real command modules are not loaded."""
    monkeypatch.setattr(dxit.commands, "__path__", [str(tmp_path)])
    names = []

    def write(name, source):
        (tmp_path / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
        names.append(name)

    yield write
    import sys

    for n in names:
        sys.modules.pop(f"dxit.commands.{n}", None)


def _reg(command):
    return f"""
    def register(sub):
        sub.add_parser("{command}").set_defaults(func=run)

    def run(args):
        return "{command}\\n"
    """


def _registry():
    import argparse

    sub = argparse.ArgumentParser().add_subparsers()
    return sub


def test_register_all_sorted_order(pkg):
    pkg("zz_b", _reg("bcmd"))
    pkg("zz_a", _reg("acmd"))
    sub = _registry()
    assert dxit.commands.register_all(sub) == []
    assert list(sub.choices) == ["acmd", "bcmd"]


def test_broken_module_is_skipped_and_silent(pkg, capsys):
    pkg("zz_broken", "raise ImportError('bad thing')\n")
    assert main(["outline", str(FIXTURE)]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    assert cap.out.startswith("# ")


def test_module_without_register(pkg):
    pkg("zz_none", "X = 1\n")
    sub = _registry()
    failures = dxit.commands.register_all(sub)
    assert [f[0] for f in failures] == ["zz_none"]
    assert "AttributeError" in failures[0][1]


def test_duplicate_command_second_module_fails(pkg):
    pkg("zz_one", _reg("dup"))
    pkg("zz_two", _reg("dup"))
    sub = _registry()
    failures = dxit.commands.register_all(sub)
    assert [f[0] for f in failures] == ["zz_two"]
    assert "dup" in failures[0][1]
    assert list(sub.choices) == ["dup"]


def test_register_that_fails_midway_leaves_nothing(pkg):
    pkg(
        "zz_half",
        """
        def register(sub):
            sub.add_parser("half")
            raise RuntimeError("x")
        """,
    )
    sub = _registry()
    assert len(dxit.commands.register_all(sub)) == 1
    assert "half" not in sub.choices


def test_register_two_commands_and_fail_on_the_second_removes_both(pkg):
    pkg(
        "zz_two_cmds",
        """
        def register(sub):
            sub.add_parser("first").set_defaults(func=run)
            sub.add_parser("second").set_defaults(func=run)
            raise RuntimeError("late failure")
        """,
    )
    pkg("zz_ok", _reg("fine"))
    sub = _registry()
    failures = dxit.commands.register_all(sub)
    assert [f[0] for f in failures] == ["zz_two_cmds"]
    assert list(sub.choices) == ["fine"]


def test_module_that_registers_outline_fails_and_outline_still_works(pkg, capsys):
    pkg("zz_outline", _reg("outline"))
    with pytest.raises(SystemExit):
        main(["--help"])
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert err.startswith("dx: command module zz_outline did not load: ")
    assert main(["outline", str(FIXTURE)]) == 0
    assert capsys.readouterr().out.startswith("# ")


def test_failure_message_with_newlines_is_one_line(pkg):
    pkg("zz_multi", "raise ImportError('line one\\nline two')\n")
    failures = dxit.commands.register_all(_registry())
    assert failures == [("zz_multi", "ImportError: line one line two")]


def test_failing_rollback_is_a_module_failure(pkg, monkeypatch):
    pkg(
        "zz_bad",
        """
        def register(sub):
            sub.add_parser("bad")
            raise RuntimeError("x")
        """,
    )

    def boom(sub, before):
        raise KeyError("rollback broke")

    monkeypatch.setattr(dxit.commands, "_rollback", boom)
    failures = dxit.commands.register_all(_registry())
    assert [f[0] for f in failures] == ["zz_bad"]
    assert "rollback" in failures[0][1]


def test_underscore_module_ignored(pkg):
    pkg("_helper", "raise RuntimeError('must not load')\n")
    assert dxit.commands.register_all(_registry()) == []


def test_failure_line_for_unknown_command_and_help(pkg, capsys):
    pkg("zz_broken", "raise ImportError('bad thing')\n")
    line = "dx: command module zz_broken did not load: ImportError: bad thing\n"
    assert main(["nosuchcommand"]) == 1  # an argument error: one line, exit code 1
    err = capsys.readouterr().err
    assert err.startswith(line)
    assert err.removeprefix(line).startswith("dx: argument command: invalid choice: 'nosuchcommand'")
    with pytest.raises(SystemExit) as ei:
        main(["--help"])
    assert ei.value.code == 0
    assert capsys.readouterr().err == line


def test_find_repo_root(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "a" / "b").mkdir(parents=True)
    (repo / "a" / "b" / "F.java").write_text("class F {}")
    outside = tmp_path / "outside"
    outside.mkdir()
    root = repo.resolve()
    assert find_repo_root(repo) == root
    assert find_repo_root(repo / "a" / "b") == root
    assert find_repo_root(repo / "a" / "b" / "F.java") == root
    assert find_repo_root(repo / "a" / "missing" / "G.java") == root
    assert find_repo_root(outside) is None


def test_agent_instructions_name_only_registered_commands():
    import argparse
    import re

    sub = argparse.ArgumentParser().add_subparsers()
    assert dxit.commands.register_all(sub) == []
    registered = set(sub.choices) | {"outline", "slice"}  # cli.py owns these two

    skill = (Path(__file__).parent.parent / "integrations" / "claude-code" / "skills" / "dx" / "SKILL.md").read_text(encoding="utf-8")
    assert set(re.findall(r"`dx ([a-z]+)", skill)) <= registered

    earlier = Path(__file__).parent.parent / "bench" / "EARLIER-agent-instructions.md"
    if not earlier.is_file():
        return
    doc = earlier.read_text(encoding="utf-8")
    block = doc.split("```")[1]
    named = set(re.findall(r"`dx ([a-z]+)", block))
    assert named - {"how"} <= registered  # the frozen block still names dx how, removed 2026-12-03
    # Left out of the block on purpose: dx def and dx refs refresh the index themselves, and
    # export, import and link are for the person who sets up the repositories, not for the agent
    # (the block is frozen for a benchmark; link came later).
    assert registered - named == {"index", "export", "import", "link", "mcp", "hooks", "setup", "digest", "affected", "changed",
                                   "stats", "map", "insights", "impact", "brief"}  # added after the frozen block
    # The second block, for linked repositories, names only registered commands too.
    second = doc.split("```")[3]
    assert second.startswith("\nWith linked repositories:") and len(second.strip().splitlines()) <= 4
    assert set(re.findall(r"`dx ([a-z]+)", second)) <= registered
