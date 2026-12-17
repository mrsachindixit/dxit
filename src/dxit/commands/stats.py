"""dx stats: what the local savings meter (dxit.stats) recorded in this repository."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from ..common import DxError

PRECISION = "detected"

DESCRIPTION = """Totals of the local savings meter: every dx answer (command line, MCP tool call, hook
answer) appends one line to .dixit/stats.jsonl. Per command and surface: calls, answer bytes, the bytes
of the files the answers stand in for, an estimate of the tokens not read ((stood-in bytes - answer
bytes) / 4 per answer that stands in for a file), and the median latency. DXIT_STATS=0 switches the
meter off. Nothing leaves the machine."""


def register(sub) -> None:
    p = sub.add_parser("stats", help="local dx call counts and latency stats (.dixit/stats.jsonl)",
                       description=DESCRIPTION)
    p.add_argument("--since", type=int, metavar="DAYS", help="only the answers of the last DAYS days")
    p.set_defaults(func=run)


def _median(values: list[float]) -> float:
    values = sorted(values)
    n = len(values)
    if not n:
        return 0.0
    return values[n // 2] if n % 2 else (values[n // 2 - 1] + values[n // 2]) / 2


def _saved(entry: dict) -> int:
    stood = int(entry["stood_in_bytes"])
    return max(0, stood - int(entry["answer_bytes"])) if stood > 0 else 0


def _row(label: str, group: list[dict]) -> str:
    answer = sum(int(e["answer_bytes"]) for e in group)
    stood = sum(int(e["stood_in_bytes"]) for e in group)
    tokens = sum(_saved(e) for e in group) // 4
    ms = _median([float(e["ms"]) for e in group])
    return (f"{label}  {len(group)} call(s)  answer {answer:,} B  stood-in {stood:,} B  "
            f"~{tokens:,} tokens not read  median {ms:.0f} ms")


def run(args: argparse.Namespace) -> str:
    from ..stats import enabled, read_entries, stats_root

    if args.since is not None and args.since < 1:
        raise DxError("--since must be 1 or more")
    root = stats_root(Path.cwd())
    if root is None:
        raise DxError("not inside a repository (no .git and no .dixit above the current folder)")
    entries, bad = read_entries(root)
    span = "all recorded"
    if args.since is not None:
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - args.since * 86400))
        entries = [e for e in entries if e["time"] >= cutoff]
        span = f"since {cutoff[:10]}"
    rows = [f"# stats  {root.name}  {len(entries)} answer(s), {span}  {PRECISION}  fresh"]
    if not enabled():
        rows.append("note: DXIT_STATS=0: nothing is being recorded now")
    if bad:
        rows.append(f"note: {bad} line(s) of .dixit/stats.jsonl are not entries and were left out")
    if not entries:
        rows.append("no answers recorded yet")
        return "\n".join(rows) + "\n"
    groups: dict[tuple[str, str], list[dict]] = {}
    for e in entries:
        groups.setdefault((e["command"], e["surface"]), []).append(e)
    rows += [_row(f"{command}  {surface}", group) for (command, surface), group in sorted(groups.items())]
    by_surface: dict[str, list[dict]] = {}
    for e in entries:
        by_surface.setdefault(e["surface"], []).append(e)
    rows += [_row(f"total  {surface}", group) for surface, group in sorted(by_surface.items())]
    rows.append(_row("total  all", entries))
    rows.append("tokens not read: an estimate, (stood-in bytes - answer bytes) / 4 for each answer that "
                "stands in for files; stood-in is 0 for commands that stand in for no file")
    return "\n".join(rows) + "\n"
