import json

import pytest

from dxit.insights import analytics
from dxit.insights.analytics import central_files, shortest_import_path, surprising_connections, weakest_precision


def test_central_files_uses_pagerank_and_returns_json_numbers():
    nodes = {"b.py", "a.py", "used.py"}
    edges = [
        {"source": "b.py", "target": "used.py"},
        {"source": "a.py", "target": "used.py"},
    ]

    rows = central_files(nodes, edges)

    assert [row["path"] for row in rows] == ["used.py", "a.py", "b.py"]
    assert rows == central_files(nodes, list(reversed(edges)))
    assert all(set(row) == {"path", "pagerank", "in_degree"} for row in rows)
    assert all(type(row["pagerank"]) is float and type(row["in_degree"]) is int for row in rows)
    json.dumps(rows, allow_nan=False)
    assert central_files(set(), []) == []


def test_central_files_breaks_rank_ties_by_in_degree_then_path(monkeypatch):
    monkeypatch.setattr(analytics, "pagerank", lambda nodes, edges: {node: 0.25 for node in nodes})
    nodes = {"a", "b", "c", "d"}
    edges = [
        {"source": "c", "target": "a"},
        {"source": "d", "target": "a"},
        {"source": "c", "target": "b"},
        # Duplicate and external edges do not inflate degree.
        {"source": "c", "target": "a"},
        {"source": "outside", "target": "a"},
    ]

    rows = central_files(nodes, edges)

    assert [row["path"] for row in rows] == ["a", "b", "c", "d"]
    assert [row["in_degree"] for row in rows] == [2, 1, 0, 0]


def test_surprising_connections_allows_root_only_overlap_and_excludes_shared_parent():
    paths = {
        "Root.java",
        "left/A.java",
        "right/B.java",
        "shared/left/C.java",
        "shared/right/D.java",
    }
    clusters = {
        "Root.java": 0,
        "left/A.java": 0,
        "right/B.java": 1,
        "shared/left/C.java": 0,
        "shared/right/D.java": 1,
    }
    edges = [
        {"source": "left/A.java", "target": "right/B.java", "precision": "name-match"},
        {"source": "Root.java", "target": "right/B.java"},
        # This has the same cluster pair and affects rarity, but shares the non-root folder shared/.
        {"source": "shared/left/C.java", "target": "shared/right/D.java"},
        # Same-cluster edges are neither connections nor candidates.
        {"source": "left/A.java", "target": "shared/left/C.java"},
    ]

    assert surprising_connections(paths, edges, clusters) == [
        {
            "source": "Root.java",
            "target": "right/B.java",
            "precision": "import-resolved",
            "cluster_connections": 3,
        },
        {
            "source": "left/A.java",
            "target": "right/B.java",
            "precision": "name-match",
            "cluster_connections": 3,
        },
    ]


def test_surprising_connections_ranks_undirected_cluster_pairs_by_rarity_then_paths():
    paths = {"a/A.py", "b/B.py", "c/C.py", "d/D.py"}
    clusters = {"a/A.py": 0, "b/B.py": 1, "c/C.py": 2, "d/D.py": 3}
    edges = [
        {"source": "a/A.py", "target": "b/B.py", "precision": "exact"},
        {"source": "b/B.py", "target": "a/A.py", "precision": "inferred"},
        {"source": "c/C.py", "target": "d/D.py", "precision": "name-match"},
    ]

    rows = surprising_connections(paths, list(reversed(edges)), clusters)

    assert [(row["source"], row["target"], row["cluster_connections"]) for row in rows] == [
        ("c/C.py", "d/D.py", 1),
        ("a/A.py", "b/B.py", 2),
        ("b/B.py", "a/A.py", 2),
    ]


def test_shortest_import_path_is_directed_and_lexical_with_weakest_precision():
    edges = [
        {"source": "start", "target": "z", "precision": "exact"},
        {"source": "z", "target": "goal", "precision": "exact"},
        {"source": "start", "target": "a", "precision": "exact"},
        {"source": "a", "target": "goal", "precision": "inferred"},
    ]
    expected = {
        "source": "start",
        "target": "goal",
        "steps": [
            {"source": "start", "target": "a", "precision": "exact"},
            {"source": "a", "target": "goal", "precision": "inferred"},
        ],
        "precision": "inferred",
    }

    assert shortest_import_path(edges, "start", "goal") == expected
    assert shortest_import_path(list(reversed(edges)), "start", "goal") == expected
    assert shortest_import_path(edges, "goal", "start") is None
    assert shortest_import_path([{"source": "a", "target": "b"}], "a", "missing") is None


def test_shortest_import_path_prefers_fewer_steps_and_strongest_parallel_edge():
    edges = [
        {"source": "a", "target": "b", "precision": "exact"},
        {"source": "b", "target": "c", "precision": "exact"},
        {"source": "a", "target": "c", "precision": "name-match"},
        {"source": "a", "target": "c", "precision": "import-resolved"},
    ]

    assert shortest_import_path(edges, "a", "c") == {
        "source": "a",
        "target": "c",
        "steps": [{"source": "a", "target": "c", "precision": "import-resolved"}],
        "precision": "import-resolved",
    }


@pytest.mark.parametrize(("precisions", "expected"), [
    (("exact", "exact"), "exact"),
    (("exact", "import-resolved"), "import-resolved"),
    (("import-resolved", "name-match"), "name-match"),
    (("exact", "inferred"), "inferred"),
])
def test_shortest_import_path_precision_is_the_weakest_step(precisions, expected):
    edges = [
        {"source": "a", "target": "b", "precision": precisions[0]},
        {"source": "b", "target": "c", "precision": precisions[1]},
    ]
    result = shortest_import_path(edges, "a", "c")
    assert result is not None
    assert result["precision"] == expected


def test_weakest_precision_handles_empty_mixed_and_unknown_labels():
    assert weakest_precision([]) == "import-resolved"
    assert weakest_precision(["exact", "name-match", "import-resolved"]) == "name-match"
    with pytest.raises(ValueError, match="unknown import edge precision"):
        weakest_precision(["exact", "made-up"])


def test_shortest_import_path_from_a_file_to_itself_is_empty_and_exact():
    assert shortest_import_path([], "same.py", "same.py") == {
        "source": "same.py",
        "target": "same.py",
        "steps": [],
        "precision": "exact",
    }
