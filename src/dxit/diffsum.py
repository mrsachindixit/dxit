"""A compact summary of a unified diff: per file the `+`/`-` line counts, the hunk headers with
their line ranges, and (for files dx outlines) the members each hunk touches in the new file.

Reads diff text only; never runs git or a diff driver. The member mapping reuses `dx changed`
(`dxit.commands.changed.members_for`) against the files as they are on disk now.
"""

from __future__ import annotations

import re
from pathlib import Path

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_HEADER = re.compile(r"^(---|\+\+\+) (?:a/|b/|/dev/null)")


def _prefix_path(text: str) -> str | None:
    """The repository-relative path of a `--- a/x` / `+++ b/x` header; None for `/dev/null`."""
    p = text.strip()
    if p.startswith('"') and p.endswith('"') and len(p) >= 2:
        p = p[1:-1]
    if p == "/dev/null":
        return None
    for prefix in ("a/", "b/"):
        if p.startswith(prefix):
            return p[len(prefix):]
    return p


def _diffgit_path(line: str) -> str | None:
    parts = line[len("diff --git "):].split()
    return _prefix_path(parts[1]) if len(parts) >= 2 else None


def parse_diff(data: bytes) -> list[dict]:
    """Per file in the diff: {path, added, removed, hunks:[{old_start, old_count, new_start, new_count}]}."""
    files: list[dict] = []
    current: dict | None = None
    for raw in data.decode("utf-8", errors="replace").split("\n"):
        line = raw.rstrip("\r")
        if line.startswith("diff --git "):
            if current is not None:
                files.append(current)
            current = {"path": _diffgit_path(line), "added": 0, "removed": 0, "hunks": []}
            continue
        if line.startswith("--- ") or line.startswith("+++ "):
            if not _HEADER.match(line):
                continue  # a removed/added content line that happens to start with ---/+++
            p = _prefix_path(line[4:])
            if current is None:
                current = {"path": p, "added": 0, "removed": 0, "hunks": []}
            elif current["path"] is None:
                current["path"] = p
            continue
        if line.startswith("@@"):
            if current is not None:
                hunk = _parse_hunk(line)
                if hunk is not None:
                    current["hunks"].append(hunk)
            continue
        if current is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            current["added"] += 1
        elif line.startswith("-") and not line.startswith("---"):
            current["removed"] += 1
    if current is not None:
        files.append(current)
    return files


def _parse_hunk(line: str) -> dict | None:
    m = _HUNK.match(line)
    if m is None:
        return None
    return {"old_start": int(m.group(1)), "old_count": int(m.group(2) or 1),
            "new_start": int(m.group(3)), "new_count": int(m.group(4) or 1)}


def _member_rows(root: Path, path: str | None, hunk: dict) -> list[str]:
    if not path or hunk["new_count"] == 0:  # a pure deletion names no new lines to map
        return []
    from .languages import OUTLINERS

    if Path(path).suffix.lower() not in OUTLINERS:
        return []
    from .commands.changed import members_for

    return ["  " + row for row in members_for(root, path, [(hunk["new_start"], hunk["new_count"])])]


def summary(root: Path, data: bytes) -> str:
    rows: list[str] = []
    for f in parse_diff(data):
        path = f["path"] or "?"
        n = len(f["hunks"])
        rows.append(f"# {path}  +{f['added']} -{f['removed']}  {n} hunk{'s' if n != 1 else ''}  diff  fresh")
        for hunk in f["hunks"]:
            rows.append(f"  @@ -{hunk['old_start']},{hunk['old_count']} "
                        f"+{hunk['new_start']},{hunk['new_count']} @@")
            rows.extend(_member_rows(root, path, hunk))
    return "\n".join(rows) + ("\n" if rows else "")
