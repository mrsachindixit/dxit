"""Historical indentation-complexity trends for the highest-ranked hotspot files.

The caller supplies newest-first numstat history and the complete, already ranked hotspot list. Git is
used only for tree metadata and historical blob contents. All mutable caching and read-budget state is
owned by the optional ``blob_budget`` dictionary, so one dictionary can be shared by a portfolio without
introducing process-global state.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..common import GitUnavailable, run_git, split_lines

FILE_LIMIT = 10
SAMPLE_LIMIT = 20
BLOB_READ_CAP = 400
MAX_BLOB_BYTES = 256 * 1024
_CACHE_KEY = "_complexity_by_blob"


def _sample(revisions: list[dict]) -> list[dict]:
    """Choose at most 20 evenly spaced revisions, retaining both chronological endpoints."""
    if len(revisions) <= SAMPLE_LIMIT:
        return revisions
    last = len(revisions) - 1
    return [revisions[round(index * last / (SAMPLE_LIMIT - 1))] for index in range(SAMPLE_LIMIT)]


def _revisions_by_path(history_commits: list[dict]) -> dict[str, list[dict]]:
    """Index revisions oldest to newest, counting a commit once even if it has duplicate file rows."""
    by_path: dict[str, list[dict]] = {}
    for commit in reversed(history_commits):
        seen = set()
        for entry in commit.get("files", []):
            path = entry.get("path")
            if path is not None and path not in seen:
                by_path.setdefault(path, []).append(commit)
                seen.add(path)
    return by_path


def _repository_path(shown: str, revisions: dict[str, list[dict]]) -> str:
    """Remove the public ``repository:`` qualifier while retaining colons inside the file name."""
    if shown in revisions:
        return shown
    _repository, separator, relative = shown.partition(":")
    return relative if separator else shown


def _blob_metadata(root: Path, sha: str, path: str) -> tuple[str, int] | None:
    """Return a historical blob's id and object size without reading its contents."""
    try:
        done = run_git(root, "ls-tree", "-l", "-z", "--full-tree", sha, "--", path)
    except (GitUnavailable, OSError):
        return None
    if done.returncode != 0:
        return None
    for record in done.stdout.split(b"\0"):
        metadata, tab, raw_path = record.partition(b"\t")
        fields = metadata.split()
        if not tab or len(fields) != 4 or fields[1] != b"blob":
            continue
        if raw_path.decode("utf-8", errors="replace") != path:
            continue
        try:
            return fields[2].decode("ascii"), int(fields[3])
        except (UnicodeDecodeError, ValueError):
            return None
    return None


def _batch_metadata(root: Path, specs: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[str, int] | None]:
    """Resolve ``(sha, path)`` metadata in one ``git cat-file --batch-check`` process.

    Paths containing CR/LF cannot be framed line-by-line and fall back to ``ls-tree``.
    """
    results: dict[tuple[str, str], tuple[str, int] | None] = {}
    batch: list[tuple[str, str]] = []
    for key in dict.fromkeys(specs):
        sha, path = key
        if "\n" in path or "\r" in path:
            results[key] = _blob_metadata(root, sha, path)
        else:
            batch.append(key)
    if not batch:
        return results
    payload = "".join(f"{sha}:{path}\n" for sha, path in batch).encode("utf-8", errors="surrogateescape")
    try:
        done = run_git(root, "cat-file", "--batch-check=%(objecttype)\t%(objectname)\t%(objectsize)", input=payload)
    except (GitUnavailable, OSError):
        for key in batch:
            results[key] = None
        return results
    if done.returncode != 0:
        for key in batch:
            results[key] = None
        return results
    lines = done.stdout.splitlines()
    for index, key in enumerate(batch):
        if index >= len(lines):
            results[key] = None
            continue
        parts = lines[index].split(b"\t")
        if len(parts) != 3 or parts[0] != b"blob":
            results[key] = None
            continue
        try:
            results[key] = (parts[1].decode("ascii"), int(parts[2]))
        except (UnicodeDecodeError, ValueError):
            results[key] = None
    return results


def _batch_read_blobs(root: Path, blob_ids: list[str]) -> dict[str, bytes | None]:
    """Read unique blob contents in one ``git cat-file --batch`` process."""
    ordered = list(dict.fromkeys(blob_ids))
    if not ordered:
        return {}
    payload = "".join(f"{blob_id}\n" for blob_id in ordered).encode("ascii")
    try:
        done = run_git(root, "cat-file", "--batch", input=payload)
    except (GitUnavailable, OSError):
        return {blob_id: None for blob_id in ordered}
    if done.returncode != 0:
        return {blob_id: None for blob_id in ordered}
    raw = done.stdout
    offset = 0
    results: dict[str, bytes | None] = {}
    for blob_id in ordered:
        newline = raw.find(b"\n", offset)
        if newline < 0:
            results[blob_id] = None
            break
        header = raw[offset:newline]
        offset = newline + 1
        fields = header.split(b" ")
        if len(fields) != 3 or fields[1] != b"blob":
            results[blob_id] = None
            continue
        try:
            size = int(fields[2])
        except ValueError:
            results[blob_id] = None
            continue
        end = offset + size
        if end > len(raw):
            results[blob_id] = None
            break
        results[blob_id] = raw[offset:end]
        offset = end + 1 if end < len(raw) and raw[end:end + 1] == b"\n" else end
    for blob_id in ordered:
        results.setdefault(blob_id, None)
    return results


def build_complexity_trends(
    root: Path,
    history_commits: list[dict],
    hotspot_rows: list[dict],
    *,
    blob_budget: dict | None = None,
    persistent_cache=None,
) -> tuple[dict, list[str]]:
    """Build JSON-able complexity trends for the first ten full-ranked hotspot rows.

    ``blob_budget`` may be shared across repository calls. Its public counters are cumulative:
    ``blob_reads`` counts cat-file attempts, ``cache_hits`` counts reused blob complexities, and
    ``capped`` records whether the 400-read boundary has omitted an uncached point. The private
    ``_complexity_by_blob`` entry holds the in-memory cache and is never included in the returned facts.
    """
    from .data import indentation_complexity

    budget = {} if blob_budget is None else blob_budget
    budget.setdefault("blob_reads", 0)
    budget.setdefault("cache_hits", 0)
    budget.setdefault("capped", False)
    cache = budget.setdefault(_CACHE_KEY, {})

    revisions = _revisions_by_path(history_commits)
    sampled_rows: list[tuple[str, str, list[dict], list[dict]]] = []
    uncached_specs: list[tuple[str, str]] = []
    memoized_map: dict[tuple[str, str], dict] = {}
    for hotspot in hotspot_rows[:FILE_LIMIT]:
        shown = hotspot["path"]
        path = _repository_path(shown, revisions)
        history = revisions.get(path, [])
        samples = _sample(history)
        sampled_rows.append((shown, path, history, samples))
        for revision in samples:
            key = (revision["hash"], path)
            memoized = persistent_cache.get_revision(key[0], key[1]) if persistent_cache is not None else None
            if memoized is not None:
                memoized_map[key] = memoized
            else:
                uncached_specs.append(key)

    meta_map = _batch_metadata(root, uncached_specs) if uncached_specs else {}

    # Plan blob reads in exact deterministic order so BLOB_READ_CAP and counters match single-read order.
    planned_blobs: list[str] = []
    planned_set: set[str] = set()
    plan: list[tuple[str, list[dict], list[tuple]]] = []
    unreadable = 0
    large = 0
    omitted_by_budget = 0

    for shown, path, history, samples in sampled_rows:
        entries: list[tuple] = []
        for revision in samples:
            sha = revision["hash"]
            key = (sha, path)
            memoized = memoized_map.get(key)
            if memoized is not None:
                if memoized["complexity"] is None:
                    large += 1
                    continue
                cache[memoized["blob_id"]] = memoized["complexity"]
                budget["cache_hits"] += 1
                entries.append(("ready", sha, revision["date"], memoized["complexity"]))
                continue
            metadata = meta_map.get(key)
            if metadata is None:
                unreadable += 1
                continue
            blob_id, size = metadata
            if size > MAX_BLOB_BYTES:
                if persistent_cache is not None:
                    persistent_cache.put_revision(sha, path, blob_id, size, None)
                large += 1
                continue
            if blob_id in cache or blob_id in planned_set:
                budget["cache_hits"] += 1
                entries.append(("blob", sha, path, revision["date"], blob_id, size))
                continue
            if budget["blob_reads"] >= BLOB_READ_CAP:
                budget["capped"] = True
                omitted_by_budget += 1
                continue
            budget["blob_reads"] += 1
            planned_blobs.append(blob_id)
            planned_set.add(blob_id)
            entries.append(("blob", sha, path, revision["date"], blob_id, size))
        plan.append((shown, history, entries))

    fetched = _batch_read_blobs(root, planned_blobs) if planned_blobs else {}
    for blob_id in planned_blobs:
        raw = fetched.get(blob_id)
        if raw is not None:
            cache[blob_id] = indentation_complexity(split_lines(raw))

    files = []
    for shown, history, entries in plan:
        points = []
        for entry in entries:
            if entry[0] == "ready":
                _kind, sha, date, complexity = entry
                points.append({"sha": sha, "date": date, "complexity": complexity})
                continue
            _kind, sha, path, date, blob_id, size = entry
            if blob_id not in cache:
                unreadable += 1
                continue
            complexity = cache[blob_id]
            if persistent_cache is not None:
                persistent_cache.put_revision(sha, path, blob_id, size, complexity)
            points.append({"sha": sha, "date": date, "complexity": complexity})

        first = points[0]["complexity"] if points else None
        last = points[-1]["complexity"] if points else None
        files.append({
            "path": shown,
            "total_revisions": len(history),
            "points": points,
            "first": first,
            "last": last,
            "growing": last > first if first is not None and last is not None else False,
        })

    if persistent_cache is not None:
        persistent_cache.save()
    facts = {
        "sample_limit": SAMPLE_LIMIT,
        "blob_read_cap": BLOB_READ_CAP,
        "blob_reads": budget["blob_reads"],
        "cache_hits": budget["cache_hits"],
        "capped": budget["capped"],
        "files": files,
    }
    notes = [
        f"Complexity trends used {budget['blob_reads']} historical blob read(s) and "
        f"{budget['cache_hits']} blob-cache hit(s); content reads are capped at {BLOB_READ_CAP} "
        "across repositories sharing the budget."
    ]
    if omitted_by_budget:
        notes.append(
            f"Complexity trends reached the {BLOB_READ_CAP}-read cap; "
            f"{omitted_by_budget} uncached sampled point(s) were omitted."
        )
    if large:
        notes.append(f"{large} sampled historical blob(s) over 256 KB were not read.")
    if unreadable:
        notes.append(f"{unreadable} sampled historical blob(s) could not be read and were omitted.")
    json.dumps(facts, ensure_ascii=True)
    return facts, notes
