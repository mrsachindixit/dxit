import json
import os
import subprocess
from pathlib import Path

import pytest

from dxit.cli import main
from dxit.insights.data import build_facts
from dxit.insights.graph import choose_default_level, detect_clusters, import_cycles, select_graph_files
from dxit.insights.render import decode_embedded_facts, render_report
from dxit.pyindex import db_path as python_db_path
from dxit.symindex import db_path as java_db_path

NOW = "2026-01-01T00:00:00+00:00"


def git(repo, *args, env=None):
    full = {**os.environ, **(env or {})}
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=full,
                   check=True, capture_output=True)


def commit(repo, changes, date="2025-01-01"):
    for path, text in changes.items():
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "-A", "--", *changes)
    stamp = f"{date}T12:00:00+00:00"
    env = {
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
        "GIT_AUTHOR_NAME": "Local", "GIT_COMMITTER_NAME": "Local",
        "GIT_AUTHOR_EMAIL": "local@example.com", "GIT_COMMITTER_EMAIL": "local@example.com",
    }
    git(repo, "commit", "-q", "-m", f"change {date}", env=env)


def initialise(root):
    root.mkdir(parents=True)
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local")
    git(root, "config", "user.email", "local@example.com")


@pytest.fixture(scope="module")
def graph_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("insights-graph") / "mixed-repo"
    initialise(root)
    commit(root, {
        "j/a/A.java": "package j.a;\nimport j.b.B;\npublic class A { B value; }\n",
        "j/b/B.java": "package j.b;\nimport j.a.A;\npublic class B { A value; }\n",
        "j/c/C.java": "package j.c;\npublic class C { int value; }\n",
        "j/d/D.java": "package j.d;\npublic class D { }\n",
        "p/a/one.py": "from p.b.two import value\n\nresult = value\n",
        "p/b/two.py": "value = 2\n",
        "p/c/three.py": "value = 3\n",
        "p/d/four.py": "value = 4\n",
        "docs/README.md": "# Mixed fixture\n",
    })
    java = "package j.c;\npublic class C { int value; }\n"
    python = "value = 3\n"
    for day in range(1, 5):
        java += f"// shared {day}\n"
        python += f"# shared {day}\n"
        commit(root, {"j/c/C.java": java, "p/c/three.py": python}, f"2025-02-{day:02d}")
    return root


@pytest.fixture(scope="module")
def graph_facts(graph_repo):
    return build_facts(graph_repo, now=NOW, graph=True)


def embedded_facts(html):
    return decode_embedded_facts(html)


def test_level_boundaries_cap_ranking_and_real_sccs():
    levels = [{"depth": depth, "nodes": [None] * count}
              for depth, count in enumerate((2, 7, 8, 40, 41), 1)]
    assert choose_default_level(levels) == 4
    assert choose_default_level([{"depth": 1, "nodes": [None] * 2},
                                 {"depth": 2, "nodes": [None] * 8}]) == 2
    assert choose_default_level([{"depth": 1, "nodes": [None] * 2},
                                 {"depth": 2, "nodes": [None] * 41}]) == 1
    assert choose_default_level([]) is None

    records = [{"path": f"repo:f{index:03}.py", "lines": index % 11, "hotspot": index % 17}
               for index in range(405)]
    selected = select_graph_files(records)
    assert len(selected) == 400
    expected = sorted(records, key=lambda row: (-(row["lines"] + row["hotspot"]), row["path"]))[:400]
    assert selected == expected
    leaders = select_graph_files([
        {"path": "repo:z.py", "lines": 100, "hotspot": 0},
        {"path": "repo:a.py", "lines": 0, "hotspot": 150},
        {"path": "repo:b.py", "lines": 50, "hotspot": 100},
    ], 2)
    assert [row["path"] for row in leaders] == ["repo:a.py", "repo:b.py"]
    with pytest.raises(ValueError):
        select_graph_files(records, 0)

    edges = [{"source": "a", "target": "a"}, {"source": "a", "target": "b"},
             {"source": "b", "target": "c"}, {"source": "c", "target": "a"}]
    assert import_cycles({"a", "b", "c", "lonely"}, edges) == [["a", "b", "c"]]
    assert import_cycles({"a"}, [{"source": "a", "target": "a"}]) == []


def test_deterministic_clusters_keep_disconnected_components_apart():
    nodes = {"a", "b", "c", "d", "lonely"}
    edges = [{"source": "a", "target": "b"}, {"source": "c", "target": "d"}]
    first = detect_clusters(nodes, edges)
    assert first == detect_clusters(nodes, list(reversed(edges)))
    assert first["a"] == first["b"]
    assert first["c"] == first["d"]
    assert first["a"] != first["c"]
    assert first["lonely"] not in {first["a"], first["c"]}
    assert sorted(set(first.values())) == list(range(3))


@pytest.mark.slow
def test_mixed_graph_edges_default_level_cycle_overlay_and_full_totals(graph_repo, graph_facts):
    graph = graph_facts["graph"]
    assert graph["enabled"] is True
    assert graph["precision"] == "import-resolved"
    assert graph["unsupported_languages"] == ["markdown"]
    assert len(graph["files"]) == len(graph_facts["files"]["rows"]) == 9
    assert len(graph["edges"]) == 3
    assert {edge["precision"] for edge in graph["edges"]} == {"import-resolved"}
    assert graph["default_level"] == 2
    assert graph["cycles"] == [[f"{graph_repo.name}:j/a/A.java", f"{graph_repo.name}:j/b/B.java"]]
    assert len(graph["file_clusters"]) == 9
    assert sum(row["size"] for row in graph["clusters"]) == 9
    assert all(row["central_file"] and "main_folders" in row and "outgoing_edges" in row
               for row in graph["clusters"])
    assert len(graph["central_files"]) == 9
    assert {row["path"] for row in graph["central_files"]} == {
        f"{graph_repo.name}:{path}" for path in graph_facts["files"]["paths"]
    }
    assert [row["in_degree"] for row in graph["central_files"][:2]] == [1, 1]
    assert all(isinstance(row["pagerank"], float) for row in graph["central_files"])
    assert graph["surprising_connections"] == []
    assert graph_facts["reading_cost"]["coverage"]["files"] == 9
    assert java_db_path(graph_repo).is_file()
    assert python_db_path(graph_repo).is_file()
    assert {row["language"] for row in graph_facts["index"]["stores"]} == {"java", "python"}
    assert set(graph["indexes"]) == {"java", "python"}
    for language in ("java", "python"):
        assert graph["indexes"][language]["dependency_seconds"] >= 0
        assert any(f"Code graph {language} index" in note and "open + refresh" in note
                   for note in graph_facts["notes"])

    levels = {level["depth"]: level for level in graph["levels"]}
    assert len(levels[1]["nodes"]) == 3
    assert len(levels[2]["nodes"]) == 9
    assert len(levels[2]["edges"]) == 3
    assert sum(node["files"] for node in levels[2]["nodes"]) == graph_facts["totals"]["files"]
    assert sum(node["lines"] for node in levels[2]["nodes"]) == graph_facts["totals"]["lines"]
    assert sum(edge["files"] for edge in levels[2]["edges"]) == 3
    # A/B are a real cycle inside the top-level j folder, not a fake j -> j folder edge.
    assert levels[1]["edges"] == []
    top_java = next(node for node in levels[1]["nodes"] if node["path"].endswith(":j"))
    assert top_java["internal_edges"] == 2
    assert top_java["internal_cycle_edges"] == 2
    assert all(edge["source"] != edge["target"] for level in graph["levels"] for edge in level["edges"])

    hidden = [row for row in levels[2]["coupling"] if row["hidden"]]
    assert len(hidden) == 1
    overlay = hidden[0]
    node_paths = {node["id"]: node["path"] for node in levels[2]["nodes"]}
    assert {node_paths[overlay["a"]], node_paths[overlay["b"]]} == {
        f"{graph_repo.name}:j/c", f"{graph_repo.name}:p/c",
    }
    assert len(overlay["pairs"]) == 1
    evidence = graph_facts["coupling"][overlay["pairs"][0]]
    assert evidence["shared"] == 5
    assert {evidence["a"], evidence["b"]} == {
        f"{graph_repo.name}:j/c/C.java", f"{graph_repo.name}:p/c/three.py",
    }

    encoded = json.dumps(graph_facts)
    assert str(graph_repo) not in encoded
    assert graph_repo.as_posix() not in encoded
    html = render_report(graph_facts)
    assert str(graph_repo) not in html
    assert graph_repo.as_posix() not in html
    assert html.index('id="hotspots"') < html.index('id="code-graph"') < html.index('id="coupling"')
    assert 'data-guide-target="guide-code-graph"' in html
    assert "--serious:" in html
    assert "no imports at this level" in html
    assert 'Show all " + fmt(cycle.files.length) + " files' in html
    assert "slice(0, 12)" in html
    assert "innerHTML" not in html


@pytest.mark.slow
def test_default_report_contains_graph_and_no_graph_never_opens_writable_indexes(
    graph_repo, graph_facts, tmp_path, monkeypatch, capsys,
):
    target = tmp_path / "default.html"
    assert main(["insights", "report", str(graph_repo), "--out", str(target)]) == 0
    capsys.readouterr()
    document = embedded_facts(target.read_text(encoding="utf-8"))
    assert document["initial_view"] == "repository"
    assert document["selection"] == "one"
    assert document["requested_repositories"] == "auto"
    assert len(document["repositories"]) == 1
    assert document["repositories"][0]["graph"]["enabled"] is True
    assert document["repositories"][0]["graph"]["mode"] == "aggregated"
    assert document["repositories"][0]["graph"]["edges"] == []
    assert document["repositories"][0]["graph"]["levels"]

    full_target = tmp_path / "full.html"
    assert main(["insights", "report", str(graph_repo), "--full", "--out", str(full_target)]) == 0
    capsys.readouterr()
    full_doc = embedded_facts(full_target.read_text(encoding="utf-8"))
    assert full_doc["repositories"][0]["graph"]["mode"] == "full"
    assert len(full_doc["repositories"][0]["graph"]["edges"]) == 3
    assert len(full_doc["repositories"][0]["graph"]["files"]) == 9

    root = tmp_path / "without-graph"
    initialise(root)
    commit(root, {"A.java": "class A { }\n", "one.py": "value = 1\n"})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a writable index was opened")

    monkeypatch.setattr("dxit.symindex.open_index", forbidden)
    monkeypatch.setattr("dxit.pyindex.open_py_index", forbidden)
    # Direct/text facts default to no graph; the explicit CLI flag has the same no-write guarantee.
    direct = build_facts(root, now=NOW)
    assert direct["graph"]["enabled"] is False
    monkeypatch.chdir(root)
    assert main(["insights", "coupling"]) == 0
    capsys.readouterr()
    assert main(["insights", "knowledge"]) == 0
    capsys.readouterr()
    skipped = tmp_path / "skipped.html"
    assert main(["insights", "report", str(root), "--out", str(skipped), "--no-graph"]) == 0
    capsys.readouterr()
    report = embedded_facts(skipped.read_text(encoding="utf-8"))
    repository = report["repositories"][0]
    assert report["initial_view"] == "repository"
    assert repository["graph"]["enabled"] is False
    assert repository["graph"]["edges"] == []
    assert repository["graph"]["central_files"] == []
    assert repository["graph"]["surprising_connections"] == []
    assert any("--no-graph" in note and "neither writable" in note for note in repository["notes"])
    assert not java_db_path(root).exists()
    assert not python_db_path(root).exists()
    assert str(root) not in skipped.read_text(encoding="utf-8")
