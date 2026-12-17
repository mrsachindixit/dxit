"""Deterministic, JSON-able facts for the developer-facing ``dx insights`` views.

Repository paths are kept as absolute ``Path`` objects only while facts are being built. Every path
that enters the returned dictionary is written ``<repository>:<relative/path>``. Git history and
source outlines use dx's existing caches; this module never runs a build. Only an explicitly requested
report code graph opens and refreshes the writable Java/Python symbol indexes.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from itertools import combinations
from pathlib import Path, PurePosixPath

from ..common import DxError, split_lines
from ..languages import language_of

DEFAULT_HISTORY_CAP = 20_000
RECENT_COMMITS = 20
MAX_SOURCE_BYTES = 256 * 1024
ESTIMATED_BYTES_PER_LINE = 40
BINARY_SNIFF_BYTES = 8 * 1024
RENAMES_NOTE = "Renames are not followed: a renamed file starts a new history."
TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation", "struct", "trait", "object", "type"})
METHOD_KINDS = frozenset({"method", "function"})
SKIP_DIRS = frozenset({
    ".git", ".dixit", ".idea", ".vscode", "node_modules", "target", "build", "dist", "out",
    "__pycache__", "venv", ".venv", "site-packages",
})
AGE_BUCKETS = (
    (1, "0-1 months"),
    (3, "1-3 months"),
    (6, "3-6 months"),
    (12, "6-12 months"),
    (24, "1-2 years"),
    (60, "2-5 years"),
    (None, "5+ years"),
)


def validate_since(value: str | None) -> str | None:
    """Return a valid ISO calendar date, or raise the command's one-line user error."""
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise DxError(f"--since must be YYYY-MM-DD: {value}")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise DxError(f"--since must be YYYY-MM-DD: {value}") from None
    return value


def load_history_snapshot(
    root: Path, *, since: str | None = None, cap: int = DEFAULT_HISTORY_CAP, writable: bool = True,
) -> tuple[list[dict], str, bool, bool]:
    """Load one numstat-history snapshot, optionally without writing anything in the repository.

    Writable repositories use :func:`githistory.load_numstat_history` unchanged. A read-only network
    member reads the same cache through SQLite's ``mode=ro`` and computes a miss in memory: corrupt,
    old, or absent stores are never pruned, removed, created, or replaced.
    """
    root = Path(root).resolve()
    from ..githistory import load_numstat_history

    if writable:
        return load_numstat_history(root, since=since, cap=cap)
    if cap < 1:
        raise DxError("history cap must be 1 or more")
    import json
    import sqlite3
    from contextlib import closing

    from ..githistory import _SCHEMA, db_path, git, parse_numstat_log

    code, out = git(root, "rev-parse", "--is-inside-work-tree", "--git-common-dir", "HEAD")
    lines = [*out.splitlines(), "", ""]
    if lines[0].strip() != "true":
        raise DxError(f"not a git repository: {root.name}")
    shallow = (root / lines[1].strip() / "shallow").is_file()
    if code != 0:
        return [], "fresh", shallow, False
    key = f"numstat:{lines[2].strip()}:{'shallow' if shallow else 'full'}:{since or ''}:{cap}"
    cached = None
    db = db_path(root)
    try:
        if db.is_file():
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
                row = con.execute("SELECT commits FROM history WHERE head = ? AND schema = ?",
                                  (key, _SCHEMA)).fetchone()
            cached = json.loads(row[0]) if row else None
    except (OSError, ValueError, sqlite3.Error):
        cached = None  # a read-only miss is rebuilt below; the stored file is left untouched
    if cached is not None:
        return cached[:cap], "cached", shallow, len(cached) > cap
    args = [
        "log", "-z", "--no-merges", "--no-renames", "--numstat",
        f"--max-count={cap + 1}", "--format=\x01%H%x00%an%x00%aI%x00%s\x02",
    ]
    if since is not None:
        args.append(f"--since={since}T00:00:00+14:00")
    code, out = git(root, *args)
    if code != 0:
        raise DxError(f"git log failed in {root.name}")
    commits = [commit for commit in parse_numstat_log(out)
               if since is None or commit["date"][:10] >= since]
    return commits[:cap], "fresh", shallow, len(commits) > cap


def _now(value: datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _shown(root: Path, rel: str, repository_name: str | None = None) -> str:
    return f"{repository_name or root.name}:{rel.replace(os.sep, '/')}"


def relative_path(facts: dict, shown: str) -> str:
    """The repository-relative form of a fact path, for text output and user filters."""
    prefix = facts["repository"]["name"] + ":"
    return shown[len(prefix):] if shown.startswith(prefix) else shown


def _limit(rows: list, top: int | None) -> list:
    return rows if top is None else rows[:top]


def list_repository_files(root: Path) -> list[str]:
    """Tracked plus untracked, non-ignored files, or the equivalent walk outside git."""
    root = Path(root)
    paths: list[str] | None = None
    if (root / ".git").exists():
        from ..githistory import git

        code, out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if code == 0:
            paths = [name for name in out.split("\x00") if name]
    if paths is None:
        paths = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
            rel = Path(folder).relative_to(root).as_posix()
            for name in files:
                paths.append(name if rel == "." else f"{rel}/{name}")
    return sorted(set(paths))


def indentation_complexity(lines: list[str]) -> int:
    """Sum leading logical indentation over non-blank lines, rounded to an integer.

    A tab is one level. Spaces are divided by the file's most common positive leading-space count
    (ties choose the smaller unit), with one space as the fallback.
    """
    positive = []
    prefixes = []
    for line in lines:
        if not line.strip():
            continue
        prefix = line[:len(line) - len(line.lstrip(" \t"))]
        prefixes.append(prefix)
        spaces = prefix.count(" ")
        if spaces:
            positive.append(spaces)
    unit = 1
    if positive:
        counts = Counter(positive)
        common = max(counts.values())
        unit = min(n for n, count in counts.items() if count == common)
    total = 0.0
    for prefix in prefixes:
        spaces = prefix.count(" ")
        tabs = prefix.count("\t")
        total += tabs + spaces / unit
    return round(total)


def _is_test(rel: str) -> bool:
    from ..commands.affected import _looks_like_test

    name = Path(rel).name
    if name.endswith(".py"):
        return _looks_like_test(rel)
    return rel.startswith(("src/test/", "test/", "tests/")) and _looks_like_test(rel)


@lru_cache(maxsize=None)
def _resolved_root(root: str) -> Path:
    return Path(root).resolve()


@lru_cache(maxsize=None)
def _safe_directory(root: str, rel: str) -> Path:
    """Resolve only directories actually seen, once each; ordinary files need no Path.resolve()."""
    root_path = _resolved_root(root)
    if rel in ("", "."):
        return root_path
    pure = PurePosixPath(rel)
    parent = pure.parent.as_posix()
    path = _safe_directory(root, "" if parent == "." else parent) / pure.name
    if path.is_symlink():
        path = path.resolve()
        if not path.is_relative_to(root_path) or not path.is_dir():
            raise OSError("outside the repository")
    return path


def _source_path(root: Path, rel: str) -> Path | None:
    """Return a confined source path without opening it, or None for an unsafe path."""
    pure = PurePosixPath(rel)
    if (not rel or pure.is_absolute() or ".." in pure.parts or "\\" in rel
            or re.match(r"^[A-Za-z]:", rel) or "\x00" in rel):
        return None
    try:
        root_path = _resolved_root(str(root))
        parent = pure.parent.as_posix()
        directory = _safe_directory(str(root), "" if parent == "." else parent)
        path = directory / pure.name
        if path.is_symlink():
            path = path.resolve()
            if not path.is_relative_to(root_path):
                raise OSError("outside the repository")
        return path
    except OSError:
        return None


def _read_with_status(root: Path, rel: str) -> tuple[bytes | None, str | None]:
    """Read a listed text source without resolving every normal path.

    Git's listing is relative to the resolved root. Lexical escapes are rejected, and each distinct
    directory plus each symbolic link is checked for containment. Large and binary files are not
    read for line or complexity metrics.
    """
    path = _source_path(root, rel)
    if path is None:
        return None, "unreadable"
    try:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return None, "large"
        with path.open("rb") as source:
            first = source.read(BINARY_SNIFF_BYTES)
            if b"\x00" in first:
                return None, "binary"
            rest = source.read(MAX_SOURCE_BYTES + 1 - len(first))
            if len(first) + len(rest) > MAX_SOURCE_BYTES:
                return None, "large"
            return first + rest, None
    except OSError:
        return None, "unreadable"


def _read(root: Path, rel: str) -> bytes | None:
    return _read_with_status(root, rel)[0]


def _index_facts(root: Path, *, known_clean: set[str] | None = None) -> dict:
    """Describe existing stores without creating or refreshing one."""
    import sqlite3

    from ..cache import CACHE_PREFIX
    from ..pyindex import db_path as python_db_path
    from ..symindex import db_path as java_db_path
    from ..symindex import open_index_read_only

    stores = []
    pending_total = 0
    for language, db in (("java", java_db_path(root)), ("python", python_db_path(root))):
        try:
            if not db.is_file():
                continue
            con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                row = con.execute("SELECT value FROM meta WHERE key = 'refreshed_at'").fetchone()
            finally:
                con.close()
            if row is None:
                continue
            stamp = datetime.fromtimestamp(int(row[0]) / 1_000_000_000, timezone.utc).isoformat()
            pending = None
            if language == "java":
                if known_clean and "java" in known_clean:
                    pending = 0
                else:
                    index = open_index_read_only(root)
                    if index is not None:
                        try:
                            pending = index.pending_changes()
                        except Exception:
                            pending = None
                        finally:
                            index.close()
            if pending is not None:
                pending_total += pending
            stores.append({"language": language, "indexed_at": stamp, "pending_changes": pending})
        except (OSError, ValueError, sqlite3.Error):
            continue
    if stores:
        stores.sort(key=lambda row: row["language"])
        known_pending = [row["pending_changes"] for row in stores if row["pending_changes"] is not None]
        if known_pending and pending_total:
            freshness = f"out of date ({pending_total} Java file(s) changed)"
        elif known_pending and len(known_pending) == len(stores):
            freshness = "current"
        else:
            freshness = "stored; Python freshness not checked"
        return {
            "status": "indexed",
            "indexed_at": max(row["indexed_at"] for row in stores),
            "freshness": freshness,
            "stores": stores,
        }
    cache_stores = []
    try:
        cache_stores = sorted(root.joinpath(".dixit").glob(f"{CACHE_PREFIX}*.sqlite"),
                              key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        pass
    for cache in cache_stores:
        try:
            stamp = datetime.fromtimestamp(cache.stat().st_mtime, timezone.utc).isoformat()
            return {"status": "outline cache", "indexed_at": stamp,
                    "freshness": "outline cache only; freshness not tracked", "stores": []}
        except OSError:
            continue
    return {"status": "not indexed", "indexed_at": None, "freshness": "not indexed", "stores": []}


def _cached_outline(root: Path, rel: str, data: bytes):
    """Read one content-hash outline without creating, repairing or replacing its cache."""
    import hashlib
    import sqlite3

    from .. import cache
    from ..model import Outline

    file = root / rel
    db = cache.db_path(root)
    key = (f"{hashlib.sha256(data).hexdigest()}:{cache.SCHEMA_VERSION}:{file.suffix.lower()}:"
           f"{cache._parser_hash_of(file)}")
    try:
        if db.is_file():
            con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                row = con.execute("SELECT outline FROM outlines WHERE key = ?", (key,)).fetchone()
            finally:
                con.close()
            if row:
                return Outline.from_json(row[0])
    except (OSError, ValueError, sqlite3.Error):
        pass  # no deletion or repair: an absent or unusable cache only makes the cost unknown
    return None


def _read_only_outline(root: Path, rel: str, data: bytes):
    """Read one outline from the normal content-hash cache, or parse it without persisting it."""
    from .. import cache

    outline = _cached_outline(root, rel, data)
    if outline is not None:
        return outline, "cached"
    return cache._parse(root / rel, data), "fresh"


def _source_metrics(
    root: Path, paths: list[str], *, writable: bool = True, repository_name: str | None = None,
    cache_stats: dict | None = None, store=None, save_store: bool = True,
) -> tuple[dict[str, dict], list[dict], int, int, Counter[str]]:
    from ..cache import OutlineBatch
    from ..render import render_outline
    from .metrics_cache import MetricsCache

    cache = store if store is not None else MetricsCache(root, writable=writable)
    metrics: dict[str, dict] = {}
    languages: dict[str, dict] = {}
    unreadable = 0
    parse_errors = 0
    skipped: Counter[str] = Counter()
    fresh_outline_entries: list[tuple[str, int, int]] = []

    def aggregate(rel: str, base: dict) -> None:
        metrics[rel] = base
        language = base["language"]
        if language != "other":
            row = languages.setdefault(language, {
                "name": language, "files": 0, "lines": 0, "types": 0, "methods": 0, "test_files": 0,
            })
            row["files"] += 1
            row["lines"] += base["lines"]
            row["types"] += base["types"]
            row["methods"] += base["methods"]
            row["test_files"] += int(base["test"])
        status = base.get("skipped")
        if status is not None:
            skipped[status] += 1

    with OutlineBatch(root, writable=writable) as outlines:
        for rel in paths:
            path = _source_path(root, rel)
            if path is None:
                unreadable += 1
                continue
            try:
                stat = path.stat()
                size, mtime_ns = stat.st_size, stat.st_mtime_ns
            except OSError:
                unreadable += 1
                continue
            cached = cache.get(rel, size, mtime_ns)
            if cached is not None:
                cached["path"] = _shown(root, rel, repository_name)
                aggregate(rel, cached)
                continue

            if size > MAX_SOURCE_BYTES:
                data, status = None, "large"
            else:
                data, status = _read_with_status(root, rel)
            if data is None and status not in ("binary", "large"):
                unreadable += 1
                continue
            if status == "large":
                lines = []
                line_count = max(1, round(size / ESTIMATED_BYTES_PER_LINE))
            else:
                lines = split_lines(data) if data is not None else []
                line_count = len(lines)
            language = language_of(rel)
            types = methods = 0
            outline_tokens = None
            fresh_persisted = False
            test = _is_test(rel) if language is not None else False
            if language is not None and data is not None:
                try:
                    outline, origin, persisted = outlines.load(root / rel, data)
                    types = sum(member.kind in TYPE_KINDS for member in outline.members)
                    methods = sum(member.kind in METHOD_KINDS for member in outline.members)
                    if persisted:
                        rendered = render_outline(rel, outline, "cached")
                        outline_tokens = len(rendered.encode("utf-8")) // 4
                        fresh_persisted = origin == "fresh"
                except Exception:
                    parse_errors += 1
            base = {
                "path": _shown(root, rel, repository_name),
                "language": language or "other",
                "lines": line_count,
                "types": types,
                "methods": methods,
                "test": test,
                "complexity": indentation_complexity(lines),
                "whole_tokens": size // 4,
                "outline_tokens": outline_tokens,
            }
            if status is not None:
                base["skipped"] = status
            if status == "large":
                base["estimated_lines"] = True
            cache.put(rel, size, mtime_ns, base)
            if fresh_persisted:
                fresh_outline_entries.append((rel, size, mtime_ns))
            aggregate(rel, base)
        if not outlines.flush() and fresh_outline_entries:
            for rel, size, mtime_ns in fresh_outline_entries:
                metrics[rel]["outline_tokens"] = None
                cache.put(rel, size, mtime_ns, metrics[rel])

    if save_store:
        cache.save()
    if cache_stats is not None:
        cache_stats.update({"hits": cache.hits, "misses": cache.misses, "writable": writable})
    return metrics, sorted(languages.values(), key=lambda row: row["name"]), unreadable, parse_errors, skipped


def _reading_cost(metrics: dict[str, dict]) -> dict:
    """Estimate whole-file and cached-outline context cost, retaining unknown outlines as unknown."""
    files = []
    for base in metrics.values():
        outline = base["outline_tokens"]
        files.append({
            "path": base["path"],
            "whole_tokens": base["whole_tokens"],
            "outline_tokens": outline,
            "saved_tokens": base["whole_tokens"] - outline if outline is not None else None,
        })
    files.sort(key=lambda row: (-row["whole_tokens"], row["path"]))
    known = [row for row in files if row["outline_tokens"] is not None]
    return {
        "files": files,
        "totals": {
            "whole_tokens": sum(row["whole_tokens"] for row in files),
            "outline_tokens": sum(row["outline_tokens"] for row in known),
            "saved_tokens": sum(row["saved_tokens"] for row in known),
        },
        "coverage": {
            "files": len(files),
            "known_outlines": len(known),
            "unknown_outlines": len(files) - len(known),
        },
    }


def _history_by_file(commits: list[dict]):
    changes: Counter[str] = Counter()
    added: Counter[str] = Counter()
    deleted: Counter[str] = Counter()
    last_changed: dict[str, str] = {}
    author_added: dict[str, Counter[str]] = defaultdict(Counter)
    author_commits: dict[str, Counter[str]] = defaultdict(Counter)
    for commit in commits:
        seen = set()
        for entry in commit["files"]:
            path = entry["path"]
            if path not in seen:
                changes[path] += 1
                author_commits[path][commit["author"]] += 1
                seen.add(path)
            added[path] += entry["added"] or 0
            deleted[path] += entry["deleted"] or 0
            author_added[path][commit["author"]] += entry["added"] or 0
            last_changed.setdefault(path, commit["date"][:10])
    return changes, added, deleted, last_changed, author_added, author_commits


def _labels(commits: list[dict], no_names: bool) -> dict[str, str]:
    if not no_names:
        return {}
    counts = Counter(commit["author"] for commit in commits)
    ordered = sorted(counts, key=lambda name: (-counts[name], name))
    return {name: f"dev {index}" for index, name in enumerate(ordered, 1)}


def _author(name: str, labels: dict[str, str]) -> str:
    return labels.get(name, name)


def _age(last_changed: str | None, now: datetime) -> float | None:
    if last_changed is None:
        return None
    changed = datetime.strptime(last_changed, "%Y-%m-%d").date()
    return round(max(0, (now.date() - changed).days) / 30.4375, 1)


def _public_file(root: Path, rel: str, base: dict, changes, added, deleted, last_changed, now: datetime) -> dict:
    return {
        **base,
        "changes": changes[rel],
        "added": added[rel],
        "deleted": deleted[rel],
        "hotspot": changes[rel] * base["complexity"],
        "last_changed": last_changed.get(rel),
        "age_months": _age(last_changed.get(rel), now),
    }


def _java_edges(root: Path, wanted: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Read existing Java import/use edges, if an index already exists; never build one."""
    if not wanted or not any(a.endswith(".java") or b.endswith(".java") for a, b in wanted):
        return set()
    try:
        from ..filedeps import DepGraph
        from ..symindex import open_index_read_only

        index = open_index_read_only(root)
        if index is None:
            return set()
        try:
            graph = DepGraph(index, root)
            edges = set()
            for a, b in wanted:
                for source, target in ((a, b), (b, a)):
                    fid = graph.find(source)
                    if fid is None:
                        continue
                    result = graph.deps(fid)
                    if any(graph.paths.get(other) == target for other in result.edges):
                        edges.add((source, target))
            return edges
        finally:
            index.close()
    except Exception:
        return set()


def _names_other(root: Path, source: str, target: str, text_cache: dict[str, str | None] | None = None) -> bool:
    stem = Path(target).stem
    if not stem:
        return False
    if text_cache is not None and source in text_cache:
        text = text_cache[source]
    else:
        data = _read(root, source)
        text = None if data is None else data.decode("utf-8", errors="replace")
        if text_cache is not None:
            text_cache[source] = text
    if text is None:
        return False
    return re.search(rf"(?<![\w$]){re.escape(stem)}(?![\w$])", text) is not None


def _coupling(
    root: Path, commits: list[dict], top: int | None, repository_name: str | None = None,
    *, known_java_edges: set[tuple[str, str]] | None = None,
) -> list[dict]:
    changes: Counter[str] = Counter()
    shared: Counter[tuple[str, str]] = Counter()
    for commit in commits:
        paths = sorted({entry["path"] for entry in commit["files"]})
        if len(paths) > 30:
            continue
        changes.update(paths)
        shared.update(combinations(paths, 2))
    candidates = []
    for (a, b), count in shared.items():
        degree = count / min(changes[a], changes[b])
        if count >= 5 and degree >= 0.5:
            candidates.append((a, b, count, degree))
    candidates.sort(key=lambda row: (-row[2], -row[3], row[0], row[1]))
    candidates = _limit(candidates, top)
    if known_java_edges is not None:
        known = known_java_edges
    else:
        known = _java_edges(root, {(a, b) for a, b, _count, _degree in candidates})
    text_cache: dict[str, str | None] = {}
    rows = []
    for a, b, count, degree in candidates:
        hidden = ((a, b) not in known and (b, a) not in known
                  and not _names_other(root, a, b, text_cache) and not _names_other(root, b, a, text_cache))
        rows.append({
            "a": _shown(root, a, repository_name),
            "b": _shown(root, b, repository_name),
            "shared": count,
            "degree": round(degree, 4),
            "hidden": hidden,
            "label": "inferred from history" if hidden else "change coupling",
        })
    return rows


def _knowledge(
    root: Path,
    metrics: dict[str, dict],
    commits: list[dict],
    author_added,
    author_commits,
    changes,
    last_changed,
    labels: dict[str, str],
    now: datetime,
    inactive_days: int,
    top: int | None,
    repository_name: str | None = None,
) -> tuple[dict, list[dict]]:
    cutoff = (now - timedelta(days=inactive_days)).date()
    active = {commit["author"] for commit in commits if commit["date"][:10] >= cutoff.isoformat()}
    rows = []
    row_folders: dict[str, str] = {}
    folder_added: dict[str, Counter[str]] = defaultdict(Counter)
    folder_commits: dict[str, Counter[str]] = defaultdict(Counter)
    for rel, base in metrics.items():
        added_counts = author_added[rel]
        commit_counts = author_commits[rel]
        candidates = set(added_counts) | set(commit_counts)
        if not candidates:
            continue
        main = sorted(candidates, key=lambda name: (-added_counts[name], -commit_counts[name], name))[0]
        total_added = sum(added_counts.values())
        if total_added:
            share = added_counts[main] / total_added
        else:
            share = commit_counts[main] / max(1, changes[rel])
        loss = main not in active
        rows.append({
            "path": base["path"],
            "language": base["language"],
            "lines": base["lines"],
            "main_author": _author(main, labels),
            "share": round(share, 4),
            "knowledge_loss": loss,
            "last_changed": last_changed.get(rel),
        })
        folder = rel.split("/", 1)[0] if "/" in rel else "."
        row_folders[base["path"]] = folder
        folder_added[folder].update(added_counts)
        folder_commits[folder].update(commit_counts)
    rows.sort(key=lambda row: (not row["knowledge_loss"], row["share"], row["path"]))
    folders = []
    for folder in sorted(set(folder_added) | set(folder_commits)):
        added_counts = folder_added[folder]
        commit_counts = folder_commits[folder]
        candidates = set(added_counts) | set(commit_counts)
        main = sorted(candidates, key=lambda name: (-added_counts[name], -commit_counts[name], name))[0]
        total_added = sum(added_counts.values())
        if total_added:
            share = added_counts[main] / total_added
        else:
            share = commit_counts[main] / max(1, sum(commit_counts.values()))
        folder_rows = [row for row in rows if row_folders[row["path"]] == folder]
        ownership = added_counts if sum(added_counts.values()) else commit_counts
        ordered_ownership = sorted(ownership, key=lambda name: (-ownership[name], name))
        total_ownership = sum(ownership.values())
        covered = 0
        bus_factor = 0
        for name in ordered_ownership:
            covered += ownership[name]
            bus_factor += 1
            if covered >= total_ownership / 2:
                break
        folders.append({
            "path": _shown(root, folder, repository_name),
            "label": "(root)" if folder == "." else folder,
            "files": len(folder_rows),
            "main_author": _author(main, labels),
            "share": round(share, 4),
            "author_shares": [{"author": _author(name, labels),
                               "share": round(ownership[name] / max(1, total_ownership), 4)}
                              for name in ordered_ownership],
            "bus_factor": bus_factor,
            "knowledge_loss_files": sum(row["knowledge_loss"] for row in folder_rows),
        })
    return {
        "inactive_days": inactive_days,
        "files": _limit(rows, top),
        "folders": folders,
        "loss_files": sum(row["knowledge_loss"] for row in rows),
    }, rows


def _activity(commits: list[dict], labels: dict[str, str], now: datetime) -> tuple[dict, dict]:
    weeks: Counter[str] = Counter()
    for commit in commits:
        stamp = datetime.fromisoformat(commit["date"])
        monday = stamp.date() - timedelta(days=stamp.weekday())
        weeks[monday.isoformat()] += 1

    def contributor_rows(selected: list[dict]) -> list[dict]:
        contributors: dict[str, Counter[str]] = defaultdict(Counter)
        for commit in selected:
            contributors[commit["author"]]["commits"] += 1
            contributors[commit["author"]]["lines"] += sum(
                (entry["added"] or 0) + (entry["deleted"] or 0) for entry in commit["files"]
            )
        rows = [{
            "author": _author(name, labels),
            "commits": counts["commits"],
            "lines_changed": counts["lines"],
        } for name, counts in contributors.items()]
        rows.sort(key=lambda row: (-row["commits"], -row["lines_changed"], row["author"]))
        return rows

    cut30 = (now - timedelta(days=30)).date().isoformat()
    cut90 = (now - timedelta(days=90)).date().isoformat()
    cut365 = (now - timedelta(days=365)).date().isoformat()
    all_contributors = contributor_rows(commits)
    activity = {
        "weeks": [{"week": week, "commits": weeks[week]} for week in sorted(weeks)],
        "contributors": all_contributors,
        "contributors_by_range": {
            "90d": contributor_rows([c for c in commits if c["date"][:10] >= cut90]),
            "1y": contributor_rows([c for c in commits if c["date"][:10] >= cut365]),
            "all": all_contributors,
        },
    }
    totals = {
        "active_developers_30": len({c["author"] for c in commits if c["date"][:10] >= cut30}),
        "active_developers_90": len({c["author"] for c in commits if c["date"][:10] >= cut90}),
    }
    return activity, totals


def _week_key(stamp: str) -> str:
    date = datetime.fromisoformat(stamp)
    return (date.date() - timedelta(days=date.weekday())).isoformat()


def _recent(
    root: Path, commits: list[dict], labels: dict[str, str], repository_name: str | None = None,
) -> list[dict]:
    rows = []
    for commit in commits[:RECENT_COMMITS]:
        paths = sorted({entry["path"] for entry in commit["files"]})
        rows.append({
            "hash": commit["hash"],
            "date": commit["date"],
            "author": _author(commit["author"], labels),
            "subject": commit["subject"][:100],
            "files": [_shown(root, path, repository_name) for path in paths[:30]],
            "files_omitted": max(0, len(paths) - 30),
        })
    return rows


def _build_facts(root: Path, repository_name: str | None = None) -> tuple[dict, int]:
    from .. import buildinfo, coords

    problems: list[str] = []
    systems = buildinfo.detect_systems(root, problems)
    modules = buildinfo.detect_modules(root, problems)
    project = coords.build_project(root)
    dependencies = [] if project is None else [{
        "kind": dep.kind,
        "name": f"{dep.group}:{dep.artifact}" if dep.kind in ("maven", "gradle") else dep.artifact,
        "version": dep.version,
        "scope": dep.scope,
    } for dep in project.dependencies]
    dependencies.sort(key=lambda row: (row["kind"], row["name"], row["version"], row["scope"]))
    facts = {
        "systems": [{"name": system.name,
                     "files": [_shown(root, path, repository_name) for path in sorted(system.files)]}
                    for system in sorted(systems, key=lambda row: row.name)],
        "modules": [{"path": _shown(root, module.path, repository_name), "name": module.name,
                     "depends_on": sorted(module.depends_on)}
                    for module in sorted(modules, key=lambda row: (row.path, row.name))],
        "dependencies": dependencies,
    }
    return facts, len(problems)


def _savings(root: Path) -> dict | None:
    from ..commands.stats import _row, _saved
    from ..stats import read_entries

    entries, bad = read_entries(root)
    if not entries:
        return {"answers": 0, "rows": [], "tokens_not_read": 0, "bad_lines": bad} if bad else None
    groups: dict[tuple[str, str], list[dict]] = {}
    for entry in entries:
        groups.setdefault((entry["command"], entry["surface"]), []).append(entry)
    rows = [_row(f"{command}  {surface}", group)
            for (command, surface), group in sorted(groups.items())]
    rows.append(_row("total  all", entries))
    return {
        "answers": len(entries),
        "rows": rows,
        "tokens_not_read": sum(_saved(entry) for entry in entries) // 4,
        "bad_lines": bad,
    }


def _age_facts(public: list[dict], top: int | None) -> dict:
    counts: Counter[str] = Counter()
    unknown = 0
    for row in public:
        months = row["age_months"]
        if months is None:
            unknown += 1
            continue
        for ceiling, label in AGE_BUCKETS:
            if ceiling is None or months < ceiling:
                counts[label] += 1
                break
    ordered = sorted(public, key=lambda row: (
        -(row["age_months"] if row["age_months"] is not None else -1), row["path"]
    ))
    minimal = [{key: row[key] for key in ("path", "language", "lines", "last_changed", "age_months")}
               for row in _limit(ordered, top)]
    buckets = [{"label": label, "count": counts[label]} for _ceiling, label in AGE_BUCKETS]
    if unknown:
        buckets.append({"label": "unknown", "count": unknown})
    return {"buckets": buckets, "oldest": minimal}


def _file_facts(
    commits: list[dict],
    metrics: dict[str, dict],
    public: list[dict],
    knowledge_rows: list[dict],
    author_added,
    author_commits,
    labels: dict[str, str],
    contributor_rows: list[dict],
) -> tuple[dict, list[dict], list[str]]:
    """Compact full-population data for filtering; verbose top-N rows are only for tables."""
    historical = {entry["path"] for commit in commits for entry in commit["files"]}
    paths = sorted(set(metrics) | historical)
    path_indexes = {path: index for index, path in enumerate(paths)}
    language_names = sorted({language_of(path) or "other" for path in paths})
    language_indexes = {name: index for index, name in enumerate(language_names)}
    path_languages = [language_indexes[language_of(path) or "other"] for path in paths]
    authors = [row["author"] for row in contributor_rows]
    author_indexes = {name: index for index, name in enumerate(authors)}
    public_by_path = {row["path"]: row for row in public}
    knowledge_by_path = {row["path"]: row for row in knowledge_rows}
    rows = []
    ownership = []
    for rel in sorted(metrics):
        base = public_by_path[metrics[rel]["path"]]
        known = knowledge_by_path.get(base["path"])
        main_author = known["main_author"] if known else None
        rows.append([
            path_indexes[rel], language_indexes[base["language"]], base["age_months"], base["lines"],
            base["types"], base["methods"], int(base["test"]), base["complexity"], base["changes"],
            base["hotspot"], author_indexes.get(main_author, -1), known["share"] if known else 0,
            int(known["knowledge_loss"]) if known else 0,
        ])
        added_counts = author_added[rel]
        commit_counts = author_commits[rel]
        weights = added_counts if sum(added_counts.values()) else commit_counts
        for name, weight in weights.items():
            if weight:
                ownership.append([path_indexes[rel], author_indexes[_author(name, labels)], weight])
    ownership.sort(key=lambda row: (row[0], row[1]))

    week_keys = sorted({_week_key(commit["date"]) for commit in commits})
    week_indexes = {week: index for index, week in enumerate(week_keys)}
    events = []
    for commit in commits:
        changed: dict[str, int] = defaultdict(int)
        for entry in commit["files"]:
            changed[entry["path"]] += (entry["added"] or 0) + (entry["deleted"] or 0)
        files = [[path_indexes[path], changed[path]] for path in sorted(changed)]
        events.append([
            week_indexes[_week_key(commit["date"])],
            author_indexes[_author(commit["author"], labels)],
            files,
            commit["date"],
        ])
    return {
        "paths": paths,
        "path_languages": path_languages,
        "languages": language_names,
        "authors": authors,
        "rows": rows,
        "ownership": ownership,
    }, events, week_keys


def build_facts(
    root: Path,
    *,
    now: datetime | str | None = None,
    since: str | None = None,
    top: int | None = 50,
    no_names: bool = False,
    inactive_days: int = 180,
    cap: int = DEFAULT_HISTORY_CAP,
    graph: bool = False,
    history_snapshot: tuple[list[dict], str, bool, bool] | None = None,
    labels: dict[str, str] | None = None,
    cache_writable: bool = True,
    repository_name: str | None = None,
    trends: bool = False,
    blob_budget: dict | None = None,
) -> dict:
    """Build the single dictionary consumed by every insights view.

    ``now`` is injectable, ``top=None`` retains every row for a text view, and all lists have a
    deterministic order. ``graph`` is opt-in here so existing text views never build a writable
    index; the report command enables it unless ``--no-graph`` is given. No returned value contains
    an absolute local path or an author email.
    """
    root = Path(root).resolve()
    now = _now(now)
    since = validate_since(since)
    if inactive_days < 1:
        raise DxError("--inactive-days must be 1 or more")
    if top is not None and top < 1:
        raise DxError("--top must be 1 or more")
    if history_snapshot is None:
        history_snapshot = load_history_snapshot(root, since=since, cap=cap, writable=cache_writable)
    commits, origin, shallow, capped = history_snapshot
    paths = list_repository_files(root)
    source_cache: dict = {}
    from .metrics_cache import MetricsCache

    metrics_store = MetricsCache(root, writable=cache_writable)
    metrics, languages, unreadable, parse_errors, skipped = _source_metrics(
        root, paths, writable=cache_writable, repository_name=repository_name, cache_stats=source_cache,
        store=metrics_store, save_store=False,
    )
    changes, added, deleted, last_changed, author_added, author_commits = _history_by_file(commits)
    labels = _labels(commits, no_names) if labels is None else (labels if no_names else {})
    activity, active = _activity(commits, labels, now)

    public_rows = [_public_file(root, rel, base, changes, added, deleted, last_changed, now)
                   for rel, base in metrics.items()]
    hotspot_rows = [row for row in public_rows if row["changes"]]
    hotspot_rows.sort(key=lambda row: (-row["hotspot"], -row["changes"], row["path"]))
    precomputed_graph = None
    known_java_edges = None
    known_clean: set[str] = set()
    if graph:
        from .graph import collect_graph_edges

        present_languages = {base["language"] for base in metrics.values()}
        precomputed_graph = collect_graph_edges(
            root, present_languages, writable=cache_writable, metrics_cache=metrics_store,
        )
        known_java_edges = {(s, t) for s, t, lang in precomputed_graph[0] if lang == "java"}
        if cache_writable:
            known_clean = set(precomputed_graph[1])
    coupling = _coupling(root, commits, None, repository_name, known_java_edges=known_java_edges)
    from .behaviour import coupling_sums

    trend_facts, trend_notes = None, []
    if trends:
        from .trends import build_complexity_trends

        trend_facts, trend_notes = build_complexity_trends(
            root, commits, hotspot_rows, blob_budget=blob_budget, persistent_cache=metrics_store,
        )
    knowledge, knowledge_rows = _knowledge(
        root, metrics, commits, author_added, author_commits, changes,
        last_changed, labels, now, inactive_days, top, repository_name,
    )
    knowledge_by_path = {row["path"]: row for row in knowledge_rows}
    for row in public_rows:
        known = knowledge_by_path.get(row["path"])
        if known is not None:
            row.update({key: known[key] for key in ("main_author", "share", "knowledge_loss")})
    files, events, week_keys = _file_facts(
        commits, metrics, public_rows, knowledge_rows, author_added, author_commits,
        labels, activity["contributors"],
    )
    activity["events"] = events
    activity["week_keys"] = week_keys
    if graph:
        from .graph import build_graph

        graph_facts, graph_notes = build_graph(
            root, metrics, public_rows, coupling, files,
            writable=cache_writable, repository_name=repository_name,
            metrics_cache=metrics_store, precomputed=precomputed_graph,
        )
    else:
        from .graph import disabled_graph

        graph_facts, graph_notes = disabled_graph(), []
    metrics_store.save()
    # Read store timestamps only after any requested graph build, so the header reflects new indexes.
    index = _index_facts(root, known_clean=known_clean)
    build, build_problems = _build_facts(root, repository_name)
    first = min((commit["date"][:10] for commit in commits), default=None)
    last = max((commit["date"][:10] for commit in commits), default=None)
    notes = [RENAMES_NOTE, *graph_notes, *trend_notes]
    if not cache_writable:
        notes.append("Read-only network repository: history and outline caches were not written; misses were computed in memory.")
    if capped:
        notes.append(f"History capped at the last {cap:,} commits; earlier changes are left out.")
    if since:
        notes.append(f"History starts at --since {since}.")
    if shallow:
        notes.append("The clone is shallow; only its available history is included.")
    if unreadable:
        notes.append(f"{unreadable} file(s) could not be read and were left out.")
    if skipped["binary"]:
        notes.append(f"{skipped['binary']} binary file(s) were left out of line and complexity metrics.")
    if skipped["large"]:
        notes.append(
            f"{skipped['large']} file(s) over 256 KB were not read; line counts are estimates at about "
            f"{ESTIMATED_BYTES_PER_LINE} bytes per line and complexity is unavailable."
        )
    if source_cache:
        notes.append(
            f"Per-file metrics cache: {source_cache['hits']} unchanged file(s) reused without opening; "
            f"{source_cache['misses']} file(s) needed stat-keyed cache misses."
        )
    if parse_errors:
        notes.append(f"{parse_errors} source file(s) could not be outlined; line and history facts remain.")
    if build_problems:
        notes.append(f"{build_problems} build file(s) could not be read completely.")

    if repository_name is not None:
        # Multi-repository consumers never need to reinterpret a bare relative path. The single-repo
        # schema remains unchanged; graph and activity indexes were already derived above.
        files["paths"] = [_shown(root, path, repository_name) for path in files["paths"]]
    facts = {
        "schema": 1,
        "repository": {
            "name": repository_name or root.name,
            "generated_at": now.isoformat(),
            "first_commit": first,
            "last_commit": last,
            "commit_count": len(commits),
        },
        "source_cache": source_cache,
        "history": {
            "origin": origin,
            "shallow": shallow,
            "capped": capped,
            "cap": cap,
            "since": since,
            "cache_writable": cache_writable,
        },
        "index": index,
        "totals": {
            "files": len(metrics),
            "lines": sum(row["lines"] for row in metrics.values()),
            "types": sum(row["types"] for row in metrics.values()),
            "methods": sum(row["methods"] for row in metrics.values()),
            "test_files": sum(row["test"] for row in metrics.values()),
            **active,
        },
        "languages": languages,
        "files": files,
        "reading_cost": _reading_cost(metrics),
        "activity": activity,
        "hotspots": _limit(hotspot_rows, top),
        "complexity_trends": trend_facts,
        "graph": graph_facts,
        "coupling": coupling,
        "coupling_sums": coupling_sums(coupling),
        "coupling_table": _limit(coupling, top),
        "code_age": _age_facts(public_rows, top),
        "knowledge": knowledge,
        "recent_commits": _recent(root, commits, labels, repository_name),
        "build": build,
        "savings": _savings(root),
        "notes": notes,
        "no_names": no_names,
    }
    # A cheap guard for the public contract: this also catches accidental Path objects immediately.
    json.dumps(facts, ensure_ascii=True)
    return facts
