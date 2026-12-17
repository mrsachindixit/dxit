"""Cross-file Java symbol index in <root>/.dixit/index.<key8>.sqlite (one file per dx version).

Interface (other modules use only this):

    with open_index(root) as index:        # root: the repo root (or the folder indexed)
        stats = index.refresh()            # RefreshStats; brings the index up to date
        index.definitions("abbreviate")    # list[Definition], sorted by path then start line
        index.definitions()                # every definition, same order
        index.references("abbreviate")     # list[Reference], sorted by path then line
        index.files()                      # list[str], every indexed path, sorted
        index.file_info("src/A.java")      # FileInfo(path, package, imports) or None

For a repository dx must not write (one reached through another repository's links):

    index = open_index_read_only(root)     # None when there is no index this dx can read
    index.pending_changes()                # files changed, added or removed since its last refresh
    index.definitions(...), ...            # the same accessors; never call refresh()

`refresh()` is cheap when little changed: a file whose size and modified time
are unchanged, and whose modified time is more than 2 s older than the start of
the previous writing refresh (`refreshed_at`), is skipped; otherwise its SHA-256
decides (git's rule for racy timestamps). Call it before querying.
`RefreshStats.origin` is `built` when the index was created from empty (no index
yet, a new version key, or `rebuild=True`), `cached` when nothing changed,
`refreshed N` otherwise.

Refresh first compares the files with the stored state without a lock. When no
file's content changed it writes nothing (`cached`); files whose modified time
moved but whose content did not, and files inside the racy window, are then
simply re-hashed on every query until the next writing refresh. When something
changed it takes `BEGIN IMMEDIATE`, reads the stored state again under the lock
(another process may just have done the work), re-parses changed files, removes
deleted ones, adds new ones and records `refreshed_at`. A build (no index yet, a
new version key, `rebuild=True`) drops, recreates and fills the tables in one
transaction, so other processes keep answering from the old index meanwhile.

Remaining risk: a tool that rewrites a file with the same size and then
restores an old modified time (archive extraction, `cp -p`, `rsync -t`) is not
seen. `dx index --rebuild` (or `open_index(root, rebuild=True)`) cures it.

Degraded answers set `RefreshStats.note` (one line, "" otherwise); every command prints it through
`answer_status(stats)`, which also gives the header's origin field:
- another process holds the write lock for over BUSY_TIMEOUT seconds: the answer
  comes from the last committed state (NOTE_BUSY); with no committed state it
  waits BUILD_WAIT for the builder, then parses the whole repo in memory
  (NOTE_BUSY_MEMORY) instead of failing;
- the index file cannot be written and something changed: the stored index is
  copied into memory and only the changed files are parsed (NOTE_READ_ONLY);
- no index file can be opened at all: the whole repo is parsed in memory
  (NOTE_NO_FILE).

Files of another dx version (`index.<key8>.sqlite`) are kept for 7 days after
their last write, so alternating versions keep their own caches instead of
rebuilding each other on every call.

The file list is `git ls-files` (tracked plus untracked, not ignored) when the
root is a git repo, otherwise a walk that skips folders named `.*`, `target`,
`build`, `out` and `node_modules`. Paths are relative to the root, with `/`.

A Definition is a member of the outline (`java_outline.parse_java`) except
initializers: kind is class | interface | enum | record | annotation | method |
constructor | field | enum_constant. `container` is the dotted names of the
enclosing types ("" at top level). `fqn` is package.container.name for a type
and package.container#name for a member. A Reference is one line of one file
holding an `identifier` or `type_identifier` node with that text (so comments
and strings are not indexed), leaving out the line where a definition of that
name declares its name; `enclosing` is the name of the innermost definition
whose line range holds the line, or "" when none does.

Tables (SCHEMA_VERSION 1):

    meta(key TEXT PRIMARY KEY, value TEXT)  -- 'version' = schema version, hash of the parser
                                            -- sources and tree-sitter versions;
                                            -- 'refreshed_at' = start of the last writing
                                            -- refresh (ns)
    files(id INTEGER PRIMARY KEY, path TEXT UNIQUE, size INT, mtime_ns INT,
          hash TEXT, partial INT, package TEXT)
    defs(file_id INT, name TEXT, kind TEXT, signature TEXT, container TEXT,
         start_line INT, end_line INT)
    occs(name TEXT, file_id INT, line INT, decl INT)  -- one row per identifier and line;
                                                       -- decl = 1 on a definition's name line
    imports(file_id INT, name TEXT, static INT, wildcard INT, line INT)
                                                       -- name as written, `.*` kept

Each dx version has its own file, so a version never sees another's schema. A
corrupt file is deleted and rebuilt. An explicit rebuild that cannot replace the
old index raises DxError.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .common import DxError, GitUnavailable, run_git

SCHEMA_VERSION = "1"
BUSY_TIMEOUT = 120  # seconds to wait for another process's write (a cold build of a mid-size repo)
BUILD_WAIT = 5.0  # seconds to wait for another dx that is building an index that does not exist yet
OLD_STORE_SECONDS = 7 * 24 * 3600  # another dx version's index is kept this long after its last write
RACY_MARGIN_NS = 2_000_000_000
TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation"})
SKIP_DIRS = frozenset({"target", "build", "out", "node_modules"})
_BOM = b"\xef\xbb\xbf"

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL, hash TEXT NOT NULL, partial INTEGER NOT NULL,
                    package TEXT NOT NULL);
CREATE TABLE defs (file_id INTEGER NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
                   signature TEXT NOT NULL, container TEXT NOT NULL,
                   start_line INTEGER NOT NULL, end_line INTEGER NOT NULL);
CREATE INDEX defs_name ON defs (name);
CREATE INDEX defs_file ON defs (file_id, start_line);
CREATE TABLE occs (name TEXT NOT NULL, file_id INTEGER NOT NULL, line INTEGER NOT NULL,
                   decl INTEGER NOT NULL, PRIMARY KEY (name, file_id, line)) WITHOUT ROWID;
CREATE INDEX occs_file ON occs (file_id);
CREATE TABLE imports (file_id INTEGER NOT NULL, name TEXT NOT NULL, static INTEGER NOT NULL,
                      wildcard INTEGER NOT NULL, line INTEGER NOT NULL);
CREATE INDEX imports_file ON imports (file_id);
"""

MAX_NUMBER = 10_000_000  # a line number or count in a stored row of an index dx did not write
_NAME_CHUNK = 500  # SQLite limits the number of bound parameters


@dataclass(frozen=True)
class Definition:
    name: str
    kind: str
    signature: str
    container: str  # dotted enclosing type names, "" at top level
    path: str
    start_line: int
    end_line: int
    package: str = ""

    @property
    def fqn(self) -> str:
        owner = ".".join(p for p in (self.package, self.container) if p)
        if self.kind in TYPE_KINDS:
            return f"{owner}.{self.name}" if owner else self.name
        return f"{owner}#{self.name}"


@dataclass(frozen=True)
class Reference:
    name: str
    path: str
    line: int
    enclosing: str  # innermost definition holding the line, "" when none


@dataclass(frozen=True)
class Import:
    name: str  # as written, e.g. "java.util.List", "java.util.*"
    static: bool
    wildcard: bool
    line: int


@dataclass(frozen=True)
class FileInfo:
    path: str
    package: str  # "" when the file has no package declaration
    imports: tuple[Import, ...]


@dataclass(frozen=True)
class FileEntry:
    """One indexed file as the dependency map needs it. `id` is valid for this index only."""
    id: int
    path: str
    package: str
    imports: tuple[Import, ...]


@dataclass(frozen=True)
class TypeDefinition:
    file_id: int
    name: str
    container: str  # dotted enclosing type names, "" at top level


@dataclass(frozen=True)
class RefreshStats:
    files: int
    definitions: int
    partial: int  # files the parser could only partly recover
    changed: int  # files parsed, added or removed by this refresh
    origin: str  # built | cached | refreshed N
    seconds: float
    size_bytes: int  # size of the index file (0 when held in memory)
    note: str = ""  # one line for the reader when the answer is degraded, else ""


NOTE_BUSY = "another dx is rebuilding the index; this answer may be out of date"
NOTE_BUSY_MEMORY = "another dx is rebuilding the index; this answer was built from the files"
NOTE_READ_ONLY = "index is read-only; changes are re-read on every call"
NOTE_NO_FILE = "index cannot be stored; the whole repo is parsed on every call"
NOTE_WRITE_FAILED = "index cannot be written; changes are re-read on every call"


def answer_status(stats: RefreshStats) -> tuple[str, list[str]]:
    """How every command that reads the index reports a refresh: (the origin field of its header,
    the note lines under the header). A build shows its seconds (`built  1.23 s`); a degraded
    answer gets one `note: ...` line."""
    origin = f"built  {stats.seconds:.2f} s" if stats.origin == "built" else stats.origin
    return origin, [f"note: {stats.note}"] if stats.note else []


def open_index(root: Path, rebuild: bool = False) -> "Index":
    """Open (creating or rebuilding as needed) the index of `root`. Raises DxError when
    `rebuild` is asked for but the old index cannot be replaced, or when another
    process keeps the index locked for longer than BUSY_TIMEOUT seconds while no
    usable index exists yet. When the index must be built, the returned Index holds
    the write lock until its first refresh() or close(), so call refresh() promptly."""
    return Index(Path(root), rebuild)


READ_ONLY_TIMEOUT = 10  # seconds to wait for another process's write when only reading


def open_index_read_only(root: Path) -> "Index | None":
    """The stored index of `root` opened read-only (SQLite `mode=ro`), or None when there is none
    that this dx can use: no index file, one made by another version of dx, or one that cannot be
    read. Nothing is written, neither the index nor `.dixit/`. Do not call refresh(); call
    pending_changes() to learn how far the index is behind the files, then the query accessors."""
    db = db_path(root)
    try:
        if not db.is_file():
            return None
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=READ_ONLY_TIMEOUT,
                              isolation_level=None)
    except (OSError, ValueError, sqlite3.Error):
        return None
    index = Index.__new__(Index)
    index.root, index.db, index._con, index._built, index._note = Path(root), db, con, False, ""
    index._init_trust()
    index.untrusted = True  # nothing here was written by this dx: every stored row is checked
    try:
        if index._stored_version() != _version():
            index.close()
            return None
    except sqlite3.Error:
        index.close()
        return None
    return index


@lru_cache(maxsize=1)
def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    from . import java_outline, model

    h = hashlib.sha256()
    for file in (java_outline.__file__, model.__file__, __file__):
        h.update(Path(file).read_bytes() + b"\0")
    for dist in ("tree-sitter", "tree-sitter-java"):
        try:
            h.update(f"{dist}={version(dist)}\0".encode())
        except PackageNotFoundError:
            h.update(f"{dist}=?\0".encode())
    return f"{SCHEMA_VERSION}:{h.hexdigest()}"


def _store_key(version: str) -> str:
    """The 8 hex characters that name one dx version's store file."""
    return version.rsplit(":", 1)[-1][:8] or "0"


def _store_name(prefix: str, version: str) -> str:
    return f"{prefix}.{_store_key(version)}.sqlite"


def db_path(root: Path, version: str | None = None) -> Path:
    """The Java index file of this dx version. Each version writes its own file, so two dx versions
    never rebuild each other's index on every call."""
    return Path(root) / ".dixit" / _store_name("index", _version() if version is None else version)


def _is_store_file(name: str, prefix: str) -> bool:
    import re

    return re.fullmatch(rf"{re.escape(prefix)}(?:\.[0-9a-f]{{8}})?\.sqlite(?:-(?:journal|wal|shm))?", name) is not None


def prune_old_stores(folder: Path, prefix: str, keep: str, now: float | None = None) -> None:
    """Remove store files of other dx versions (and a pre-per-version file) that have not been
    written for OLD_STORE_SECONDS. Errors are swallowed: housekeeping never fails a command."""
    import time

    now = time.time() if now is None else now
    try:
        candidates = list(Path(folder).glob(f"{prefix}*.sqlite*"))
    except OSError:
        return
    for path in candidates:
        if path.name == keep or path.name.startswith(keep + "-"):
            continue
        if not _is_store_file(path.name, prefix):
            continue
        try:
            if now - path.stat().st_mtime > OLD_STORE_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def _is_busy(e: sqlite3.Error) -> bool:
    text = str(e).lower()
    return "locked" in text or "busy" in text


def _unlink(path: Path) -> bool:
    """Remove the file and its journal files; True when the file is gone."""
    for p in (path, Path(f"{path}-journal"), Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    return not path.exists()


def _busy_error() -> DxError:
    return DxError(f"the index is locked by another process for over {BUSY_TIMEOUT} s; try again")


class Index:
    # What a subclass for another language replaces (dxit.pyindex): the file name in .dixit/,
    # the file extension, the listing, the parser and the version key.
    DB_PREFIX = "index"
    SUFFIX = ".java"

    def _list_files(self) -> list[str]:
        return list_java_files(self.root)

    def _parse_file(self, data: bytes) -> "_Parsed":
        return _parse(data)

    def _version(self) -> str:
        return _version()

    def __init__(self, root: Path, rebuild: bool = False) -> None:
        self.root = root
        self.db = root / ".dixit" / self._db_name()
        self._con: sqlite3.Connection | None = None
        self._built = False  # the schema was (re)created since the last refresh
        self._note = ""  # set when this Index had to answer from memory
        self._init_trust()
        self._open(rebuild)
        self._prune()

    def _db_name(self) -> str:
        return _store_name(self.DB_PREFIX, self._version())

    def _prune(self) -> None:
        prune_old_stores(self.db.parent, self.DB_PREFIX, self.db.name)

    def _init_trust(self) -> None:
        self.untrusted = False  # rows are checked on the way out (see `vet`)
        self.listed: set[str] | None = None  # the file listing of the last comparison
        self.changed_paths: set[str] = set()  # files that differ from the stored rows (pending_changes)
        self.rejected: set = set()  # stored rows that failed a check and were skipped
        self._good: dict[int, str] | None = None

    # --- lifecycle --------------------------------------------------------

    def __enter__(self) -> "Index":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def _open(self, rebuild: bool = False) -> None:
        def cannot(e: BaseException | str) -> DxError:
            return DxError(f"cannot rebuild the index .dixit/index.<key8>.sqlite: {e}")

        try:
            self._open_file(rebuild)
            return
        except sqlite3.OperationalError as e:
            self.close()
            if _is_busy(e):
                if rebuild:
                    raise cannot(e) from None  # an explicit rebuild must not quietly do nothing
                # Another dx is building an index that does not exist yet. _open_file already waited
                # BUILD_WAIT for it; answer this call from the files in memory instead of failing.
                self._use_memory(NOTE_BUSY_MEMORY)
                return
            if rebuild:
                raise cannot(e) from None
            # unwritable folder or file without a usable index: fall through to memory
        except sqlite3.DatabaseError as e:  # corrupt or not an SQLite file
            self.close()
            if not _unlink(self.db):
                if rebuild:
                    raise cannot("the old file cannot be removed") from None
            else:
                try:
                    self._open_file(rebuild)
                    return
                except (sqlite3.Error, OSError) as e2:
                    self.close()
                    if rebuild:
                        raise cannot(e2) from None
            if rebuild:
                raise cannot(e) from None
        except OSError as e:
            self.close()
            if rebuild:
                raise cannot(e.strerror or e) from None
        self._use_memory()

    def _use_memory(self, note: str = NOTE_NO_FILE) -> None:
        """An empty index in memory: the whole repo is parsed for this run."""
        self.close()
        self._con = sqlite3.connect(":memory:", isolation_level=None)
        self._con.execute("BEGIN IMMEDIATE")
        self._reset_schema()
        self._con.execute("COMMIT")
        self._note = note

    def _use_memory_copy(self) -> None:
        """A copy of the stored index in memory, so only the changed files are parsed."""
        memory = sqlite3.connect(":memory:", isolation_level=None)
        try:
            self._con.backup(memory)
        except sqlite3.Error:
            memory.close()
            self._use_memory()
            return
        self.close()
        self._con = memory
        self._note = NOTE_READ_ONLY

    def _open_file(self, rebuild: bool) -> None:
        folder = self.db.parent
        folder.mkdir(exist_ok=True)
        ignore = folder / ".gitignore"
        if not ignore.exists():
            ignore.write_bytes(b"*\n")
        # Autocommit mode: reads need no lock beyond SQLite's own; every write runs inside
        # an explicit BEGIN IMMEDIATE, so a second writer waits for the first. A build that
        # finds another builder waits only BUILD_WAIT, then answers from memory (see _open).
        self._con = con = sqlite3.connect(self.db, timeout=BUILD_WAIT, isolation_level=None)
        # A large page cache lets a long build keep its pages in memory until COMMIT, so
        # readers keep seeing the last committed state instead of waiting.
        con.execute("PRAGMA cache_size = -262144")
        if not rebuild and self._stored_version() == self._version():
            # A usable index exists: a refresh may wait the longer writer timeout, then answer from
            # the last committed state rather than from memory.
            con.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT * 1000)}")
            return  # usable as it is: no write
        con.execute("BEGIN IMMEDIATE")
        try:
            if rebuild or self._stored_version() != self._version():
                # Left uncommitted: the first refresh fills the tables in this same
                # transaction, so other processes keep reading the old index until then.
                self._reset_schema()
            else:
                con.execute("COMMIT")  # another process brought it up to date meanwhile
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise

    def _stored_version(self) -> str | None:
        try:
            row = self._con.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            return None
        return row[0] if row else None

    def _reset_schema(self) -> None:
        """Drop every table and create the schema, inside the caller's transaction."""
        con = self._con
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            con.execute(f'DROP TABLE "{table}"')
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                con.execute(statement)
        con.execute("INSERT INTO meta (key, value) VALUES ('version', ?)", (self._version(),))
        self._built = True

    # --- refresh ----------------------------------------------------------

    def refresh(self) -> RefreshStats:
        started = time.perf_counter()
        note = ""
        for _attempt in range(3):
            try:
                changed = self._refresh()
                break
            except sqlite3.IntegrityError:
                continue  # another writer added the same rows first: read again and retry
            except sqlite3.OperationalError as e:
                if _is_busy(e):
                    if self._built:
                        raise _busy_error() from None  # nothing committed to answer from
                    changed, note = 0, NOTE_BUSY  # answer from the last committed state
                    break
                self._use_memory_copy()  # the file cannot be written: update a copy in memory
                changed = self._write_changes()
                break
            except OSError:
                # Disk full or another write error: keep the stored index as it is and answer from
                # a copy in memory with this call's changes.
                self._use_memory_copy()
                self._note = NOTE_WRITE_FAILED
                changed = self._write_changes()
                break
            except sqlite3.DatabaseError:
                self.close()  # corrupt beyond the header: rebuild once
                _unlink(self.db)
                self._open()
                changed = self._refresh()
                break
        else:
            raise DxError("the index kept changing under another process; try again")
        if self._built:
            origin = "built"
        else:
            origin = "cached" if changed == 0 else f"refreshed {changed}"
        self._built = False
        if self._note in (NOTE_NO_FILE, NOTE_BUSY_MEMORY, NOTE_WRITE_FAILED) or (self._note and changed):
            note = self._note
        con = self._con
        try:
            files, partial = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(partial), 0) FROM files").fetchone()
            (definitions,) = con.execute("SELECT COUNT(*) FROM defs").fetchone()
        except sqlite3.DatabaseError:
            # A page further in the file is corrupt while the header still reads: start over.
            self.close()
            _unlink(self.db)
            self._open_file(True)
            changed = self._refresh()
            origin = "built"
            self._built = False
            con = self._con
            files, partial = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(partial), 0) FROM files").fetchone()
            (definitions,) = con.execute("SELECT COUNT(*) FROM defs").fetchone()
        try:
            size = self.db.stat().st_size if self._is_file_db() else 0
        except OSError:
            size = 0
        return RefreshStats(files, definitions, partial, changed, origin,
                            time.perf_counter() - started, size, note)

    def pending_changes(self) -> int:
        """How many files differ from the stored index (changed, added or removed), found the way
        refresh() finds them but without writing anything."""
        trusted_before, stored = self._snapshot()
        paths = {fid: path for path, (fid, *_rest) in stored.items()}
        content, _touched, removed = self._changes(trusted_before, stored)
        self.changed_paths = {rel for rel, *_rest in content} | {paths[fid] for fid in removed}
        return len(content) + len(removed)

    def _is_file_db(self) -> bool:
        return any(row[2] for row in self._con.execute("PRAGMA database_list"))

    def _refresh(self) -> int:
        """Look for changes without a lock; write only when there are some."""
        if not self._built:
            content, _touched, removed = self._changes(*self._snapshot())
            if not content and not removed:
                return 0
        return self._write_changes()

    def _write_changes(self) -> int:
        con = self._con
        redo_reset = False
        if not con.in_transaction:  # a (re)build already holds the lock from _open_file
            con.execute("BEGIN IMMEDIATE")  # take the write lock, then read the stored state again
            redo_reset = self._built  # the build's first transaction was rolled back: redo it
        try:
            if redo_reset:
                self._reset_schema()
            trusted_before, stored = self._snapshot()
            # Written first: a file that cannot be written fails here, before any parsing.
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('refreshed_at', ?)",
                        (str(time.time_ns()),))
            content, touched, removed = self._changes(trusted_before, stored)
            for fid, st in touched:
                con.execute("UPDATE files SET size = ?, mtime_ns = ? WHERE id = ?",
                            (st.st_size, st.st_mtime_ns, fid))
            for rel, st, data, digest, old in content:
                if old is not None:
                    self._remove(old[0])
                if data is not None:
                    self._add(rel, st, digest, data)
            for fid in removed:
                self._remove(fid)
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        return len(content) + len(removed)

    def _snapshot(self) -> tuple[int, dict]:
        con = self._con
        row = con.execute("SELECT value FROM meta WHERE key = 'refreshed_at'").fetchone()
        # Racy timestamps (as git does): a file modified at or after the previous writing
        # refresh started, minus a margin, may have changed again within the same mtime,
        # so its hash decides even when size and mtime match.
        trusted_before = int(row[0]) - RACY_MARGIN_NS if row else 0
        stored = {path: (fid, size, mtime, digest)
                  for fid, path, size, mtime, digest in con.execute(
                      "SELECT id, path, size, mtime_ns, hash FROM files")}
        return trusted_before, stored

    def _changes(self, trusted_before: int, stored: dict):
        """(content, touched, removed): files to re-parse or add, as (path, stat, data or
        None, digest, stored row or None); unchanged files whose stat moved, as (id, stat);
        ids of files gone. `stored` is consumed."""
        content, touched = [], []
        listing = self._list_files()
        self.listed = set(listing)
        self._good = None
        for rel in listing:
            try:
                st = (self.root / rel).stat()
            except OSError:
                continue  # vanished: removed below with the other leftovers
            old = stored.pop(rel, None)
            same_stat = old is not None and old[1] == st.st_size and old[2] == st.st_mtime_ns
            if same_stat and st.st_mtime_ns < trusted_before:
                continue
            try:
                data = (self.root / rel).read_bytes()
            except OSError:
                data = None
            digest = hashlib.sha256(data).hexdigest() if data is not None else None
            if old is not None and old[3] == digest:
                if not same_stat:
                    touched.append((old[0], st))
                continue
            content.append((rel, st, data, digest, old))
        removed = [fid for fid, *_ in stored.values()]
        return content, touched, removed

    def _remove(self, fid: int) -> None:
        for table in ("defs", "occs", "imports"):
            self._con.execute(f"DELETE FROM {table} WHERE file_id = ?", (fid,))
        self._con.execute("DELETE FROM files WHERE id = ?", (fid,))

    def _add(self, rel: str, st: os.stat_result, digest: str, data: bytes) -> None:
        parsed = self._parse_file(data)
        con = self._con
        fid = con.execute(
            "INSERT INTO files (path, size, mtime_ns, hash, partial, package) VALUES (?, ?, ?, ?, ?, ?)",
            (rel, st.st_size, st.st_mtime_ns, digest, int(parsed.partial), parsed.package),
        ).lastrowid
        con.executemany(
            "INSERT INTO defs (file_id, name, kind, signature, container, start_line, end_line)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(fid, m.name, m.kind, m.signature, m.parent, m.start_line, m.end_line) for m in parsed.members],
        )
        con.executemany(
            "INSERT INTO occs (name, file_id, line, decl) VALUES (?, ?, ?, ?)",
            [(name, fid, line, decl) for (name, line), decl in parsed.occurrences.items()],
        )
        con.executemany(
            "INSERT INTO imports (file_id, name, static, wildcard, line) VALUES (?, ?, ?, ?, ?)",
            [(fid, i.name, int(i.static), int(i.wildcard), i.line) for i in parsed.imports],
        )

    # --- stored rows of an index this dx did not just write -----------------------

    def vet(self) -> dict[int, str] | None:
        """None for an index dx writes. For one it only opened (`untrusted`): {file id: path} of the
        files whose stored row passes the checks: a clean relative path, no `..`, drive or root,
        ending in `.java`, present in the current file listing, with a clean package. A row that fails
        is left out and counted in `rejected` (one that only is not in the listing is not: it is
        a file that changed since, and `pending_changes` counts it)."""
        if not self.untrusted:
            return None
        if self._good is None:
            from .imported import is_clean, is_safe_path

            if self.listed is None:
                self.listed = set(self._list_files())
            good: dict[int, str] = {}
            for fid, path, package in self._con.execute("SELECT id, path, package FROM files"):
                if not is_safe_path(path) or not path.endswith(self.SUFFIX) or not is_clean(package):
                    self.rejected.add(("file", fid))
                elif path in self.listed:
                    good[fid] = path
            self._good = good
        return self._good

    def _clean(self, key, *texts) -> bool:
        from .imported import is_clean

        if all(is_clean(t) for t in texts):
            return True
        self.rejected.add(key)
        return False

    def _numbers(self, key, *values, ordered: tuple = ()) -> bool:
        """Whether every value is a plain int in a sane range (a stored column may hold text or a
        bool in a tampered index); `ordered` = (start, end) also needs start <= end."""
        ok = all(type(v) is int and 0 <= v <= MAX_NUMBER for v in values)
        if ok and ordered:
            ok = ordered[0] <= ordered[1]
        if not ok:
            self.rejected.add(key)
        return ok

    def rejected_count(self) -> int:
        return len(self.rejected)

    # --- queries ----------------------------------------------------------

    def definitions(self, name: str | None = None) -> list[Definition]:
        sql = ("SELECT d.name, d.kind, d.signature, d.container, f.path, d.start_line, d.end_line,"
               " f.package, d.file_id FROM defs d JOIN files f ON f.id = d.file_id")
        params: tuple = ()
        if name is not None:
            sql += " WHERE d.name = ?"
            params = (name,)
        sql += " ORDER BY f.path, d.start_line, d.end_line"
        good = self.vet()
        out = []
        for *row, fid in self._con.execute(sql, params):
            if good is not None and (fid not in good or not self._clean(("def", fid, row[0], row[5]), *row[:4], row[7])
                                     or not self._numbers(("def", fid, row[0], row[5]), row[5], row[6],
                                                          ordered=(row[5], row[6]))):
                continue
            out.append(Definition(*row))
        return out

    def definition_names_ignoring_case(self, name: str) -> list[str]:
        """Distinct definition names equal to `name` up to ASCII letter case (including `name`)."""
        rows = self._con.execute(
            "SELECT DISTINCT name FROM defs WHERE name = ? COLLATE NOCASE ORDER BY name", (name,))
        names = [r[0] for r in rows]
        return names if not self.untrusted else [n for n in names if self._clean(("name", n), n)]

    def references(self, name: str) -> list[Reference]:
        rows = self._con.execute(
            """
            SELECT f.path, o.line,
                   (SELECT d.name FROM defs d
                     WHERE d.file_id = o.file_id AND d.start_line <= o.line AND d.end_line >= o.line
                     ORDER BY d.end_line - d.start_line, d.start_line DESC, d.rowid DESC LIMIT 1),
                   o.file_id
              FROM occs o JOIN files f ON f.id = o.file_id
             WHERE o.name = ? AND o.decl = 0
             ORDER BY f.path, o.line
            """,
            (name,),
        )
        good = self.vet()
        if good is not None and not self._clean(("name", name), name):
            return []
        return [Reference(name, path, line, enclosing or "") for path, line, enclosing, fid in rows
                if good is None or (fid in good and self._clean(("enclosing", fid, line), enclosing or "")
                                    and self._numbers(("occ", fid, line), line))]

    def files(self) -> list[str]:
        good = self.vet()
        if good is not None:
            return sorted(good.values())
        return [r[0] for r in self._con.execute("SELECT path FROM files ORDER BY path")]

    def file_info(self, path: str) -> FileInfo | None:
        row = self._con.execute("SELECT id, package FROM files WHERE path = ?", (path,)).fetchone()
        if row is None:
            return None
        good = self.vet()
        if good is not None and row[0] not in good:
            return None
        imports = tuple(
            Import(name, bool(static), bool(wildcard), line)
            for name, static, wildcard, line in self._con.execute(
                "SELECT name, static, wildcard, line FROM imports WHERE file_id = ? ORDER BY line, rowid",
                (row[0],))
            if good is None or (self._clean(("import", row[0], name), name)
                                and self._numbers(("import", row[0], name), line))
        )
        return FileInfo(path, row[1], imports)

    # --- read-only accessors for dxit.filedeps (call after refresh()) -----

    def file_entries(self) -> list[FileEntry]:
        """Every file with its package and imports, in one call, ordered by file id."""
        good = self.vet()
        imports: dict[int, list[Import]] = {}
        for fid, name, static, wildcard, line in self._con.execute(
                "SELECT file_id, name, static, wildcard, line FROM imports ORDER BY file_id, rowid"):
            if good is not None and (fid not in good or not self._clean(("import", fid, name), name)
                                     or not self._numbers(("import", fid, name), line)):
                continue
            imports.setdefault(fid, []).append(Import(name, bool(static), bool(wildcard), line))
        return [FileEntry(fid, path, package, tuple(imports.get(fid, ())))
                for fid, path, package in self._con.execute(
                    "SELECT id, path, package FROM files ORDER BY id")
                if good is None or fid in good]

    def type_definitions(self) -> list[TypeDefinition]:
        """Every class, interface, enum, record and annotation type, by file id then line."""
        marks = ",".join("?" * len(TYPE_KINDS))
        good = self.vet()
        return [TypeDefinition(*row) for row in self._con.execute(
            f"SELECT file_id, name, container FROM defs WHERE kind IN ({marks})"
            " ORDER BY file_id, start_line", tuple(sorted(TYPE_KINDS)))
            if good is None or (row[0] in good and self._clean(("def", row[0], row[1]), row[1], row[2]))]

    def occurrences_in_file(self, file_id: int) -> list[tuple[str, int]]:
        """(name, line) of every identifier occurrence in one file."""
        good = self.vet()
        if good is not None and file_id not in good:
            return []
        return [(name, line) for name, line in self._con.execute(
            "SELECT name, line FROM occs WHERE file_id = ?", (file_id,))
            if good is None or (self._clean(("occ", file_id, name), name)
                                and self._numbers(("occ", file_id, name, line), line))]

    def files_using(self, names: list[str]) -> set[int]:
        """Ids of the files in which any of `names` occurs."""
        files: set[int] = set()
        for i in range(0, len(names), _NAME_CHUNK):
            chunk = names[i:i + _NAME_CHUNK]
            marks = ",".join("?" * len(chunk))
            files.update(r[0] for r in self._con.execute(
                f"SELECT DISTINCT file_id FROM occs WHERE name IN ({marks})", chunk))
        good = self.vet()
        return files if good is None else files & good.keys()


# --- file listing -----------------------------------------------------------


def list_java_files(root: Path) -> list[str]:
    """Paths of the .java files to index, relative to root with '/', sorted. A listing started by
    prefetch_java_files for this root is taken (once) instead of running git again."""
    paths = _PREFETCHED.pop(_root_key(root), _NOT_PREFETCHED)
    if paths is _NOT_PREFETCHED:
        paths = _git_java_files(root) if (root / ".git").exists() else None
    if paths is None:
        paths = _walk_java_files(root)
    return sorted(set(paths))


_PREFETCHED: dict[str, list[str] | None] = {}
_NOT_PREFETCHED = object()


def _root_key(root: Path) -> str:
    return os.path.normcase(str(Path(root).resolve()))


def prefetch_java_files(roots) -> None:
    """Run the git listing of several repositories at once, one thread each (starting a process is
    slow on some machines, and an answer across repositories lists each of them). The next
    list_java_files(root) of each takes the result. Call forget_prefetched() when done, so that no
    listing outlives the command that asked for it."""
    import threading

    def work(root: Path) -> None:
        _PREFETCHED[_root_key(root)] = _git_java_files(root)

    threads = [threading.Thread(target=work, args=(Path(r),)) for r in roots if (Path(r) / ".git").exists()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def forget_prefetched() -> None:
    _PREFETCHED.clear()


def _git_java_files(root: Path) -> list[str] | None:
    try:
        done = run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.java",
                       timeout=60)
    except (GitUnavailable, OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    names = done.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    return [n for n in names if n.endswith(".java") and (root / n).is_file()]


def _walk_java_files(root: Path) -> list[str]:
    found: list[str] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        rel = Path(folder).relative_to(root).as_posix()
        for f in files:
            if f.endswith(".java"):
                found.append(f if rel == "." else f"{rel}/{f}")
    return found


# --- parsing ----------------------------------------------------------------


@dataclass(frozen=True)
class _Parsed:
    members: tuple  # outline members, initializers left out
    partial: bool
    package: str
    imports: tuple[Import, ...]
    occurrences: dict[tuple[str, int], int]  # (identifier, line) -> 1 on a definition's name line


_DECL_QUERY = """
[(identifier) (type_identifier)] @id
(class_declaration name: (identifier) @decl)
(interface_declaration name: (identifier) @decl)
(enum_declaration name: (identifier) @decl)
(record_declaration name: (identifier) @decl)
(annotation_type_declaration name: (identifier) @decl)
(method_declaration name: (identifier) @decl)
(annotation_type_element_declaration name: (identifier) @decl)
(constructor_declaration name: (identifier) @decl)
(compact_constructor_declaration name: (identifier) @decl)
(enum_constant name: (identifier) @decl)
(field_declaration declarator: (variable_declarator name: (identifier) @decl))
(constant_declaration declarator: (variable_declarator name: (identifier) @decl))
"""


@lru_cache(maxsize=1)
def _query():
    import tree_sitter_java
    from tree_sitter import Language, Parser, Query, QueryCursor

    language = Language(tree_sitter_java.language())
    return Parser(language), QueryCursor(Query(language, _DECL_QUERY))


def _parse(data: bytes) -> _Parsed:
    from .java_outline import parse_java

    outline = parse_java(data)
    members = tuple(m for m in outline.members if m.kind != "initializer")
    if data.startswith(_BOM):
        data = data[len(_BOM):]
    parser, cursor = _query()
    tree = parser.parse(data)
    captures = cursor.captures(tree.root_node)

    occurrences: dict[tuple[str, int], int] = {}
    for node in captures.get("id", ()):
        key = (node.text.decode("utf-8", errors="replace"), node.start_point.row + 1)
        occurrences.setdefault(key, 0)

    # A declaration name counts as a definition's name line only when the outline lists that
    # declaration (same name and range): local and anonymous classes are not definitions.
    known = {(m.name, m.start_line, m.end_line) for m in members}
    for node in captures.get("decl", ()):
        decl = node.parent
        if decl is not None and decl.type == "variable_declarator":
            decl = decl.parent
        name = node.text.decode("utf-8", errors="replace")
        if decl is not None and (name, decl.start_point.row + 1, decl.end_point.row + 1) in known:
            occurrences[(name, node.start_point.row + 1)] = 1

    package = ""
    imports: list[Import] = []
    for child in tree.root_node.children:
        if child.type == "package_declaration":
            package = _dotted_name(child) or package
        elif child.type == "import_declaration":
            name = _dotted_name(child)
            if not name:
                continue
            kinds = {c.type for c in child.children}
            wildcard = "asterisk" in kinds
            imports.append(Import(name + (".*" if wildcard else ""), "static" in kinds, wildcard,
                                  child.start_point.row + 1))
    return _Parsed(members, outline.partial, package, tuple(imports), occurrences)


def _dotted_name(node) -> str:
    for c in node.children:
        if c.type in ("scoped_identifier", "identifier"):
            return "".join(c.text.decode("utf-8", errors="replace").split())
    return ""
