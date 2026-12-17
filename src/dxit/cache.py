"""Content-hash outline cache in <repo root>/.dixit/cache.<key8>.sqlite (one file per dx version).

Each dx version writes its own file, keyed on a hash of dx's own outline code, so two versions
(a plugin and a CLI, say) keep their caches instead of evicting each other's entries. Files of
other versions are pruned after OLD_STORE_SECONDS, the way the other stores do.

A second process that holds the write lock for over BUILD_WAIT seconds is not waited on forever:
the outline is parsed and returned from memory, and the cache is left for the next call. Never raises.
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from . import java_outline, model
from .common import find_repo_root
from .java_outline import parse_java
from .languages import language_of, outliner_module, parse_source
from .model import Outline
from .symindex import _store_name, prune_old_stores

SCHEMA_VERSION = "1"
BUILD_WAIT = 5.0  # seconds to wait for another dx writing the cache before answering from memory
CACHE_PREFIX = "cache"


def parser_hash(outliner=java_outline) -> str:
    """SHA-256 over the contents of the outline parser (java_outline.py by default) and model.py,
    so a parser change is a cache miss."""
    h = hashlib.sha256()
    for mod in (outliner, *getattr(outliner, "PARSER_MODULES", ()), model):
        h.update(Path(mod.__file__).read_bytes() + b"\0")
    return h.hexdigest()


_PARSER_HASH = parser_hash()  # once per process (Java)
_OTHER_HASHES: dict[str, str] = {}  # parser module name -> hash, for the other languages


@lru_cache(maxsize=1)
def _version() -> str:
    """A hash of dx's own outline code, once per process: a changed build writes a new cache file.
    Reads the source files' bytes only (no imports, no package metadata), so it costs a few ms on the
    hook path. (The key inside each entry still names the parser of each language.)"""
    h = hashlib.sha256()
    package = Path(__file__).parent
    for path in sorted([*package.glob("*_outline.py"), package / "model.py", package / "languages.py",
                        Path(__file__)]):
        try:
            h.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
        except OSError:
            h.update(path.name.encode() + b"\0?\0")
    return f"{SCHEMA_VERSION}:{h.hexdigest()}"


def db_path(root: Path) -> Path:
    """The outline cache file of this dx version."""
    return Path(root) / ".dixit" / _store_name(CACHE_PREFIX, _version())


def _parser_hash_of(file: Path) -> str:
    outliner = outliner_module(file)
    if outliner is java_outline:
        return _PARSER_HASH
    if outliner.__name__ not in _OTHER_HASHES:
        _OTHER_HASHES[outliner.__name__] = parser_hash(outliner)
    return _OTHER_HASHES[outliner.__name__]


def _parse(file: Path, data: bytes) -> Outline:
    """The outline of `data` by the extension of `file` (Java through this module's parse_java)."""
    return parse_java(data) if language_of(file) in ("java", None) else parse_source(file, data)


def repo_root(file: Path) -> Path | None:
    return find_repo_root(file)


def _read(db: Path, key: str) -> Outline | None:
    with closing(sqlite3.connect(db, timeout=BUILD_WAIT)) as con:
        try:
            row = con.execute("SELECT outline FROM outlines WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):
                return None  # a fresh cache (or one another dx is still building)
            raise
    return Outline.from_json(row[0]) if row else None


def _write(db: Path, key: str, outline: Outline) -> None:
    folder = db.parent
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_bytes(b"*\n")
    with closing(sqlite3.connect(db, timeout=BUILD_WAIT)) as con:
        con.execute("CREATE TABLE IF NOT EXISTS outlines (key TEXT PRIMARY KEY, outline TEXT NOT NULL)")
        con.execute("INSERT OR REPLACE INTO outlines (key, outline) VALUES (?, ?)", (key, outline.to_json()))
        con.commit()


def _remove(db: Path) -> None:
    for path in (db, Path(f"{db}-journal"), Path(f"{db}-wal"), Path(f"{db}-shm")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def load_outline(file: Path, data: bytes | None = None) -> tuple[Outline, str]:
    if data is None:
        data = file.read_bytes()
    root = repo_root(file)
    if root is None:
        return _parse(file, data), "fresh"
    db = db_path(root)
    prune_old_stores(db.parent, CACHE_PREFIX, db.name)
    key = f"{hashlib.sha256(data).hexdigest()}:{SCHEMA_VERSION}:{file.suffix.lower()}:{_parser_hash_of(file)}"
    locked = False
    try:
        cached = _read(db, key)
        if cached is not None:
            return cached, "cached"
    except sqlite3.OperationalError as e:
        if "locked" in str(e).lower() or "busy" in str(e).lower():
            locked = True  # another dx is writing: answer from memory, do not wait for it again
    except sqlite3.DatabaseError:
        _remove(db)  # corrupt or foreign file: delete it so the write below starts a fresh cache
    except Exception:
        pass
    outline = _parse(file, data)
    if not locked:
        try:
            _write(db, key, outline)
        except Exception:
            pass
    return outline, "fresh"


class OutlineBatch:
    """Batch reader/writer over one repository's outline cache (one SQLite open and one commit).

    Used by ``dx insights`` to avoid opening, pruning, and fsyncing SQLite once per source file.
    Read-only callers never create, repair, or write the store.
    """

    def __init__(self, root: Path, *, writable: bool = True) -> None:
        self.root = Path(root)
        self.writable = writable
        self.db = db_path(self.root)
        self._con: sqlite3.Connection | None = None
        self._has_table = False
        self._locked = False
        self._pending: dict[str, str] = {}
        self.flushed = True

    def __enter__(self) -> "OutlineBatch":
        if self.writable:
            prune_old_stores(self.db.parent, CACHE_PREFIX, self.db.name)
            if self.db.is_file():
                try:
                    self._con = sqlite3.connect(self.db, timeout=BUILD_WAIT)
                    self._has_table = self._con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outlines'"
                    ).fetchone() is not None
                except sqlite3.OperationalError as e:
                    self._close()
                    if "locked" in str(e).lower() or "busy" in str(e).lower():
                        self._locked = True
                except sqlite3.DatabaseError:
                    self._close()
                    _remove(self.db)
                except Exception:
                    self._close()
        else:
            if self.db.is_file():
                try:
                    uri = self.db.resolve().as_uri() + "?mode=ro"
                    self._con = sqlite3.connect(uri, uri=True, timeout=1)
                    self._has_table = self._con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outlines'"
                    ).fetchone() is not None
                except (OSError, ValueError, sqlite3.Error):
                    self._close()
        return self

    def _close(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            except Exception:
                pass
            self._con = None

    def load(self, file: Path, data: bytes) -> tuple[Outline, str, bool]:
        """Return ``(outline, origin, persisted_or_pending)``."""
        key = f"{hashlib.sha256(data).hexdigest()}:{SCHEMA_VERSION}:{file.suffix.lower()}:{_parser_hash_of(file)}"
        if key in self._pending:
            return Outline.from_json(self._pending[key]), "cached", True
        if self._con is not None and self._has_table and not self._locked:
            try:
                row = self._con.execute("SELECT outline FROM outlines WHERE key = ?", (key,)).fetchone()
                if row:
                    return Outline.from_json(row[0]), "cached", True
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    self._locked = True
            except (sqlite3.DatabaseError, ValueError):
                if self.writable:
                    self._close()
                    _remove(self.db)
            except Exception:
                pass
        outline = _parse(file, data)
        if self.writable and not self._locked:
            self._pending[key] = outline.to_json()
            return outline, "fresh", True
        return outline, "fresh", False

    def flush(self) -> bool:
        """Persist buffered outlines in a single SQLite transaction. Never raises."""
        if not self.writable or not self._pending:
            return True
        if self._locked:
            self.flushed = False
            return False
        try:
            if self._con is None:
                folder = self.db.parent
                folder.mkdir(exist_ok=True)
                ignore = folder / ".gitignore"
                if not ignore.exists():
                    ignore.write_bytes(b"*\n")
                self._con = sqlite3.connect(self.db, timeout=BUILD_WAIT)
            self._con.execute("CREATE TABLE IF NOT EXISTS outlines (key TEXT PRIMARY KEY, outline TEXT NOT NULL)")
            self._con.executemany(
                "INSERT OR REPLACE INTO outlines (key, outline) VALUES (?, ?)",
                list(self._pending.items()),
            )
            self._con.commit()
            self._has_table = True
            self._pending.clear()
            self.flushed = True
            return True
        except Exception:
            self.flushed = False
            return False

    def __exit__(self, *_exc) -> None:
        try:
            self.flush()
        finally:
            self._close()
