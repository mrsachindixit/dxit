"""dx history and dx hotspots: facts from git history. Renames are not followed."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from ..common import DxError, count, find_root, repo_path, under

BIG_COMMIT = 50
NOTE = "Renames are not followed: a renamed file starts a new history."


def register(sub) -> None:
    p = sub.add_parser(
        "history", help="how often a file changed, who changed it, what changes with it", description=NOTE
    )
    p.add_argument("file")
    p.add_argument("--top", type=int, default=5, help="how many authors and co-changing files to list (default 5)")
    p.set_defaults(func=run)
    p = sub.add_parser("hotspots", help="the files that change most", description=NOTE)
    p.add_argument("prefix", nargs="?", help="only files under this path")
    p.add_argument("--top", type=int, default=20, help="how many files to list (default 20)")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="only count commits from this date on")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> str:
    return run_history(args) if args.command == "history" else run_hotspots(args)


def _root_of(path: Path | None) -> Path:
    root = find_root(None if path is None else str(path), must_exist=False)
    if not (root / ".git").exists():
        raise DxError(f"not a git repository: {root.name}")
    return root


def _rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        raise DxError(f"not inside the repository {root.name}: {path}") from None


def _git_word(shallow: bool) -> str:
    return "git shallow" if shallow else "git"


def run_history(args: argparse.Namespace) -> str:
    from ..githistory import load_history

    file = Path(args.file)
    root = _root_of(file)
    rel = _rel(root, file)
    if file.is_dir():
        raise DxError(f"{rel} is a folder; dx history takes a file (try: dx hotspots {rel})")
    commits, origin, shallow = load_history(root)
    mine = [c for c in commits if rel in c[2]]
    gone = "  deleted" if mine and not file.exists() else ""
    out = [f"# {rel}  history  {count(len(mine), 'commit')}{gone}  {_git_word(shallow)}  {origin}"]
    if not mine:
        return "\n".join(out) + "\n"
    top = args.top
    dates = [c[1] for c in mine]
    out.append(f"first: {min(dates)}  last: {max(dates)}")
    out.append("authors:")
    authors = Counter(c[0] for c in mine)
    for name, n in sorted(authors.items(), key=lambda kv: (-kv[1], kv[0]))[:top]:
        out.append(f"  {n}  {name}")
    small = [c for c in mine if len(c[2]) <= BIG_COMMIT]
    left_out = len(mine) - len(small)
    together = Counter(f for c in small for f in set(c[2]) if f != rel)
    out.append(f"changes with (share of {count(len(mine), 'commit')}):")
    if left_out:
        out.append(f"  ({count(left_out, 'commit')} touching more than {BIG_COMMIT} files left out)")
    for path, n in sorted(together.items(), key=lambda kv: (-kv[1], kv[0]))[:top]:
        out.append(f"  {n}  {round(100 * n / len(mine))}%  {path}")
    return "\n".join(out) + "\n"


def run_hotspots(args: argparse.Namespace) -> str:
    import re

    from ..common import split_lines
    from ..githistory import load_history

    if args.since is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        raise DxError(f"--since must be YYYY-MM-DD: {args.since}")
    root = _root_of(None)
    prefix = repo_path(root, args.prefix) if args.prefix else ""
    commits, origin, shallow = load_history(root)
    counts: Counter[str] = Counter()
    for _author, date, files in commits:
        if args.since is None or date >= args.since:
            counts.update(set(files))
    wanted = [
        (n, p)
        for p, n in counts.items()
        if under(p, prefix) and (root / p).is_file()
    ]
    wanted.sort(key=lambda t: (-t[0], t[1]))
    top = min(args.top, len(wanted))
    scope = f" under {prefix}" if prefix else ""
    out = [f"# {root.name}  hotspots  top {top} of {count(len(wanted), 'file')}{scope}  {_git_word(shallow)}  {origin}"]
    for n, p in wanted[:top]:
        try:
            lines = len(split_lines((root / p).read_bytes()))
        except OSError:
            lines = 0
        out.append(f"{n}  {p}  {lines}")
    return "\n".join(out) + "\n"
