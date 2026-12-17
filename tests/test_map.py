"""dx map: PageRank over the dependency graph, public signatures, cut to a token budget."""

import shutil
from pathlib import Path

import pytest

from dxit import mcpserver
from dxit.cli import main
from dxit.repomap import fit, pagerank

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(FIXTURES / "deps", root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def star(tmp_path, monkeypatch):
    """Base.java is used by A, B, C and Api; C also uses B, A also uses Api."""
    root = tmp_path / "star"
    pkg = root / "src" / "p"
    pkg.mkdir(parents=True)
    (root / ".git").mkdir()
    (pkg / "Base.java").write_text(
        "package p;\n\npublic class Base {\n  public int size() { return 0; }\n  private int hidden;\n"
        "  int packageOnly() { return 1; }\n  public static final String NAME = \"b\";\n}\n", encoding="utf-8")
    (pkg / "Api.java").write_text(
        "package p;\n\npublic interface Api {\n  Base base();\n  private void secret() {}\n}\n", encoding="utf-8")
    (pkg / "A.java").write_text("package p;\n\nclass A { Base b; Api api; }\n", encoding="utf-8")
    (pkg / "B.java").write_text("package p;\n\npublic class B { Base b; }\n", encoding="utf-8")
    (pkg / "C.java").write_text("package p;\n\npublic class C { Base b; B other; }\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def out_of(capsys, *argv) -> str:
    assert main(list(argv)) == 0, capsys.readouterr().err
    return capsys.readouterr().out


# --------------------------------------------------------------------------- PageRank


def test_pagerank_matches_a_hand_calculation():
    # A -> B, A -> C, B -> C, C -> A with damping 0.85, solved by hand:
    #   b = 0.05 + 0.425 a;  c = 0.05 + 0.425 a + 0.85 b;  a = 0.05 + 0.85 c
    #   => a = 0.128625 / 0.3316875 = 0.387787, b = 0.214810, c = 0.397398
    rank = pagerank("ABC", [("A", "B"), ("A", "C"), ("B", "C"), ("C", "A")])
    assert rank["A"] == pytest.approx(0.128625 / 0.3316875, abs=1e-9)
    assert rank["B"] == pytest.approx(0.05 + 0.425 * rank["A"], abs=1e-9)
    assert rank["C"] == pytest.approx(0.0925 + 0.78625 * rank["A"], abs=1e-9)
    assert (round(rank["A"], 4), round(rank["B"], 4), round(rank["C"], 4)) == (0.3878, 0.2148, 0.3974)
    assert sum(rank.values()) == pytest.approx(1.0)


def test_pagerank_spreads_a_dangling_node_evenly():
    # A -> B, B has no out-edge: a = 0.075 + 0.425 b, a + b = 1  =>  a = 0.5 / 1.425
    rank = pagerank(["A", "B"], [("A", "B")])
    assert rank["A"] == pytest.approx(0.5 / 1.425, abs=1e-9)
    assert rank["B"] == pytest.approx(1 - 0.5 / 1.425, abs=1e-9)


def test_pagerank_of_nothing_and_of_self_loops():
    assert pagerank([], []) == {}
    assert pagerank(["A"], [("A", "A")]) == {"A": pytest.approx(1.0)}


# --------------------------------------------------------------------------- the budget


def test_fit_never_goes_over_and_keeps_rank_order():
    blocks = [[f"F{i}.java  rank 0.1", *[f"  member {j}" for j in range(5)]] for i in range(10)]
    for chars in range(60, 800, 7):
        got = fit(lambda shown: f"# map  {shown} of 10", blocks, chars)
        if got is None:
            continue
        lines, shown = got
        assert sum(len(line) + 1 for line in lines) <= chars
        files = [line for line in lines if line.startswith("F")]
        assert files == [f"F{i}.java  rank 0.1" for i in range(shown)]


def test_map_stays_under_budget_and_is_deterministic(repo, capsys):
    for budget in (50, 60, 80, 100, 150, 300, 1000):
        first = out_of(capsys, "map", "--budget", str(budget))
        assert len(first) <= budget * 4, (budget, len(first))
        assert out_of(capsys, "map", "--budget", str(budget)).splitlines()[1:] == first.splitlines()[1:]
        assert first.splitlines()[0].startswith("# map  repo  ")
        assert "  import-resolved  " in first.splitlines()[0]
    again = out_of(capsys, "map", "--budget", "300")
    assert out_of(capsys, "map", "--budget", "300") == again


def test_map_ranks_the_most_used_file_first_and_lists_public_signatures(star, capsys):
    out = out_of(capsys, "map")
    lines = out.splitlines()
    assert lines[0] == "# map  star  5 of 5 file(s)  budget 1000 tokens  import-resolved  " + lines[0].split(
        "import-resolved  ")[1]
    assert lines[1].startswith("src/p/Base.java  rank ") and lines[1].endswith("  4 dependent(s)")
    base = lines[2:lines.index(next(line for line in lines[2:] if not line.startswith(" ")))]
    assert base == ["  public class Base  L3-L8", "    public int size()  L4",
                    "    public static final String NAME  L7"]
    api = lines[lines.index(next(line for line in lines if line.startswith("src/p/Api.java"))) + 1:][:3]
    assert api[:2] == ["  public interface Api  L3-L6", "    Base base()  L4"]
    assert "secret" not in out and "hidden" not in out and "packageOnly" not in out


def test_map_path_narrows_the_list_not_the_ranking(repo, capsys):
    out = out_of(capsys, "map", "src/com/b")
    files = [line.split("  ")[0] for line in out.splitlines()[1:] if not line.startswith(" ")]
    assert files and all(f.startswith("src/com/b/") for f in files)
    assert "  under src/com/b  " in out.splitlines()[0]


def test_map_cut_says_what_was_left_out(repo, capsys):
    out = out_of(capsys, "map", "--budget", "60")
    assert out.splitlines()[-1].startswith("note: ") and out.splitlines()[-1].endswith("left out; raise --budget")


def test_map_budget_below_the_minimum_is_an_error(repo, capsys):
    assert main(["map", "--budget", "10"]) == 1
    assert capsys.readouterr().err == "dx: --budget must be 50 or more\n"


# --------------------------------------------------------------------------- MCP


def test_map_is_offered_with_tools_all_only():
    assert "map" in mcpserver.ALL_TOOL_NAMES
    assert "map" not in mcpserver.CORE_TOOL_NAMES
    assert "map" in mcpserver.instructions_text(mcpserver.ALL_TOOL_NAMES)
    schema = {t["name"]: t for t in mcpserver.tool_list(mcpserver.ALL_TOOL_NAMES)}["map"]["inputSchema"]
    assert set(schema["properties"]) == {"path", "budget"} and schema["required"] == []


def test_map_as_an_mcp_tool_answers_like_the_cli(repo, capsys):
    out_of(capsys, "index")
    cli = out_of(capsys, "map", "--budget", "200")
    text, is_error = mcpserver.call_tool("map", {"budget": 200}, mcpserver.ALL_TOOL_NAMES)
    assert (text, is_error) == (cli, False)
