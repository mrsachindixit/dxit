"""The local savings meter (dxit.stats) and `dx stats`."""

import io
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from dxit import hooks, mcpserver, stats
from dxit.cli import main

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = FIXTURES / "golden" / "no_links.txt"


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("DXIT_STATS", "1")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(FIXTURES / "deps", root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


def entries(root: Path) -> list[dict]:
    stats.flush()
    path = root / ".dixit" / "stats.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def out_of(capsys, *argv) -> str:
    assert main(list(argv)) == 0
    return capsys.readouterr().out


# --------------------------------------------------------------------------- stdout unchanged


@pytest.mark.parametrize("value", ["1", "0"])
def test_every_golden_command_prints_the_same_with_and_without_the_meter(tmp_path, monkeypatch, capsys, value):
    from tests.test_no_links_golden import render

    monkeypatch.setenv("DXIT_STATS", value)
    assert render(tmp_path, monkeypatch, capsys) == GOLDEN.read_text(encoding="utf-8")
    written = [p for p in tmp_path.rglob("stats.jsonl")]
    if value == "1":
        assert {p.parent.parent.name for p in written} == {"symbols", "deps"}
        assert len(entries(tmp_path / "symbols")) >= 15
    else:
        assert written == []


def test_dixit_stats_0_writes_nothing(repo, monkeypatch, capsys):
    monkeypatch.setenv("DXIT_STATS", "0")
    out_of(capsys, "outline", "src/com/a/App.java")
    out_of(capsys, "def", "Shape")
    assert not (repo / ".dixit" / "stats.jsonl").exists()


# --------------------------------------------------------------------------- what is recorded


def test_cli_answers_are_recorded_with_what_they_stand_in_for(repo, on, capsys):
    app = repo / "src/com/a/App.java"
    outline = out_of(capsys, "outline", "src/com/a/App.java")
    out_of(capsys, "def", "Shape")
    out_of(capsys, "at", "src/com/a/App.java:11")
    out_of(capsys, "export")
    got = entries(repo)
    assert [(e["surface"], e["command"]) for e in got] == [("cli", "outline"), ("cli", "def"), ("cli", "at"),
                                                            ("cli", "export")]
    assert set(got[0]) == {"time", "surface", "command", "answer_bytes", "stood_in_bytes", "ms"}
    assert got[0]["time"].endswith("Z") and got[0]["ms"] >= 0
    assert got[0]["answer_bytes"] == len(outline.encode("utf-8"))
    assert got[0]["stood_in_bytes"] == app.stat().st_size
    shapes = (repo / "src/com/b/Shape.java").stat().st_size + (repo / "src/com/c/Shape.java").stat().st_size
    assert got[1]["stood_in_bytes"] == shapes
    assert got[2]["stood_in_bytes"] == app.stat().st_size
    assert got[3]["stood_in_bytes"] == 0


def test_named_files_are_counted_once_and_capped(tmp_path):
    root = tmp_path
    for i in range(30):
        (root / f"F{i}.java").write_bytes(b"x" * 10)
    text = "# refs x\n" + "".join(f"F{i}.java:1  in -  x\nF{i}.java:2  in -  x\n" for i in range(30))
    text += "other:F1.java:3\n../F2.java  x\n"
    assert stats.stood_in("refs", text, root, root) == 10 * stats.MAX_FILES


def test_errors_and_the_meter_itself_are_not_recorded(repo, on, capsys):
    assert main(["outline", "nope.java"]) == 1
    out_of(capsys, "stats")
    assert entries(repo) == []


def test_mcp_tool_calls_are_recorded(repo, on):
    lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "outline", "arguments": {"file": "src/com/a/App.java"}}})]
    stdout = io.BytesIO()
    mcpserver.serve(io.BytesIO(("\n".join(lines) + "\n").encode()), stdout, tools="all")
    text = json.loads(stdout.getvalue())["result"]["content"][0]["text"]
    (e,) = entries(repo)
    assert (e["surface"], e["command"], e["answer_bytes"]) == ("mcp", "outline", len(text.encode()))
    assert e["stood_in_bytes"] == (repo / "src/com/a/App.java").stat().st_size


def test_a_denied_hook_read_is_recorded_with_the_file_size(repo, on):
    big = repo / "src" / "Long.java"
    big.write_text("public class Long {\n" + "  int x;\n" * 500 + "}\n", encoding="utf-8")
    h = hooks.Hooks(repo, limit=100, read_guard=True)
    answer = h.answer({"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Read",
                       "tool_input": {"file_path": str(big)}})
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert h.answer({"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Read",
                     "tool_input": {"file_path": str(big)}}) == {}
    (e,) = entries(repo)
    assert (e["surface"], e["command"], e["stood_in_bytes"]) == ("hook", "read", big.stat().st_size)
    reason = answer["hookSpecificOutput"]["permissionDecisionReason"]
    assert e["answer_bytes"] == len(reason.encode())


# --------------------------------------------------------------------------- never in the way


def test_an_unwritable_dixit_folder_changes_nothing(repo, on, monkeypatch, capsys):
    out_of(capsys, "outline", "src/com/a/App.java")
    expected = out_of(capsys, "outline", "src/com/a/App.java")  # from the cache
    real_open = os.open

    def deny(path, flags, *a, **kw):
        if os.fspath(path).endswith("stats.jsonl"):
            raise PermissionError(13, "Access is denied", os.fspath(path))
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", deny)
    assert main(["outline", "src/com/a/App.java"]) == 0
    cap = capsys.readouterr()
    assert (cap.out, cap.err) == (expected, "")


def test_a_dixit_folder_that_cannot_be_created_changes_nothing(repo, on, monkeypatch, capsys):
    expected = out_of(capsys, "where", "src/com/a/App.java", "shape")
    shutil.rmtree(repo / ".dixit")
    (repo / ".dixit").write_text("not a folder", encoding="utf-8")
    assert main(["where", "src/com/a/App.java", "shape"]) == 0
    cap = capsys.readouterr()
    assert (cap.out, cap.err) == (expected, "")


def test_a_stats_file_that_is_a_folder_is_left_alone(repo, on, capsys):
    (repo / ".dixit" / "stats.jsonl").mkdir(parents=True)
    out_of(capsys, "outline", "src/com/a/App.java")
    assert (repo / ".dixit" / "stats.jsonl").is_dir()


def test_outside_a_repository_nothing_is_written(tmp_path, on, monkeypatch, capsys):
    shutil.copy(FIXTURES / "Sample.java", tmp_path / "Sample.java")
    monkeypatch.chdir(tmp_path)
    out_of(capsys, "outline", "Sample.java")
    assert not (tmp_path / ".dixit").exists()


def test_the_file_is_rotated_at_its_cap(repo, on, monkeypatch, capsys):
    monkeypatch.setattr(stats, "MAX_BYTES", 300)
    for _ in range(6):
        out_of(capsys, "outline", "src/com/a/App.java")
    folder = repo / ".dixit"
    assert (folder / "stats.jsonl.1").exists()
    assert (folder / "stats.jsonl").stat().st_size <= 300 + 200
    assert not (folder / "stats.jsonl.2").exists()
    recorded, bad = stats.read_entries(repo)
    assert bad == 0 and 2 <= len(recorded) <= 6


def test_recording_adds_little_time(repo, on):
    text = "# x\n" + "src/com/a/App.java:1  in -  x\n" * 50
    started = time.perf_counter()
    for _ in range(50):
        stats.record("cli", "refs", text, time.perf_counter(), root=repo, cwd=repo)
    per_call = (time.perf_counter() - started) / 50
    assert per_call < 0.05, per_call  # generous: a loaded machine; measured 2 to 4 ms (one file append)
    started = time.perf_counter()
    for _ in range(50):
        stats.record("mcp", "refs", text, time.perf_counter(), root=repo, cwd=repo)
    per_call = (time.perf_counter() - started) / 50
    assert per_call < 0.005, per_call  # a resident process hands the write to a thread
    assert len(entries(repo)) == 100


# --------------------------------------------------------------------------- dx stats


def test_dx_stats_totals_per_command_and_surface(repo, on, capsys):
    folder = repo / ".dixit"
    folder.mkdir()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rows = [
        {"time": now, "surface": "cli", "command": "outline", "answer_bytes": 100, "stood_in_bytes": 4100, "ms": 10},
        {"time": now, "surface": "cli", "command": "outline", "answer_bytes": 100, "stood_in_bytes": 900, "ms": 30},
        {"time": now, "surface": "mcp", "command": "def", "answer_bytes": 50, "stood_in_bytes": 0, "ms": 5},
        {"time": "2020-01-01T00:00:00Z", "surface": "hook", "command": "read", "answer_bytes": 10,
         "stood_in_bytes": 410, "ms": 2},
    ]
    (folder / "stats.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "garbage\n{}\n",
                                        encoding="utf-8")
    out = out_of(capsys, "stats")
    lines = out.splitlines()
    assert lines[0] == "# stats  repo  4 answer(s), all recorded  detected  fresh"
    assert "note: 2 line(s) of .dixit/stats.jsonl are not entries and were left out" in lines
    assert ("outline  cli  2 call(s)  answer 200 B  stood-in 5,000 B  ~1,200 tokens not read  median 20 ms"
            in lines)
    assert "def  mcp  1 call(s)  answer 50 B  stood-in 0 B  ~0 tokens not read  median 5 ms" in lines
    assert "total  all  4 call(s)  answer 260 B  stood-in 5,410 B  ~1,300 tokens not read  median 8 ms" in lines
    assert any(line.startswith("tokens not read: an estimate") for line in lines)
    since = out_of(capsys, "stats", "--since", "7").splitlines()
    assert since[0].startswith("# stats  repo  3 answer(s), since ")
    assert not any(line.startswith("read  hook") for line in since)
    assert len((folder / "stats.jsonl").read_text(encoding="utf-8").splitlines()) == 6


def test_dx_stats_with_nothing_recorded(repo, capsys):
    out = out_of(capsys, "stats")
    assert out.splitlines()[0].endswith("  detected  fresh")
    assert "no answers recorded yet" in out


def test_dx_stats_since_must_be_1_or_more(repo, capsys):
    assert main(["stats", "--since", "0"]) == 1
    assert capsys.readouterr().err == "dx: --since must be 1 or more\n"


def test_python_paths_in_an_answer_count_as_stood_in():
    from dxit import stats

    assert stats._PATH.findall("src/pkg/mod.py  def f()\nsrc/A.java:3") == ["src/pkg/mod.py", "src/A.java"]
