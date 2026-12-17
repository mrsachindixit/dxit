"""Deterministic, JSON-able analytics over file-level import graphs.

The helpers consume paths and edge dictionaries directly so the report builder can use them before
it converts paths to its compact index representation. No repository files or caches are read here.
"""

from __future__ import annotations

from collections import Counter, deque
from pathlib import PurePosixPath

from ..repomap import pagerank

_PRECISION_STRENGTH = {
    "inferred": 0,
    "name-match": 1,
    "import-resolved": 2,
    "exact": 3,
}


def _precision(edge: dict) -> str:
    value = edge.get("precision", "import-resolved")
    if value not in _PRECISION_STRENGTH:
        raise ValueError(f"unknown import edge precision: {value}")
    return value


def weakest_precision(precisions) -> str:
    """Return the weakest known label, defaulting an empty collection to import-resolved."""
    values = list(precisions)
    if not values:
        return "import-resolved"
    unknown = [value for value in values if value not in _PRECISION_STRENGTH]
    if unknown:
        raise ValueError(f"unknown import edge precision: {unknown[0]}")
    return min(values, key=_PRECISION_STRENGTH.__getitem__)


def central_files(nodes: set[str], edges: list[dict]) -> list[dict]:
    """Rank every node by PageRank, then unique in-degree, then lexical path.

    Edges with an endpoint outside ``nodes`` and self imports do not contribute. PageRank values are
    rounded to twelve decimal places to keep the public facts stable and JSON serializable.
    """
    directed = {
        (edge["source"], edge["target"])
        for edge in edges
        if edge["source"] in nodes and edge["target"] in nodes
        and edge["source"] != edge["target"]
    }
    ranks = pagerank(nodes, sorted(directed))
    incoming: dict[str, set[str]] = {node: set() for node in nodes}
    for source, target in directed:
        incoming[target].add(source)

    rows = [{
        "path": path,
        "pagerank": round(float(ranks[path]), 12),
        "in_degree": len(incoming[path]),
    } for path in nodes]
    rows.sort(key=lambda row: (-row["pagerank"], -row["in_degree"], row["path"]))
    return rows


def _folder_ancestors(path: str) -> set[str]:
    """Return all non-root parent folders of a repository-relative POSIX path."""
    parts = PurePosixPath(path).parts[:-1]
    ancestors = set()
    for depth in range(1, len(parts) + 1):
        folder = PurePosixPath(*parts[:depth]).as_posix()
        if folder not in {".", "/"}:
            ancestors.add(folder)
    return ancestors


def surprising_connections(
    paths: set[str], edges: list[dict], cluster_by_path: dict[str, int],
) -> list[dict]:
    """Return cross-cluster imports whose endpoint folders have no shared non-root ancestor.

    Rarity counts every directed connection between the two clusters, in either direction, including
    connections omitted from the result by the folder rule. The cluster pair itself is undirected.
    Results are ordered by that count, then source and target paths (and precision for exact ties).
    """
    present = []
    for edge in edges:
        source, target = edge["source"], edge["target"]
        if source not in paths or target not in paths:
            continue
        if source not in cluster_by_path or target not in cluster_by_path:
            continue
        source_cluster = cluster_by_path[source]
        target_cluster = cluster_by_path[target]
        if source_cluster == target_cluster:
            continue
        pair = (min(source_cluster, target_cluster), max(source_cluster, target_cluster))
        present.append((edge, pair))

    connections = Counter(pair for _edge, pair in present)
    rows = []
    for edge, pair in present:
        source, target = edge["source"], edge["target"]
        if _folder_ancestors(source) & _folder_ancestors(target):
            continue
        rows.append({
            "source": source,
            "target": target,
            "precision": _precision(edge),
            "cluster_connections": connections[pair],
        })
    rows.sort(key=lambda row: (
        row["cluster_connections"], row["source"], row["target"], row["precision"],
    ))
    return rows


def shortest_import_path(edges: list[dict], source: str, target: str) -> dict | None:
    """Find a shortest directed path, choosing lexical target order at every BFS branch.

    Parallel edges retain their strongest precision. The returned path precision is its weakest step;
    the explicitly handled empty path from a file to itself is exact.
    """
    if source == target:
        return {"source": source, "target": target, "steps": [], "precision": "exact"}

    outgoing: dict[str, dict[str, str]] = {}
    for edge in edges:
        start, end = edge["source"], edge["target"]
        precision = _precision(edge)
        choices = outgoing.setdefault(start, {})
        current = choices.get(end)
        if current is None or _PRECISION_STRENGTH[precision] > _PRECISION_STRENGTH[current]:
            choices[end] = precision

    parents: dict[str, tuple[str, str] | None] = {source: None}
    queue = deque([source])
    while queue:
        current = queue.popleft()
        for neighbour, precision in sorted(outgoing.get(current, {}).items()):
            if neighbour in parents:
                continue
            parents[neighbour] = (current, precision)
            if neighbour == target:
                steps = []
                cursor = target
                while cursor != source:
                    previous, step_precision = parents[cursor]
                    steps.append({
                        "source": previous,
                        "target": cursor,
                        "precision": step_precision,
                    })
                    cursor = previous
                steps.reverse()
                weakest = weakest_precision(step["precision"] for step in steps)
                return {
                    "source": source,
                    "target": target,
                    "steps": steps,
                    "precision": weakest,
                }
            queue.append(neighbour)
    return None
