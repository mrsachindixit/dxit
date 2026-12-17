"""Stat-keyed per-file metric cache for insights reports.

The cache is an optimisation only. A row is reused only when its repository-relative path,
size, nanosecond mtime and dx code hash all match. Read-only network members may read an
existing store but never create, repair or replace one.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ..common import dixit_folder, replace_file

SCHEMA_VERSION = "1"


def _code_hash() -> str:
    digest = hashlib.sha256()
    files = [
        Path(__file__),
        Path(__file__).with_name("data.py"),
        Path(__file__).with_name("trends.py"),
        Path(__file__).with_name("graph.py"),
        Path(__file__).parents[1] / "cache.py",
        Path(__file__).parents[1] / "filedeps.py",
        Path(__file__).parents[1] / "languages.py",
        Path(__file__).parents[1] / "common.py",
        Path(__file__).parents[1] / "commands" / "affected.py",
    ]
    for path in files:
        try:
            digest.update(path.name.encode() + b"\0" + path.read_bytes())
        except OSError:
            digest.update(path.name.encode() + b"\0?")
        digest.update(b"\0")
    return digest.hexdigest()


CODE_HASH = _code_hash()


def db_path(root: Path) -> Path:
    return Path(root) / ".dixit" / f"insights.{CODE_HASH[:8]}.sqlite"


class MetricsCache:
    """Batch-loaded cache; one read and at most one atomic write per report."""

    def __init__(self, root: Path, *, writable: bool = True):
        self.root = Path(root)
        self.writable = writable
        self.rows: dict[tuple[str, int, int], dict] = {}
        self.dirty = False
        self.hits = 0
        self.misses = 0
        self.db = db_path(root)
        try:
            if not self.db.is_file():
                return
            uri = self.db.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as con:
                stored = con.execute(
                    "SELECT path, size, mtime_ns, payload FROM metrics WHERE code_hash = ?",
                    (CODE_HASH,),
                ).fetchall()
            for path, size, mtime_ns, payload in stored:
                value = json.loads(payload)
                if isinstance(value, dict):
                    self.rows[(path, size, mtime_ns)] = value
        except (OSError, ValueError, sqlite3.Error):
            self.rows = {}

    def get(self, path: str, size: int, mtime_ns: int) -> dict | None:
        row = self.rows.get((path, size, mtime_ns))
        if row is None:
            self.misses += 1
            return None
        self.hits += 1
        return dict(row)

    def put(self, path: str, size: int, mtime_ns: int, value: dict) -> None:
        self.rows[(path, size, mtime_ns)] = dict(value)
        self.dirty = True

    def get_revision(self, sha: str, path: str) -> dict | None:
        """Return memoized historical metadata without affecting source-cache counters."""
        value = self.rows.get((f"\0trend:{sha}:{path}", 0, 0))
        return dict(value) if value is not None else None

    def put_revision(self, sha: str, path: str, blob_id: str, size: int, complexity: int | None) -> None:
        """Memoize one immutable revision; read-only callers retain it only in memory."""
        self.put(f"\0trend:{sha}:{path}", 0, 0,
                 {"blob_id": blob_id, "size": size, "complexity": complexity})

    def get_graph_edges(
        self, language: str, index_version: str, refreshed_at: str, file_count: int,
    ) -> set[tuple[str, str, str]] | None:
        """Return cached file-dependency edges when the underlying symbol index snapshot matches."""
        value = self.rows.get((f"\0graph:{language}", file_count, 0))
        if not isinstance(value, dict):
            return None
        if value.get("version") != index_version or value.get("refreshed_at") != refreshed_at:
            return None
        edges = value.get("edges")
        if not isinstance(edges, list):
            return None
        out: set[tuple[str, str, str]] = set()
        for pair in edges:
            if not (isinstance(pair, list) and len(pair) == 2
                    and isinstance(pair[0], str) and isinstance(pair[1], str)):
                return None
            out.add((pair[0], pair[1], language))
        return out

    def put_graph_edges(
        self, language: str, index_version: str, refreshed_at: str, file_count: int,
        edges: set[tuple[str, str, str]],
    ) -> None:
        """Memoize file-dependency edges for one symbol-index snapshot."""
        prefix = f"\0graph:{language}"
        stale = [key for key in self.rows if key[0] == prefix and key[1] != file_count]
        for key in stale:
            self.rows.pop(key, None)
        pairs = sorted([source, target] for source, target, _lang in edges)
        self.put(prefix, file_count, 0, {
            "version": index_version,
            "refreshed_at": refreshed_at,
            "edges": pairs,
        })

    def save(self) -> None:
        if not self.writable or not self.dirty:
            return
        try:
            with closing(sqlite3.connect(":memory:")) as con:
                con.execute(
                    "CREATE TABLE metrics (path TEXT NOT NULL, size INTEGER NOT NULL, "
                    "mtime_ns INTEGER NOT NULL, code_hash TEXT NOT NULL, payload TEXT NOT NULL, "
                    "PRIMARY KEY (path, size, mtime_ns, code_hash))"
                )
                con.executemany(
                    "INSERT INTO metrics (path, size, mtime_ns, code_hash, payload) VALUES (?, ?, ?, ?, ?)",
                    [(path, size, mtime_ns, CODE_HASH, json.dumps(value, ensure_ascii=True))
                     for (path, size, mtime_ns), value in sorted(self.rows.items())],
                )
                con.commit()
                data = con.serialize()
            dixit_folder(self.root)
            replace_file(self.db, data)
            self.dirty = False
        except Exception:
            # A locked, read-only or full cache must never prevent a report from being built.
            pass
