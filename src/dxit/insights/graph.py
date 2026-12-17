"""Full-population code-import facts for the insights report.

The public schema is deliberately small and JSON-only. ``files`` contains at most 400 file nodes for
file-level drill-down. ``edges`` contains the *full* file-edge population; ``source`` and ``target``
are indexes into the enclosing facts' ``files.paths`` table, not paths. Every edge has precision
``import-resolved`` and a ``cycle`` flag derived from a real file-level strongly connected component.
``levels`` contains independent, full-population aggregations at every useful folder depth. Its node
ids are local integer indexes; node paths and the paths in ``cycles`` are always ``<repo>:<path>``.
Coupling overlays hold indexes into the enclosing full ``coupling`` list, never its top-N table.

Folder levels are cuts through the folder tree: at depth D a file belongs to its first D parent
folders, or to its deepest parent when it has fewer than D. Root files form the ``<repo>:.`` node.
Consequently every current measured file contributes lines, hotspot score and language totals exactly
once at every level, even when its file node is outside the drill-down cap. Self edges are retained
only as node ``internal_edges`` counts. They never become folder edges or folder cycles.
"""

from __future__ import annotations

import random
import time
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from .analytics import central_files, surprising_connections, weakest_precision

GRAPH_FILE_CAP = 400
GRAPH_ANALYTICS_CAP = 50
GRAPH_MIN_NODES = 8
GRAPH_MAX_NODES = 40
SUPPORTED_LANGUAGES = frozenset({"java", "python"})


def disabled_graph() -> dict:
    """An empty, JSON-able value used by text views and ``--no-graph`` reports."""
    return {
        "schema": 1,
        "enabled": False,
        "mode": "disabled",
        "precision": "import-resolved",
        "supported_languages": sorted(SUPPORTED_LANGUAGES),
        "unsupported_languages": [],
        "files": [],
        "edges": [],
        "levels": [],
        "default_level": None,
        "cycles": [],
        "clusters": [],
        "file_clusters": [],
        "central_files": [],
        "surprising_connections": [],
        "file_cap": {
            "limit": GRAPH_FILE_CAP, "total": 0, "included": 0, "capped": False,
            "ranking": "lines + hotspot score, descending; path breaks ties",
        },
        "indexes": {},
        "timings": {},
    }


def select_graph_files(records: list[dict], limit: int = GRAPH_FILE_CAP) -> list[dict]:
    """Select file drill-down nodes by lines + hotspot score, with a deterministic path tie-break."""
    if limit < 1:
        raise ValueError("graph file cap must be positive")
    return sorted(records, key=lambda row: (-(row["lines"] + row["hotspot"]), row["path"]))[:limit]


def choose_default_level(levels: list[dict]) -> int | None:
    """Deepest level with an inclusive 8--40 nodes, else the top level."""
    for level in reversed(levels):
        if GRAPH_MIN_NODES <= len(level["nodes"]) <= GRAPH_MAX_NODES:
            return level["depth"]
    return levels[0]["depth"] if levels else None


def import_cycles(nodes: set[str], edges: list[dict]) -> list[list[str]]:
    """Return deterministic, non-trivial SCCs using iterative Kosaraju traversal.

    Self imports are ignored and singleton components are not cycles. Returned component members and
    the component list itself are sorted, so the same graph always has the same representation.
    """
    outgoing: dict[str, list[str]] = {node: [] for node in nodes}
    incoming: dict[str, list[str]] = {node: [] for node in nodes}
    for edge in edges:
        source, target = edge["source"], edge["target"]
        if source == target:
            continue
        outgoing.setdefault(source, []).append(target)
        incoming.setdefault(target, []).append(source)
        outgoing.setdefault(target, [])
        incoming.setdefault(source, [])
    for adjacency in (outgoing, incoming):
        for node in adjacency:
            adjacency[node] = sorted(set(adjacency[node]))

    visited: set[str] = set()
    finished: list[str] = []
    for start in sorted(outgoing):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, offset = stack[-1]
            neighbours = outgoing[node]
            if offset < len(neighbours):
                neighbour = neighbours[offset]
                stack[-1] = (node, offset + 1)
                if neighbour not in visited:
                    visited.add(neighbour)
                    stack.append((neighbour, 0))
            else:
                finished.append(node)
                stack.pop()

    components: list[list[str]] = []
    assigned: set[str] = set()
    for start in reversed(finished):
        if start in assigned:
            continue
        assigned.add(start)
        component = []
        stack = [start]
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbour in reversed(incoming[node]):
                if neighbour not in assigned:
                    assigned.add(neighbour)
                    stack.append(neighbour)
        if len(component) > 1:
            components.append(sorted(component))
    return sorted(components, key=lambda component: (component[0], len(component), component))


def detect_clusters(nodes: set[str], edges: list[dict], *, seed: int = 0) -> dict[str, int]:
    """Deterministic weighted label propagation on the undirected file graph.

    A fixed random order breaks synchronous update patterns; equal-weight labels use lexical path
    order. Isolated files remain singleton clusters. Returned ids are dense and stable by the first
    path in each community.
    """
    adjacency: dict[str, Counter[str]] = {node: Counter() for node in nodes}
    for edge in edges:
        source, target = edge["source"], edge["target"]
        if source == target:
            continue
        weight = max(1, int(edge.get("files", 1)))
        adjacency.setdefault(source, Counter())[target] += weight
        adjacency.setdefault(target, Counter())[source] += weight
        adjacency.setdefault(target, Counter())
    labels = {node: node for node in nodes}
    randomizer = random.Random(seed)
    for _iteration in range(60):
        order = sorted(adjacency)
        randomizer.shuffle(order)
        changed = False
        for node in order:
            neighbours = adjacency[node]
            if not neighbours:
                continue
            scores: Counter[str] = Counter()
            for neighbour, weight in neighbours.items():
                scores[labels[neighbour]] += weight
            best = max(scores.values())
            selected = min(label for label, score in scores.items() if score == best)
            if selected != labels[node]:
                labels[node] = selected
                changed = True
        if not changed:
            break
    communities = sorted({label for label in labels.values()},
                         key=lambda label: min(path for path, value in labels.items() if value == label))
    ids = {label: index for index, label in enumerate(communities)}
    return {node: ids[labels[node]] for node in sorted(labels)}


def _index_info(stats, open_refresh_seconds: float, dependency_seconds: float) -> dict:
    return {
        "origin": stats.origin,
        "files": stats.files,
        "changed": stats.changed,
        "refresh_seconds": round(stats.seconds, 6),
        "open_refresh_seconds": round(open_refresh_seconds, 6),
        "dependency_seconds": round(dependency_seconds, 6),
        "note": stats.note,
    }


def _blank_index(root: Path, cls):
    """Construct an Index without its writable ``__init__`` (used only with an in-memory SQLite DB)."""
    index = cls.__new__(cls)
    index.root = Path(root)
    index._con = None
    index._built = False
    index._note = ""
    index._init_trust()
    index.db = index.root / ".dixit" / index._db_name()
    return index


def _stored_index_read_only(root: Path, cls, db: Path):
    """Open either symbol-index implementation read-only, including Python's versioned store."""
    import sqlite3

    from ..symindex import READ_ONLY_TIMEOUT

    try:
        if not db.is_file():
            return None
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                              timeout=READ_ONLY_TIMEOUT, isolation_level=None)
    except (OSError, ValueError, sqlite3.Error):
        return None
    index = _blank_index(root, cls)
    index._con = con
    index.untrusted = True
    try:
        if index._stored_version() != index._version():
            index.close()
            return None
    except sqlite3.Error:
        index.close()
        return None
    return index


def _index_refreshed_at(index) -> str | None:
    """Return the stored ``refreshed_at`` timestamp from an open index connection, or None."""
    con = getattr(index, "_con", None)
    if con is None:
        return None
    try:
        row = con.execute("SELECT value FROM meta WHERE key = 'refreshed_at'").fetchone()
    except Exception:
        return None
    return str(row[0]) if row and row[0] is not None else None


def open_read_only_graph_index(root: Path, language: str):
    """Return a current symbol index whose SQLite connection and every refresh write are in memory.

    An existing cache is opened ``mode=ro`` and copied to memory before refresh only when files
    changed; a current read-only cache is queried directly without copying. A missing or unusable
    cache starts as an empty in-memory index. No index, journal, outline, directory, or prune operation
    touches the repository. The caller owns and must close the returned index.
    """
    from ..pyindex import PyIndex, db_path as python_db_path
    from ..symindex import Index, RefreshStats, db_path as java_db_path

    if language == "java":
        cls, db = Index, java_db_path(root)
    elif language == "python":
        cls, db = PyIndex, python_db_path(root)
    else:
        raise ValueError(f"unsupported graph index language: {language}")
    started = time.perf_counter()
    index = _stored_index_read_only(root, cls, db)
    stored = index is not None
    pending = 0
    if index is None:
        index = _blank_index(root, cls)
        index._use_memory("read-only network repository: index was built only in memory")
        stats = index.refresh()
    else:
        pending = index.pending_changes()
        if pending == 0:
            index._note = "read-only network repository: stored index is current; read in memory without writing"
            try:
                size_bytes = db.stat().st_size
            except OSError:
                size_bytes = 0
            stats = RefreshStats(
                files=len(index.files()), definitions=0, partial=0, changed=0,
                origin="cached", seconds=time.perf_counter() - started, size_bytes=size_bytes,
                note=index._note,
            )
        else:
            index._use_memory_copy()
            index._note = "read-only network repository: stored index was copied and refreshed only in memory"
            stats = index.refresh()
    metadata = {
        "stored_cache": stored,
        "pending_changes": pending,
        "open_refresh_seconds": time.perf_counter() - started,
    }
    return index, stats, metadata


def _read_only_edges(root: Path, language: str, *, metrics_cache=None) -> tuple[set[tuple[str, str, str]], dict]:
    from ..filedeps import DepGraph
    from ..pyindex import PyGraph

    index, stats, metadata = open_read_only_graph_index(root, language)
    refreshed = time.perf_counter()
    try:
        found: set[tuple[str, str, str]] | None = None
        refreshed_at = _index_refreshed_at(index) if metadata["stored_cache"] and metadata["pending_changes"] == 0 else None
        if metrics_cache is not None and refreshed_at is not None and stats.changed == 0:
            found = metrics_cache.get_graph_edges(language, index._version(), refreshed_at, stats.files)
        if found is None:
            found = set()
            if language == "java":
                graph = DepGraph(index, root)
                graph.confine = True
                for fid in sorted(graph.ids.values(), key=lambda value: graph.paths[value]):
                    source = graph.paths[fid]
                    for target_id in graph.deps(fid).edges:
                        if target_id > 0 and target_id in graph.paths:
                            target = graph.paths[target_id]
                            if source != target:
                                found.add((source, target, language))
            else:
                graph = PyGraph(index)
                for source in sorted(graph.files):
                    for target in graph.deps(source).edges:
                        if source != target:
                            found.add((source, target, language))
            if metrics_cache is not None and refreshed_at is not None and stats.changed == 0:
                metrics_cache.put_graph_edges(language, index._version(), refreshed_at, stats.files, found)
        dependency_seconds = time.perf_counter() - refreshed
    finally:
        index.close()
    info = _index_info(stats, metadata["open_refresh_seconds"], dependency_seconds)
    info.update({
        "origin": "read-only cache + in-memory refresh" if metadata["stored_cache"]
                  else "built in memory (no readable cache)",
        "storage": "in-memory",
        "writable": False,
        "stored_cache": metadata["stored_cache"],
        "pending_changes": metadata["pending_changes"],
    })
    return found, info


def _java_edges_read_only(root: Path, *, metrics_cache=None) -> tuple[set[tuple[str, str, str]], dict]:
    return _read_only_edges(root, "java", metrics_cache=metrics_cache)


def _python_edges_read_only(root: Path, *, metrics_cache=None) -> tuple[set[tuple[str, str, str]], dict]:
    return _read_only_edges(root, "python", metrics_cache=metrics_cache)


def _java_edges(root: Path, *, metrics_cache=None) -> tuple[set[tuple[str, str, str]], dict]:
    """The exact writable index + refresh + DepGraph route used by ``dx deps``."""
    from ..filedeps import DepGraph
    from ..symindex import open_index

    started = time.perf_counter()
    with open_index(root) as index:
        stats = index.refresh()
        refreshed = time.perf_counter()
        refreshed_at = _index_refreshed_at(index) if not stats.note else None
        found: set[tuple[str, str, str]] | None = None
        if metrics_cache is not None and refreshed_at is not None and stats.changed == 0:
            found = metrics_cache.get_graph_edges("java", index._version(), refreshed_at, stats.files)
        if found is None:
            graph = DepGraph(index, root)
            found = set()
            # Enumerate every lazy answer while the writable index is still open.
            for fid in sorted(graph.ids.values(), key=lambda value: graph.paths[value]):
                source = graph.paths[fid]
                result = graph.deps(fid)
                for target_id in result.edges:
                    if target_id > 0 and target_id in graph.paths:
                        target = graph.paths[target_id]
                        if source != target:
                            found.add((source, target, "java"))
            if metrics_cache is not None and refreshed_at is not None:
                metrics_cache.put_graph_edges("java", index._version(), refreshed_at, stats.files, found)
        dependency_seconds = time.perf_counter() - refreshed
    return found, _index_info(stats, refreshed - started, dependency_seconds)


def _python_edges(root: Path, *, metrics_cache=None) -> tuple[set[tuple[str, str, str]], dict]:
    """The exact writable open_py_index + refresh + PyGraph route used by Python ``dx deps``."""
    from ..pyindex import PyGraph, open_py_index

    started = time.perf_counter()
    with open_py_index(root) as index:
        stats = index.refresh()
        refreshed = time.perf_counter()
        refreshed_at = _index_refreshed_at(index) if not stats.note else None
        found: set[tuple[str, str, str]] | None = None
        if metrics_cache is not None and refreshed_at is not None and stats.changed == 0:
            found = metrics_cache.get_graph_edges("python", index._version(), refreshed_at, stats.files)
        if found is None:
            graph = PyGraph(index)
            found = set()
            # PyGraph.deps is lazy too: enumerate every file before closing the index.
            for source in sorted(graph.files):
                result = graph.deps(source)
                for target in result.edges:
                    if source != target:
                        found.add((source, target, "python"))
            if metrics_cache is not None and refreshed_at is not None:
                metrics_cache.put_graph_edges("python", index._version(), refreshed_at, stats.files, found)
        dependency_seconds = time.perf_counter() - refreshed
    return found, _index_info(stats, refreshed - started, dependency_seconds)


def collect_graph_edges(
    root: Path, present: set[str], *, writable: bool = True, metrics_cache=None,
) -> tuple[set[tuple[str, str, str]], dict, list[str]]:
    """Collect resolved Java and Python import edges once, using ``metrics_cache`` when current."""
    raw: set[tuple[str, str, str]] = set()
    indexes: dict = {}
    notes: list[str] = []
    collectors = (("java", _java_edges if writable else _java_edges_read_only),
                  ("python", _python_edges if writable else _python_edges_read_only))
    for language, collector in collectors:
        if language not in present:
            continue
        found, info = collector(root, metrics_cache=metrics_cache)
        raw.update(found)
        indexes[language] = info
        if writable:
            notes.append(
                f"Code graph {language} index {info['origin']}: open + refresh "
                f"{info['open_refresh_seconds']:.3f} s; all lazy dependencies enumerated in "
                f"{info['dependency_seconds']:.3f} s."
            )
        else:
            notes.append(
                f"Code graph {language} index {info['origin']}: no repository cache files were written; "
                f"read + in-memory refresh {info['open_refresh_seconds']:.3f} s; all lazy dependencies "
                f"enumerated in {info['dependency_seconds']:.3f} s."
            )
        if info["note"]:
            notes.append(f"Code graph {language} index note: {info['note']}")
    return raw, indexes, notes


def _folder_at_depth(relative: str, depth: int) -> str:
    parts = PurePosixPath(relative).parent.parts
    if not parts:
        return "."
    return "/".join(parts[:min(depth, len(parts))])


def _language_rows(stats: dict[str, dict]) -> list[dict]:
    return [
        {"language": language, "files": stats[language]["files"], "lines": stats[language]["lines"]}
        for language in sorted(stats)
    ]


def _dominant_language(stats: dict[str, dict]) -> str:
    if not stats:
        return "other"
    return sorted(stats, key=lambda name: (-stats[name]["lines"], name))[0]


def _aggregate_levels(
    root: Path, records: list[dict], edges: list[dict], coupling: list[dict],
    repository_name: str | None = None,
    cluster_by_relative: dict[str, int] | None = None,
) -> list[dict]:
    """Aggregate the complete populations independently at every useful folder depth."""
    shown_name = repository_name or root.name
    max_depth = max((len(PurePosixPath(row["relative"]).parent.parts) for row in records), default=0)
    levels = []
    for depth in range(1, max(1, max_depth) + 1):
        assignment = {row["relative"]: _folder_at_depth(row["relative"], depth) for row in records}
        folders = sorted(set(assignment.values()), key=lambda path: (path != ".", path))
        ids = {folder: index for index, folder in enumerate(folders)}
        nodes = []
        for folder in folders:
            nodes.append({
                "id": ids[folder],
                "path": f"{shown_name}:{folder}",
                "name": "(root)" if folder == "." else folder.rsplit("/", 1)[-1],
                "kind": "folder",
                "folder_depth": 0 if folder == "." else len(folder.split("/")),
                "files": 0,
                "lines": 0,
                "hotspot": 0,
                "language": "other",
                "languages": [],
                "cluster": -1,
                "internal_edges": 0,
                "internal_cycle_edges": 0,
                "internal_precisions": [],
                "fan_in": 0,
                "fan_out": 0,
            })
        language_stats: dict[int, dict[str, dict]] = defaultdict(dict)
        cluster_stats: dict[int, Counter[int]] = defaultdict(Counter)
        for row in records:
            node_id = ids[assignment[row["relative"]]]
            node = nodes[node_id]
            node["files"] += 1
            node["lines"] += row["lines"]
            node["hotspot"] += row["hotspot"]
            stats = language_stats[node_id]
            language = stats.setdefault(row["language"], {"files": 0, "lines": 0})
            language["files"] += 1
            language["lines"] += row["lines"]
            if cluster_by_relative is not None:
                cid = cluster_by_relative.get(row["relative"], -1)
                if cid >= 0:
                    cluster_stats[node_id][cid] += max(1, row["lines"])
        for node in nodes:
            stats = language_stats[node["id"]]
            node["languages"] = _language_rows(stats)
            node["language"] = _dominant_language(stats)
            cstats = cluster_stats.get(node["id"])
            if cstats:
                node["cluster"] = min(cstats.items(), key=lambda item: (-item[1], item[0]))[0]

        aggregated: dict[tuple[int, int], dict] = {}
        for edge in edges:
            source = ids[assignment[edge["source"]]]
            target = ids[assignment[edge["target"]]]
            precision = edge.get("precision", "import-resolved")
            if source == target:
                nodes[source]["internal_edges"] += 1
                nodes[source]["internal_cycle_edges"] += int(edge["cycle"])
                nodes[source]["internal_precisions"].append(precision)
                continue
            key = (source, target)
            current = aggregated.setdefault(key, {"files": 0, "cycle_files": 0, "precisions": []})
            current["files"] += 1
            current["cycle_files"] += int(edge["cycle"])
            current["precisions"].append(precision)
        level_edges = []
        for source, target in sorted(aggregated, key=lambda pair: (nodes[pair[0]]["path"], nodes[pair[1]]["path"])):
            current = aggregated[(source, target)]
            level_edges.append({
                "source": source,
                "target": target,
                "files": current["files"],
                "cycle": current["cycle_files"] > 0,
                "cycle_files": current["cycle_files"],
                "precision": weakest_precision(current["precisions"]),
            })
            nodes[source]["fan_out"] += current["files"]
            nodes[target]["fan_in"] += current["files"]
        import_pairs = {(edge["source"], edge["target"]) for edge in level_edges}

        overlay: dict[tuple[int, int], dict] = {}
        prefix = shown_name + ":"
        for pair_index, pair in enumerate(coupling):
            a_relative = pair["a"][len(prefix):] if pair["a"].startswith(prefix) else pair["a"]
            b_relative = pair["b"][len(prefix):] if pair["b"].startswith(prefix) else pair["b"]
            if a_relative not in assignment or b_relative not in assignment:
                continue
            a = ids[assignment[a_relative]]
            b = ids[assignment[b_relative]]
            key = (min(a, b), max(a, b))
            current = overlay.setdefault(key, {"pairs": [], "shared": 0, "degree": 0})
            current["pairs"].append(pair_index)
            current["shared"] += pair["shared"]
            current["degree"] = max(current["degree"], pair["degree"])
        coupling_rows = []
        for (a, b), current in sorted(overlay.items(), key=lambda item: (nodes[item[0][0]]["path"], nodes[item[0][1]]["path"])):
            hidden = a != b and (a, b) not in import_pairs and (b, a) not in import_pairs
            coupling_rows.append({
                "a": a,
                "b": b,
                "pairs": current["pairs"],
                "pair_count": len(current["pairs"]),
                "shared": current["shared"],
                "degree": round(current["degree"], 4),
                "hidden": hidden,
            })
        for node in nodes:
            node["internal_precision"] = weakest_precision(node.pop("internal_precisions"))
        levels.append({"depth": depth, "nodes": nodes, "edges": level_edges, "coupling": coupling_rows})
    return levels


def build_graph(
    root: Path,
    metrics: dict[str, dict],
    public_rows: list[dict],
    coupling: list[dict],
    file_facts: dict,
    *,
    writable: bool = True,
    repository_name: str | None = None,
    metrics_cache=None,
    precomputed: tuple[set[tuple[str, str, str]], dict, list[str]] | None = None,
) -> tuple[dict, list[str]]:
    """Build the graph and its human-readable timing/limit notes for one report."""
    started = time.perf_counter()
    public_by_path = {row["path"]: row for row in public_rows}
    path_indexes = {path: index for index, path in enumerate(file_facts["paths"])}
    records = []
    for relative in sorted(metrics):
        base = metrics[relative]
        public = public_by_path[base["path"]]
        records.append({
            "relative": relative,
            "path": base["path"],
            "path_index": path_indexes[relative],
            "language": base["language"],
            "lines": public["lines"],
            "hotspot": public["hotspot"],
        })
    by_relative = {row["relative"]: row for row in records}
    present = {row["language"] for row in records}
    if precomputed is not None:
        raw, indexes, pre_notes = precomputed
        notes = list(pre_notes)
    else:
        raw, indexes, notes = collect_graph_edges(root, present, writable=writable, metrics_cache=metrics_cache)

    # Ignore any stale/index-only endpoint rather than inventing a node outside current measurements.
    internal = [{
        "source": source,
        "target": target,
        "language": language,
        "precision": "import-resolved",
        "cycle": False,
    } for source, target, language in sorted(raw) if source in by_relative and target in by_relative]
    components = import_cycles(set(by_relative), internal)
    component_of = {
        path: component_index
        for component_index, component in enumerate(components)
        for path in component
    }
    for edge in internal:
        source_cycle = component_of.get(edge["source"])
        edge["cycle"] = source_cycle is not None and source_cycle == component_of.get(edge["target"])

    central_relative = central_files(set(by_relative), internal)
    central_position = {row["path"]: index for index, row in enumerate(central_relative)}
    cluster_by_relative = detect_clusters(set(by_relative), internal)
    cluster_members: dict[int, list[dict]] = defaultdict(list)
    for row in records:
        cluster_members[cluster_by_relative[row["relative"]]].append(row)
    outgoing: Counter[int] = Counter()
    for edge in internal:
        source_cluster = cluster_by_relative[edge["source"]]
        if source_cluster != cluster_by_relative[edge["target"]]:
            outgoing[source_cluster] += 1
    clusters = []
    for cluster_id in sorted(cluster_members):
        members = cluster_members[cluster_id]
        folders = Counter(PurePosixPath(row["relative"]).parent.as_posix() for row in members)
        central = min(members, key=lambda row: central_position[row["relative"]])
        clusters.append({
            "id": cluster_id,
            "size": len(members),
            "main_folders": [folder for folder, _count in sorted(
                folders.items(), key=lambda item: (-item[1], item[0]))[:3]],
            "central_file": central["path"],
            "outgoing_edges": outgoing[cluster_id],
        })
    clusters.sort(key=lambda row: (-row["size"], row["outgoing_edges"], row["id"]))
    file_clusters = [[row["path_index"], cluster_by_relative[row["relative"]]] for row in records]
    central = [{
        "path": by_relative[row["path"]]["path"],
        "pagerank": row["pagerank"],
        "in_degree": row["in_degree"],
    } for row in central_relative[:GRAPH_ANALYTICS_CAP]]
    surprising = [{
        "source": by_relative[row["source"]]["path"],
        "target": by_relative[row["target"]]["path"],
        "precision": row["precision"],
        "cluster_connections": row["cluster_connections"],
        "source_cluster": cluster_by_relative[row["source"]],
        "target_cluster": cluster_by_relative[row["target"]],
    } for row in surprising_connections(set(by_relative), internal, cluster_by_relative)]

    aggregation_started = time.perf_counter()
    levels = _aggregate_levels(root, records, internal, coupling, repository_name,
                               cluster_by_relative=cluster_by_relative)
    aggregation_seconds = time.perf_counter() - aggregation_started
    selected = select_graph_files(records)
    file_nodes = [{
        key: row[key] for key in ("path", "path_index", "language", "lines", "hotspot")
    } for row in selected]
    edge_rows = [{
        "source": by_relative[edge["source"]]["path_index"],
        "target": by_relative[edge["target"]]["path_index"],
        "language": edge["language"],
        "precision": edge.get("precision", "import-resolved"),
        "cycle": edge["cycle"],
    } for edge in internal]
    capped = len(selected) < len(records)
    unsupported = sorted(present - SUPPORTED_LANGUAGES)
    if capped:
        notes.append(
            f"Code graph file drill-down capped at {GRAPH_FILE_CAP} of {len(records)} files, ranked by "
            "lines + hotspot score with path ties; folder totals and edges still use the full population."
        )
    if unsupported:
        notes.append("Code graph has no resolved import support for present language(s): " + ", ".join(unsupported) + ".")
    if len(central_relative) > GRAPH_ANALYTICS_CAP or len(clusters) > GRAPH_ANALYTICS_CAP:
        notes.append(
            f"Graph analytics lists are capped at {GRAPH_ANALYTICS_CAP} central files and "
            f"{GRAPH_ANALYTICS_CAP} clusters (largest, then fewest outgoing edges); centrality and cluster "
            "colours were computed over the full file graph."
        )
    notes.append(
        f"Code graph aggregation: {len(records)} files, {len(edge_rows)} import edges and {len(levels)} "
        f"folder levels in {aggregation_seconds:.3f} s."
    )
    graph = {
        "schema": 1,
        "enabled": True,
        "mode": "full",
        "precision": "import-resolved",
        "supported_languages": sorted(SUPPORTED_LANGUAGES),
        "unsupported_languages": unsupported,
        "files": file_nodes,
        "edges": edge_rows,
        "levels": levels,
        "default_level": choose_default_level(levels),
        "cycles": [[f"{repository_name or root.name}:{path}" for path in component]
                   for component in components],
        "clusters": clusters[:GRAPH_ANALYTICS_CAP],
        "file_clusters": file_clusters,
        "central_files": central,
        "surprising_connections": surprising,
        "file_cap": {
            "limit": GRAPH_FILE_CAP,
            "total": len(records),
            "included": len(selected),
            "capped": capped,
            "ranking": "lines + hotspot score, descending; path breaks ties",
        },
        "indexes": indexes,
        "timings": {
            "aggregation_seconds": round(aggregation_seconds, 6),
            "total_seconds": round(time.perf_counter() - started, 6),
        },
    }
    return graph, notes
