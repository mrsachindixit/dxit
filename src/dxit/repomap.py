"""The repository map behind `dx map`: files ranked by PageRank over the dependency graph, each with its
top-level types and public members (signatures and line ranges), cut to a token budget.

Ranking: a file that many files depend on, or that important files depend on, ranks high. The graph is
the one `dx deps` and `dx dependents` answer from (dxit.filedeps): an edge A -> B when A uses a type
that B defines. Rank flows along the edges, from the user to the used file.

Other languages: `LANGUAGES` maps a file suffix to the function that lists a file's map lines. A new
language adds its entry there and its edges to `edges()` (today the edges come from the Java symbol
index only).
"""

from __future__ import annotations

import re
from pathlib import Path

DAMPING = 0.85
CHARS_PER_TOKEN = 4

_PUBLIC = re.compile(r"(?:^|\s)public\s")
_PRIVATE = re.compile(r"(?:^|\s)private\s")
TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation"})


def pagerank(nodes, edges, damping: float = DAMPING, tol: float = 1e-12, max_iter: int = 200) -> dict:
    """PageRank of `nodes` over directed `edges` (pairs (from, to)). A node without outgoing edges
    gives its rank to every node alike. The ranks sum to 1. Deterministic for the same input."""
    nodes = sorted(set(nodes))
    n = len(nodes)
    if not n:
        return {}
    targets: dict = {v: set() for v in nodes}
    for a, b in edges:
        if a != b and a in targets and b in targets:
            targets[a].add(b)
    out = {v: sorted(targets[v]) for v in nodes}
    rank = {v: 1.0 / n for v in nodes}
    for _ in range(max_iter):
        dangling = sum(rank[v] for v in nodes if not out[v])
        new = {v: (1.0 - damping) / n + damping * dangling / n for v in nodes}
        for v in nodes:
            if out[v]:
                share = damping * rank[v] / len(out[v])
                for w in out[v]:
                    new[w] += share
        delta = sum(abs(new[v] - rank[v]) for v in nodes)
        rank = new
        if delta < tol:
            break
    return rank


def _type_kinds_by_name(outline) -> dict[str, str]:
    """Dotted type name (as a member's `parent`) -> kind."""
    kinds = {}
    for m in outline.members:
        if m.kind in TYPE_KINDS:
            kinds[f"{m.parent}.{m.name}" if m.parent else m.name] = m.kind
    return kinds


def java_lines(root: Path, rel: str) -> list[str]:
    """A Java file's top-level types and their public members (members of an interface or annotation
    type count as public unless marked private), outline format, indented under the file line."""
    from .cache import load_outline
    from .render import render_outline_line

    try:
        outline, _origin = load_outline(root / rel)
    except Exception:
        return []
    kinds = _type_kinds_by_name(outline)
    lines = []
    for m in outline.members:
        if m.depth == 0:
            lines.append("  " + render_outline_line(m))
        elif m.depth == 1 and m.kind != "initializer":
            implicit = kinds.get(m.parent) in ("interface", "annotation")
            if _PUBLIC.search(m.signature) or (implicit and not _PRIVATE.search(m.signature)):
                lines.append("  " + render_outline_line(m))
    return lines


LANGUAGES = {".java": java_lines}


def edges(graph) -> list[tuple[int, int]]:
    """(user, used) file ids of this repository's dependency graph (dxit.filedeps.DepGraph)."""
    out = []
    for fid in sorted(f for f in graph.paths if f > 0):
        out.extend((fid, used) for used in sorted(graph.deps(fid).edges) if used > 0 and used != fid)
    return out


def ranked(paths: dict[int, str], edge_list: list[tuple[int, int]]) -> list[tuple[int, float, int]]:
    """(file id, rank, dependents) by rank, highest first; ties by path."""
    rank = pagerank(paths, edge_list)
    users: dict[int, set[int]] = {}
    for a, b in edge_list:
        users.setdefault(b, set()).add(a)
    return sorted(((f, rank[f], len(users.get(f, ()))) for f in paths),
                  key=lambda r: (-round(r[1], 12), paths[r[0]]))


def fit(header_of, blocks: list[list[str]], budget_chars: int) -> tuple[list[str], int] | None:
    """The lines that fit in `budget_chars` (each line counts its newline): the header, then file blocks
    in order (a file line, then as many of its lines as fit), then a note on the files left out.
    `header_of(shown)` makes the header for a number of files shown. Returns (lines, files shown), or
    None when not even the header and the note fit."""
    total = len(blocks)
    # The header and note for `total` are at least as long as for any smaller count: reserve them.
    reserve = len(header_of(total)) + 1 + len(_note(total)) + 1
    room = budget_chars - reserve
    if room < 0:
        return None
    body: list[str] = []
    used = shown = 0
    for block in blocks:
        first = len(block[0]) + 1 + (len(block[1]) + 1 if len(block) > 1 else 0)
        if used + first > room:
            break
        shown += 1
        full = True
        for line in block:
            if used + len(line) + 1 > room:
                full = False
                break
            body.append(line)
            used += len(line) + 1
        if not full:
            break
    left = total - shown
    return [header_of(shown), *body, *([_note(left)] if left else [])], shown


def _note(left: int) -> str:
    return f"note: {left} more file(s) left out; raise --budget"
