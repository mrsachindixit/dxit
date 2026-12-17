"""dx changed: the supported source members touched by the working tree's changes since HEAD."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import find_root

DESCRIPTION = """The members whose lines changed in the working tree since HEAD (new files included),
with their line ranges. Compares files in Python against HEAD's copies; never runs git diff."""


def register(sub) -> None:
    p = sub.add_parser("changed", help="the source members touched by the working tree's changes", description=DESCRIPTION)
    p.set_defaults(func=run)


def members_for(root: Path, rel: str, ranges: list[tuple[int, int]]) -> list[str]:
    """`<rel>  <signature>  L<a>-L<b>` per member that a range touches (innermost and enclosing), else `<rel>  -`."""
    from ..languages import parse_source

    try:
        outline = parse_source(rel, (root / rel).read_bytes())
    except OSError:
        return [f"{rel}  -"]
    rows: list[str] = []
    for start, count in ranges:
        end = start + max(count - 1, 0)
        for m in outline.members:
            if m.start_line <= end and m.end_line >= start:
                row = f"{rel}  {m.signature}  L{m.start_line}-L{m.end_line}"
                if row not in rows:
                    rows.append(row)
    return rows or [f"{rel}  -"]


def run(args: argparse.Namespace) -> str:
    from ..languages import OUTLINERS
    from ..worktree import changed_files, changed_ranges

    root = find_root(None)
    rows: list[str] = []
    files = [(rel, blob) for rel, blob in changed_files(root) if Path(rel).suffix in OUTLINERS]
    for rel, blob in files:
        rows.extend(members_for(root, rel, changed_ranges(root, rel, blob)))
    return "\n".join([f"# changed  {len(files)} file(s)  syntax  fresh", *rows])
