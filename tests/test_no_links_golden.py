"""With no links and no imported files, every command prints exactly what it printed before the
repository network existed (task M, "Global constraints"): every command, stdout, stderr and exit
code compared byte for byte, on two small repositories whose `.git` is empty (git always fails there)
and, in a slow test, on a real git repository with history and a dirty file.

The expected texts in tests/fixtures/golden/ were written by this file's `render()` from the code as it
stood before the network was added (branch h6-xrepo at 1490803), except the runs of `dx link`, which did
not exist then (they are checked by hand: no links, nothing read). Two figures that cannot stay the same
are normalised: the seconds of a build (`built  1.23 s`, `elapsed 1.23 s`) and the size in bytes of the
file that `dx export` writes (it now writes format 2, which holds more). `dx commands` runs with an empty
PATH, so that the tools found on the machine do not enter the text. Regenerate only on purpose:
`DX_REGEN_GOLDEN=1 uv run pytest tests/test_no_links_golden.py -m "slow or not slow"`.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from dxit.cli import main

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = FIXTURES / "golden" / "no_links.txt"
GOLDEN_GIT = FIXTURES / "golden" / "no_links_git.txt"

SYMBOLS_RUNS = [
    ["index"],
    ["def", "area"],
    ["def", "Brush.paint"],
    ["def", "Shapes", "--fqn"],
    ["def", "area", "--repo", "all"],
    ["def", "nothing"],
    ["def", "area", "--repo", "nope"],
    ["refs", "area"],
    ["refs", "Color"],
    ["refs", "Color.paint"],
    ["refs", "max", "--limit", "1"],
    ["repos"],
    ["repos", "--uses", "lib"],
    ["import", "--list"],
    ["export"],
    ["outline", "src/org/demo/Util.java"],
    ["slice", "src/org/demo/Util.java", "abbreviate"],
    ["slice", "src/org/demo/Util.java", "Util.twice", "--doc"],
    ["where", "src/org/demo/Util.java", "twice"],
    ["at", "src/org/demo/Util.java", "5"],
    ["commands"],
    ["modules"],
    ["callers", "Util.twice"],
    ["implementers", "Shapes"],
    ["history", "src/org/demo/Util.java"],
    ["hotspots"],
    ["link", "--list"],
]

DEPS_RUNS = [
    ["deps", "src/com/a/App.java"],
    ["deps", "src/com/a/Helper.java"],
    ["deps", "src/com/a/App.java", "--json"],
    ["dependents", "src/com/b/Tool.java"],
    ["dependents", "src/com/b/Tool.java", "--depth", "2"],
    ["dependents", "src/com/b/Tool.java", "--depth", "2", "--json"],
    ["dependents", "src/com/c/Shape.java"],
    ["dependents", "src/com/b/Tool.java", "--depth", "2", "--limit", "1"],
    ["dependents", "Tool"],
    ["deps", "README.md"],
]


def _normalise(text: str) -> str:
    text = re.sub(r"built  \d+\.\d\d s", "built  <s>", text)
    text = re.sub(r"^elapsed \d+\.\d\d s", "elapsed <s>", text, flags=re.M)
    return re.sub(r"  \d+ bytes$", "  <n> bytes", text, flags=re.M)


def run_all(monkeypatch, capsys, runs, out: list[str], tag: str) -> None:
    for argv in runs:
        with monkeypatch.context() as m:
            if argv == ["commands"]:
                m.setenv("PATH", "")  # the tools found on this machine are not part of the text
            code = main(list(argv))
        cap = capsys.readouterr()
        out.append(f"$ dx {' '.join(argv)}  [{tag}]  exit {code}\n")
        out.append(_normalise(cap.out))
        if cap.err:
            out.append("stderr: " + cap.err)


def render(tmp_path: Path, monkeypatch, capsys) -> str:
    out: list[str] = []
    for fixture, runs in (("symbols", SYMBOLS_RUNS), ("deps", DEPS_RUNS)):
        root = tmp_path / fixture
        shutil.copytree(FIXTURES / fixture, root)
        (root / ".git").mkdir()
        (root / "README.md").write_text("x\n", encoding="utf-8")
        monkeypatch.chdir(root)
        run_all(monkeypatch, capsys, runs, out, fixture)
    return "".join(out)


GIT_RUNS = [
    ["index"],
    ["def", "abbreviate"],
    ["refs", "Color"],
    ["repos"],
    ["export"],
    ["export", "--out", "out.json"],
    ["history", "src/org/demo/Util.java"],
    ["history", "src/org/demo/Util.java", "--top", "1"],
    ["hotspots"],
    ["commands"],
    ["modules"],
    ["slice", "src/org/demo/Util.java", "twice"],
    ["deps", "src/org/demo/Util.java"],
    ["dependents", "src/org/demo/Shapes.java"],
    ["callers", "Util.twice"],
    ["link", "--list"],
]

GIT_ENV = {"GIT_AUTHOR_NAME": "Ada Test", "GIT_AUTHOR_EMAIL": "ada@example.invalid",
           "GIT_COMMITTER_NAME": "Ada Test", "GIT_COMMITTER_EMAIL": "ada@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def render_git(tmp_path: Path, monkeypatch, capsys) -> str:
    """The `symbols` fixture as a real git repository: two commits at fixed times, then a dirty file."""
    root = tmp_path / "gitrepo"
    shutil.copytree(FIXTURES / "symbols", root)
    env = {**os.environ, **GIT_ENV}

    def git(*args: str, when: str = "2026-01-01T00:00:00+00:00") -> None:
        subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args], cwd=root,
                       env={**env, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}, check=True,
                       capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "first")
    util = root / "src" / "org" / "demo" / "Util.java"
    util.write_text(util.read_text(encoding="utf-8") + "// second\n", encoding="utf-8", newline="\n")
    git("commit", "-q", "-am", "second", when="2026-02-01T00:00:00+00:00")
    util.write_text(util.read_text(encoding="utf-8") + "// dirty\n", encoding="utf-8", newline="\n")
    monkeypatch.chdir(root)
    out: list[str] = []
    run_all(monkeypatch, capsys, GIT_RUNS, out, "git")
    return "".join(out).replace(str(root), "<root>")


def test_every_command_is_in_the_golden_runs(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    names = set(re.search(r"\{([a-z,]+)\}", capsys.readouterr().out).group(1).split(","))
    ran = {argv[0] for argv in SYMBOLS_RUNS + DEPS_RUNS}
    names.discard("mcp")
    names.discard("hooks")
    names.discard("setup")
    names.discard("digest")
    names.discard("affected")
    names.discard("changed")
    names.discard("stats")  # added after the network (tests/test_stats.py checks the meter changes no output)
    names.discard("map")  # added after the network (tests/test_map.py)
    names.discard("insights")  # developer-only analytics (tests/test_insights.py)
    names.discard("impact")  # semantic/evolutionary change impact (tests/test_impact.py)
    names.discard("brief")  # compact change impact brief (tests/test_impact.py)
    assert len(names) == 19 and names == ran, sorted(names ^ ran)


def test_no_links_output_is_unchanged(tmp_path, monkeypatch, capsys):
    got = render(tmp_path, monkeypatch, capsys)
    if os.environ.get("DX_REGEN_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(got, encoding="utf-8", newline="\n")
    assert got == GOLDEN.read_text(encoding="utf-8")


@pytest.mark.slow
def test_no_links_output_is_unchanged_in_a_real_git_repository(tmp_path, monkeypatch, capsys):
    got = render_git(tmp_path, monkeypatch, capsys)
    if os.environ.get("DX_REGEN_GOLDEN") == "1":
        GOLDEN_GIT.write_text(got, encoding="utf-8", newline="\n")
    assert got == GOLDEN_GIT.read_text(encoding="utf-8")
