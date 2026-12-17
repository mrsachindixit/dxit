import json
from copy import deepcopy

from dxit.insights.behaviour import collaboration_network, coupling_sums


def public_facts(paths, authors, contributors, events):
    return {
        "files": {"paths": paths, "authors": authors},
        "activity": {
            "contributors": [
                {"author": author, "commits": commits, "lines_changed": 0}
                for author, commits in contributors
            ],
            "events": events,
        },
    }


def collaboration_facts():
    return {
        "alpha": public_facts(
            ["src/shared.py", "src/a.py", "src/b.py"],
            ["Alice", "Bob", "Carol"],
            [("Alice", 2), ("Bob", 1), ("Carol", 1)],
            [
                [0, 0, [[0, 4], [1, 2]], "2026-01-01T00:00:00+00:00"],
                [0, 0, [[1, 1]], "2026-01-02T00:00:00+00:00"],
                [0, 1, [[0, 3], [2, 2]], "2026-01-03T00:00:00+00:00"],
                [0, 2, [[1, 1], [2, 1]], "2026-01-04T00:00:00+00:00"],
            ],
        ),
        "beta": public_facts(
            ["src/shared.py", "src/dave.py"],
            ["Alice", "Bob", "Dave"],
            [("Alice", 1), ("Bob", 2), ("Dave", 1)],
            [
                [0, 0, [[0, 2]], "2026-01-01T00:00:00+00:00"],
                [0, 1, [[0, 1]], "2026-01-02T00:00:00+00:00"],
                [0, 1, [[0, 1]], "2026-01-03T00:00:00+00:00"],
                [0, 2, [[1, 5]], "2026-01-04T00:00:00+00:00"],
            ],
        ),
    }


def test_collaboration_edges_count_same_relative_path_separately_across_repositories():
    network = collaboration_network(collaboration_facts(), ["alpha", "beta"], evidence_cap=1)

    assert network == {
        "nodes": [
            {"author": "Alice", "commits": 3},
            {"author": "Bob", "commits": 3},
            {"author": "Carol", "commits": 1},
            {"author": "Dave", "commits": 1},
        ],
        "edges": [
            {
                "a": "Alice", "b": "Bob", "weight": 2,
                "evidence": ["alpha:src/shared.py"], "evidence_omitted": 1,
            },
            {
                "a": "Alice", "b": "Carol", "weight": 1,
                "evidence": ["alpha:src/a.py"], "evidence_omitted": 0,
            },
            {
                "a": "Bob", "b": "Carol", "weight": 1,
                "evidence": ["alpha:src/b.py"], "evidence_omitted": 0,
            },
        ],
    }
    # Bob's repeated beta commits still contribute only one distinct shared file.
    assert network["edges"][0]["weight"] == 2


def test_collaboration_display_caps_keep_full_counts_and_strongest_edges():
    network = collaboration_network(collaboration_facts(), ["alpha", "beta"], node_cap=3, edge_cap=2)

    assert network["nodes"] == [
        {"author": "Alice", "commits": 3},
        {"author": "Bob", "commits": 3},
        {"author": "Carol", "commits": 1},
    ]
    assert [(row["a"], row["b"], row["weight"]) for row in network["edges"]] == [
        ("Alice", "Bob", 2), ("Alice", "Carol", 1),
    ]
    assert network["limits"] == {
        "total_nodes": 4, "total_edges": 3, "eligible_edges": 3,
        "included_nodes": 3, "included_edges": 2, "node_cap": 3, "edge_cap": 2,
    }


def test_collaboration_preserves_global_anonymous_author_labels():
    facts = {
        "one": public_facts(
            ["same.py"], ["dev 2", "dev 1"], [("dev 2", 4), ("dev 1", 1)],
            [
                [0, 0, [[0, 1]], "2026-01-01T00:00:00+00:00"],
                [0, 1, [[0, 1]], "2026-01-02T00:00:00+00:00"],
            ],
        ),
        "two": public_facts(
            ["same.py"], ["dev 1", "dev 2"], [("dev 1", 7), ("dev 2", 1)],
            [
                [0, 0, [[0, 1]], "2026-01-01T00:00:00+00:00"],
                [0, 1, [[0, 1]], "2026-01-02T00:00:00+00:00"],
            ],
        ),
    }

    network = collaboration_network(facts, ["one", "two"])

    assert network["nodes"] == [
        {"author": "dev 1", "commits": 8},
        {"author": "dev 2", "commits": 5},
    ]
    assert [(edge["a"], edge["b"], edge["weight"]) for edge in network["edges"]] == [
        ("dev 1", "dev 2", 2),
    ]
    assert "Alice" not in json.dumps(network) and "Bob" not in json.dumps(network)


def test_collaboration_output_is_deterministic():
    facts = collaboration_facts()
    rearranged = deepcopy(facts)
    for repository in rearranged.values():
        repository["activity"]["events"].reverse()
        repository["activity"]["contributors"].reverse()

    expected = collaboration_network(facts, ["alpha", "beta"], evidence_cap=1)
    actual = collaboration_network(rearranged, ["beta", "alpha"], evidence_cap=1)

    assert actual == expected
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def test_coupling_sums_distinct_partners_shared_commits_and_ranking():
    coupling = [
        {"a": "repo:a.py", "b": "repo:b.py", "shared": 5, "degree": 0.8},
        {"a": "repo:a.py", "b": "repo:c.py", "shared": 7, "degree": 0.7},
        {"a": "repo:b.py", "b": "repo:c.py", "shared": 2, "degree": 0.6},
        {"a": "repo:a.py", "b": "repo:b.py", "shared": 3, "degree": 0.5},
        {"a": "repo:d.py", "b": "repo:e.py", "shared": 20, "degree": 1.0},
    ]

    expected = [
        {"path": "repo:a.py", "partners": 2, "shared_commits": 15},
        {"path": "repo:b.py", "partners": 2, "shared_commits": 10},
        {"path": "repo:c.py", "partners": 2, "shared_commits": 9},
        {"path": "repo:d.py", "partners": 1, "shared_commits": 20},
        {"path": "repo:e.py", "partners": 1, "shared_commits": 20},
    ]
    assert coupling_sums(coupling) == expected
    assert coupling_sums(list(reversed(coupling))) == expected
    assert coupling_sums([]) == []
