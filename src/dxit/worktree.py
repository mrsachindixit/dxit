"""What changed in the working tree since HEAD, without `git diff`.

`git diff` reads working-tree files through git, which applies the repository's configured filters and diff
drivers (programs). dx never lets a repository decide what runs, so this module asks git only for HEAD's file list
(`ls-tree`), for untracked files (`ls-files --others`) and for HEAD's bytes of a changed file (`cat-file blob`, which
applies no filter), and compares in Python: a file changed when its blob hash differs from HEAD's (also after
CRLF -> LF, so a checkout with autocrlf is not all "changed"), and the changed lines come from difflib.
"""

from __future__ import annotations

import difflib
import hashlib
from pathlib import Path

from .common import GitUnavailable, run_git


def _blob_hash(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def head_files(root: Path) -> dict[str, str]:
    """{path: blob id} of HEAD's files ({} without a commit or without git)."""
    try:
        done = run_git(root, "ls-tree", "-r", "-z", "--full-tree", "HEAD", timeout=60)
    except (GitUnavailable, OSError):
        return {}
    if done.returncode != 0:
        return {}
    files = {}
    for entry in done.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            files[path.decode("utf-8", "replace")] = parts[2].decode("ascii")
    return files


def untracked_files(root: Path) -> list[str]:
    try:
        done = run_git(root, "ls-files", "-z", "--others", "--exclude-standard", timeout=60)
    except (GitUnavailable, OSError):
        return []
    if done.returncode != 0:
        return []
    return sorted(p.decode("utf-8", "replace") for p in done.stdout.split(b"\0") if p)


def _differs(data: bytes, blob: str) -> bool:
    if _blob_hash(data) == blob:
        return False
    return b"\r\n" not in data or _blob_hash(data.replace(b"\r\n", b"\n")) != blob


def changed_files(root: Path) -> list[tuple[str, str | None]]:
    """[(path, HEAD blob id or None when untracked)] of files that differ from HEAD or are new, sorted.
    Deleted files are not listed (there is nothing to outline or test by name)."""
    root = Path(root)
    out: list[tuple[str, str | None]] = []
    for rel, blob in head_files(root).items():
        path = root / rel
        try:
            if path.is_file() and _differs(path.read_bytes(), blob):
                out.append((rel, blob))
        except OSError:
            continue
    out.extend((rel, None) for rel in untracked_files(root))
    return sorted(out)


def _lines(data: bytes) -> list[str]:
    return data.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")


def changed_ranges(root: Path, rel: str, blob: str | None) -> list[tuple[int, int]]:
    """[(first line, line count)] of the working file's lines that differ from HEAD; a pure deletion is (line, 0).
    An untracked file is one range over the whole file."""
    path = Path(root) / rel
    try:
        new = path.read_bytes()
    except OSError:
        return []
    new_lines = _lines(new)
    if blob is None:
        return [(1, len(new_lines))]
    try:
        done = run_git(root, "cat-file", "blob", blob, timeout=60)
    except (GitUnavailable, OSError):
        return [(1, len(new_lines))]
    if done.returncode != 0:
        return [(1, len(new_lines))]
    old_lines = _lines(done.stdout)
    ranges = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            ranges.append((j1 + 1, j2 - j1))
        elif tag == "delete":
            ranges.append((min(j1 + 1, max(len(new_lines), 1)), 0))
    return ranges
