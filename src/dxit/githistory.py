"""Git history facts: one `git log` call, cached in <repo root>/.dixit/history.<key8>.sqlite by HEAD id
and shallow flag (one file per dx version)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .common import DxError, GitUnavailable, dixit_folder, replace_file, run_git

SCHEMA_VERSION = "1"
# The cache key holds a hash of this file, as the other caches do, so a change here is a miss.
_SCHEMA = f"{SCHEMA_VERSION}:{hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}"
OLD_STORE_SECONDS = 7 * 24 * 3600  # another dx version's cache is kept this long after its last write
_REC = "\x01"  # starts each commit record
_END = "\x02"  # ends the author/date header of a record; NUL-separated file names follow


def git(root: Path, *args: str) -> tuple[int, str]:
    """Run git through dxit.common.run_git. Returns (exit code, stdout decoded as UTF-8 with
    replacement). A root without `.git` is "not a git repository", as is a missing git program."""
    try:
        done = run_git(root, "-c", "core.quotepath=off", *args)
    except GitUnavailable as e:
        raise DxError(str(e)) from None
    except FileNotFoundError:
        raise DxError("git not found on PATH") from None
    return done.returncode, done.stdout.decode("utf-8", errors="replace")


def parse_log(text: str) -> list[tuple[str, str, list[str]]]:
    """Parse `git log -z --name-only --format=%x01%aN%x00%aI%x02` output into (author, date, files) records.
    %aN applies the mailmap (`.mailmap` or `mailmap.file`), so one person with several identities is one author."""
    commits = []
    for chunk in text.split(_REC)[1:]:
        head, _, rest = chunk.partition(_END)
        author, _, stamp = head.partition("\x00")
        names = rest.split("\x00")
        if names and names[0] == "":
            names.pop(0)
        if names and names[0].startswith("\n"):  # git puts one newline between the header and the first name
            names[0] = names[0][1:]
        commits.append((author, stamp[:10], [n for n in names if n]))
    return commits


def parse_numstat_log(text: str) -> list[dict]:
    """Parse the insights log into JSON-able commit dictionaries.

    The format is the name-only format above with hash and subject fields and `--numstat`.
    With `-z --no-renames`, each numstat row is `added<TAB>deleted<TAB>path<NUL>`; binary
    additions and deletions are `-`, represented here as None. File names may contain tabs
    and newlines.
    """
    commits: list[dict] = []
    for chunk in text.split(_REC)[1:]:
        head, marker, rest = chunk.partition(_END)
        if not marker:
            continue
        fields = head.split("\x00", 3)
        if len(fields) != 4:
            continue
        commit_hash, author, stamp, subject = fields
        files = []
        for row in rest.split("\x00"):
            if row.startswith("\n"):
                row = row[1:]
            if not row:
                continue
            parts = row.split("\t", 2)
            if len(parts) != 3:
                continue
            added, deleted, path = parts
            files.append({
                "path": path,
                "added": None if added == "-" else int(added),
                "deleted": None if deleted == "-" else int(deleted),
            })
        commits.append({
            "hash": commit_hash,
            "author": author,
            "date": stamp,
            "subject": subject,
            "files": files,
        })
    return commits


def _store_key() -> str:
    return _SCHEMA.rsplit(":", 1)[-1][:8]


def db_path(root: Path) -> Path:
    """The history cache file of this dx version. Each version writes its own file, so two dx
    versions never rebuild each other's cache on every call."""
    return Path(root) / ".dixit" / f"history.{_store_key()}.sqlite"


def _is_store_file(name: str) -> bool:
    import re

    return re.fullmatch(r"history(?:\.[0-9a-f]{8})?\.sqlite(?:-(?:journal|wal|shm))?", name) is not None


def _remove(db: Path) -> None:
    for path in (db, Path(f"{db}-journal"), Path(f"{db}-wal"), Path(f"{db}-shm")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _prune_old_stores(folder: Path, keep: str) -> None:
    """Remove cache files of other dx versions older than OLD_STORE_SECONDS; never fail a command."""
    import time

    now = time.time()
    try:
        candidates = list(Path(folder).glob("history*.sqlite*"))
    except OSError:
        return
    for path in candidates:
        if path.name == keep or path.name.startswith(keep + "-") or not _is_store_file(path.name):
            continue
        try:
            if now - path.stat().st_mtime > OLD_STORE_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def _read(db: Path, key: str) -> list | None:
    with closing(sqlite3.connect(db, timeout=1)) as con:
        row = con.execute("SELECT commits FROM history WHERE head = ? AND schema = ?", (key, _SCHEMA)).fetchone()
    return json.loads(row[0]) if row else None


def _read_all_rows(db: Path) -> list[tuple[str, str]]:
    if not db.is_file():
        return []
    try:
        with closing(sqlite3.connect(db, timeout=1)) as con:
            return con.execute("SELECT head, commits FROM history WHERE schema = ?", (_SCHEMA,)).fetchall()
    except sqlite3.Error:
        return []


def _write(db: Path, key: str, commits: list) -> None:
    """Build the database in memory, then write it next to the target and move it into place
    (dxit.common.replace_file: one try, no retry loop). Preserves other cache namespaces
    (e.g. name-only and numstat rows coexist). Raises OSError when it cannot be written."""
    existing = dict(_read_all_rows(db))
    # Replace any older entry in the same namespace (same prefix/suffix shape) so the store stays bounded.
    if key.startswith("numstat:"):
        parts = key.split(":", 4)
        if len(parts) == 5:
            suffix = ":" + ":".join(parts[2:])
            existing = {k: v for k, v in existing.items()
                        if not (k.startswith("numstat:") and k.endswith(suffix))}
    else:
        existing = {k: v for k, v in existing.items() if k.startswith("numstat:")}
    existing[key] = json.dumps(commits)
    rows = list(existing.items())[-8:]
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("CREATE TABLE history (head TEXT PRIMARY KEY, schema TEXT NOT NULL, commits TEXT NOT NULL)")
        con.executemany("INSERT INTO history (head, schema, commits) VALUES (?, ?, ?)",
                        [(k, _SCHEMA, payload) for k, payload in rows])
        con.commit()
        data = con.serialize()
    dixit_folder(db.parent.parent)
    replace_file(db, data)


def _find_cached_numstat(db: Path, shallow_flag: str, since: str | None, cap: int) -> tuple[str, list[dict]] | None:
    """Return ``(old_head, commits)`` for a previous numstat snapshot with identical scope, if any."""
    suffix = f":{shallow_flag}:{since or ''}:{cap}"
    for stored_key, payload in _read_all_rows(db):
        if not stored_key.startswith("numstat:") or not stored_key.endswith(suffix):
            continue
        old_head = stored_key[len("numstat:"):-len(suffix)]
        if old_head and ":" not in old_head:
            try:
                commits = json.loads(payload)
            except ValueError:
                continue
            if isinstance(commits, list):
                return old_head, commits
    return None


def _try_incremental_numstat(
    root: Path, head: str, old_head: str, cached_commits: list[dict], since: str | None, cap: int,
) -> list[dict] | None:
    """Extend a cached numstat snapshot when ``old_head`` is a linear ancestor of ``head``."""
    if not old_head or old_head == head:
        return None
    # Verify old_head is an ancestor of head with no intervening merge commits (allow-listed git log only).
    code, out = git(root, "log", "--max-count=1", "--format=%H", old_head, "--not", head)
    if code != 0 or out.strip():
        return None
    code, out = git(root, "log", "--merges", "--max-count=1", "--format=%H", f"{old_head}..{head}")
    if code != 0 or out.strip():
        return None
    args = [
        "log", "-z", "--no-merges", "--no-renames", "--numstat",
        f"--max-count={cap + 1}", f"--format={_REC}%H%x00%aN%x00%aI%x00%s{_END}",
    ]
    if since is not None:
        args.append(f"--since={since}T00:00:00+14:00")
    args.append(f"{old_head}..{head}")
    code, out = git(root, *args)
    if code != 0:
        return None
    new_commits = [commit for commit in parse_numstat_log(out)
                   if since is None or commit["date"][:10] >= since]
    return (new_commits + cached_commits)[:cap + 1]


def load_history(root: Path) -> tuple[list[tuple[str, str, list[str]]], str, bool]:
    """Returns (commits newest first as (author, date, files), origin, is_shallow)."""
    # One call for all three facts: git is slow to start on some machines. Shallow is read from the
    # `shallow` file in git's common dir, which works on every git version.
    code, out = git(root, "rev-parse", "--is-inside-work-tree", "--git-common-dir", "HEAD")
    lines = [*out.splitlines(), "", ""]
    if lines[0].strip() != "true":
        raise DxError(f"not a git repository: {root.name}")
    shallow = (root / lines[1].strip() / "shallow").is_file()
    if code != 0:
        return [], "fresh", shallow  # a repository with no commits yet
    key = f"{lines[2].strip()}:{'shallow' if shallow else 'full'}"
    db = db_path(root)
    _prune_old_stores(db.parent, db.name)
    cached = None
    if db.exists():
        try:
            cached = _read(db, key)
        except sqlite3.OperationalError:
            pass  # locked, or no table yet while another process writes: read from git, keep the file
        except (sqlite3.DatabaseError, ValueError):  # not a database, or unreadable content: delete and rebuild
            _remove(db)
    if cached is not None:
        return [(a, d, f) for a, d, f in cached], "cached", shallow
    code, out = git(root, "log", "-z", "--no-merges", "--name-only", f"--format={_REC}%aN%x00%aI{_END}")
    if code != 0:
        raise DxError(f"git log failed in {root.name}")
    commits = parse_log(out)
    try:
        _write(db, key, commits)
    except Exception:  # the cache is an optimisation only
        pass
    return commits, "fresh", shallow


def load_numstat_history(
    root: Path, *, since: str | None = None, cap: int = 20_000
) -> tuple[list[dict], str, bool, bool]:
    """Return newest-first commits with per-file line changes for ``dx insights``.

    This uses a separate cache-key namespace, so the name-only ``load_history`` answer and its
    callers are unchanged. One extra commit is read and cached to distinguish an exact cap from
    a truncated history. The return is ``(commits, origin, is_shallow, capped)``.
    """
    if cap < 1:
        raise DxError("history cap must be 1 or more")
    code, out = git(root, "rev-parse", "--is-inside-work-tree", "--git-common-dir", "HEAD")
    lines = [*out.splitlines(), "", ""]
    if lines[0].strip() != "true":
        raise DxError(f"not a git repository: {root.name}")
    shallow = (root / lines[1].strip() / "shallow").is_file()
    if code != 0:
        return [], "fresh", shallow, False
    key = f"numstat:{lines[2].strip()}:{'shallow' if shallow else 'full'}:{since or ''}:{cap}"
    db = db_path(root)
    _prune_old_stores(db.parent, db.name)
    cached = None
    if db.exists():
        try:
            cached = _read(db, key)
        except sqlite3.OperationalError:
            pass
        except (sqlite3.DatabaseError, ValueError):
            _remove(db)
    if cached is not None:
        return cached[:cap], "cached", shallow, len(cached) > cap
    shallow_flag = "shallow" if shallow else "full"
    head = lines[2].strip()
    commits: list[dict] | None = None
    previous = _find_cached_numstat(db, shallow_flag, since, cap) if db.exists() else None
    if previous is not None:
        commits = _try_incremental_numstat(root, head, previous[0], previous[1], since, cap)
    if commits is None:
        args = [
            "log", "-z", "--no-merges", "--no-renames", "--numstat",
            f"--max-count={cap + 1}", f"--format={_REC}%H%x00%aN%x00%aI%x00%s{_END}",
        ]
        if since is not None:
            # Start at the earliest real-world offset of that calendar date, then apply the exact
            # author-date comparison below. A bare --since=YYYY-MM-DD otherwise excludes commits
            # earlier than the current clock time on that day.
            args.append(f"--since={since}T00:00:00+14:00")
        code, out = git(root, *args)
        if code != 0:
            raise DxError(f"git log failed in {root.name}")
        commits = [commit for commit in parse_numstat_log(out)
                   if since is None or commit["date"][:10] >= since]
    try:
        _write(db, key, commits)
    except Exception:
        pass
    return commits[:cap], "fresh", shallow, len(commits) > cap
