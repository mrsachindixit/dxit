"""Pure behavioural aggregates for the insights report.

The helpers consume only the public, JSON-able facts arrays. They do not read repositories, retain
raw author names, or change the global anonymous labels assigned while the facts were built.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations


def _repository_path(repository: str, path: str) -> str:
    prefix = repository + ":"
    return path if path.startswith(prefix) else prefix + path


def collaboration_network(
    facts_by_name: dict[str, dict], order: list[str], evidence_cap: int = 40,
    node_cap: int | None = None, edge_cap: int | None = None,
) -> dict:
    """Return contributor nodes and shared-file edges across the selected repositories.

    Node commit counts are summed across repositories. An undirected edge is present for every
    author pair that changed at least one same repository-qualified path; repeated changes to that
    path do not increase its weight. Nodes and edges are deterministically ranked, and every edge's
    lexical evidence list is capped independently.
    """
    if evidence_cap < 0:
        raise ValueError("evidence cap must not be negative")
    if node_cap is not None and node_cap < 1 or edge_cap is not None and edge_cap < 1:
        raise ValueError("display caps must be positive")

    commits: Counter[str] = Counter()
    file_authors: dict[str, set[str]] = defaultdict(set)
    for repository in order:
        facts = facts_by_name[repository]
        activity = facts["activity"]
        for row in activity["contributors"]:
            commits[row["author"]] += row["commits"]

        files = facts["files"]
        authors = files["authors"]
        paths = files["paths"]
        for event in activity["events"]:
            author = authors[event[1]]
            for path_index, _changed in event[2]:
                path = _repository_path(repository, paths[path_index])
                file_authors[path].add(author)

    shared_files: dict[tuple[str, str], set[str]] = defaultdict(set)
    for path, authors in file_authors.items():
        for a, b in combinations(sorted(authors), 2):
            shared_files[(a, b)].add(path)

    nodes = [{"author": author, "commits": count} for author, count in commits.items()]
    nodes.sort(key=lambda row: (-row["commits"], row["author"]))
    edges = []
    for (a, b), paths in shared_files.items():
        evidence = sorted(paths)
        edges.append({
            "a": a,
            "b": b,
            "weight": len(evidence),
            "evidence": evidence[:evidence_cap],
            "evidence_omitted": len(evidence) - min(len(evidence), evidence_cap),
        })
    edges.sort(key=lambda row: (-row["weight"], row["a"], row["b"], row["evidence"][0] if row["evidence"] else ""))
    result = {"nodes": nodes, "edges": edges}
    if node_cap is not None or edge_cap is not None:
        total_nodes, total_edges = len(nodes), len(edges)
        selected = nodes[:node_cap]
        allowed = {row["author"] for row in selected}
        eligible = [edge for edge in edges if edge["a"] in allowed and edge["b"] in allowed]
        shown = eligible[:edge_cap]
        result = {
            "nodes": selected,
            "edges": shown,
            "limits": {
                "total_nodes": total_nodes,
                "total_edges": total_edges,
                "eligible_edges": len(eligible),
                "included_nodes": len(selected),
                "included_edges": len(shown),
                "node_cap": node_cap,
                "edge_cap": edge_cap,
            },
        }
    return result


def coupling_sums(coupling: list[dict]) -> list[dict]:
    """Aggregate qualifying coupling pairs by file, without reapplying pair thresholds."""
    partners: dict[str, set[str]] = defaultdict(set)
    shared_commits: Counter[str] = Counter()
    for row in coupling:
        a, b, shared = row["a"], row["b"], row["shared"]
        partners[a].add(b)
        partners[b].add(a)
        shared_commits[a] += shared
        shared_commits[b] += shared

    rows = [{
        "path": path,
        "partners": len(partners[path]),
        "shared_commits": shared_commits[path],
    } for path in partners]
    rows.sort(key=lambda row: (-row["partners"], -row["shared_commits"], row["path"]))
    return rows
