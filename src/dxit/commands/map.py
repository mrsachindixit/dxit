"""dx map: a ranked map of the repository for an agent's context (see dxit.repomap)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError, find_root, repo_path, under

PRECISION = "import-resolved"
DEFAULT_BUDGET = 1000
MIN_BUDGET = 50

DESCRIPTION = """The files of this repository ranked by PageRank over the dependency graph of dx deps and
dx dependents (a file that many or important files use ranks high), each with its top-level types
and public members (signatures and line ranges, no bodies), cut to a token budget (about 4 characters
per token; the answer is never longer). PATH narrows the files listed, not the ranking. Java only."""


def register(sub) -> None:
    p = sub.add_parser("map", help="the most used files with their types and public members, in a token budget",
                       description=DESCRIPTION)
    p.add_argument("path", nargs="?", help="only list files under this folder or file")
    p.add_argument("--budget", type=int, default=DEFAULT_BUDGET,
                   help=f"most tokens of the answer, about 4 characters each (default {DEFAULT_BUDGET})")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> str:
    if args.budget < MIN_BUDGET:
        raise DxError(f"--budget must be {MIN_BUDGET} or more")
    root = find_root(args.path)
    prefix = repo_path(root, args.path) if args.path is not None else ""

    from ..filedeps import DepGraph
    from ..repomap import CHARS_PER_TOKEN, LANGUAGES, edges, fit, ranked
    from ..symindex import answer_status, open_index

    with open_index(root) as index:
        stats = index.refresh()
        graph = DepGraph(index, root)
        paths = {f: p for f, p in graph.paths.items() if f > 0}
        order = ranked(paths, edges(graph))
        origin, notes = answer_status(stats)
    listed = [(f, rank, users) for f, rank, users in order if under(paths[f], prefix)]
    blocks = []
    for f, rank, users in listed:
        lines_of = LANGUAGES.get(Path(paths[f]).suffix.lower())
        lines = lines_of(root, paths[f]) if lines_of else []
        blocks.append([f"{paths[f]}  rank {rank:.3f}  {users} dependent(s)", *lines])
    where = f"under {prefix}  " if prefix else ""

    def header(shown: int) -> str:
        return (f"# map  {root.name}  {where}{shown} of {len(listed)} file(s)  budget {args.budget} tokens"
                f"  {PRECISION}  {origin}")

    budget_chars = args.budget * CHARS_PER_TOKEN
    fitted = fit(header, blocks, budget_chars - sum(len(n) + 1 for n in notes))
    if fitted is None:
        raise DxError(f"--budget {args.budget} is too small for this map's header; give more tokens")
    lines, _shown = fitted
    return "\n".join([lines[0], *notes, *lines[1:]]) + "\n"
