"""The Python symbol index in <root>/.dixit/pyindex.<key8>.sqlite, and the import map of Python files.

The index is `dxit.symindex.Index` with its language parts replaced (file name, extension,
listing, parser, version key): same tables, same refresh, locking and fallbacks. It is kept apart
from the Java index (`index.<key8>.sqlite`), so that nothing Java answers changes and the Java dependency
map never sees a Python name.

What is stored for a `.py` file:

- defs: the members of `python_outline.parse_python` (class, method, function, constant), with
  `container` the dotted names of the enclosing classes and functions;
- occs: every `identifier` node (names, attribute names, keyword-argument names, imported names;
  never text inside comments or strings), with decl = 1 on the line where a listed definition
  binds its name;
- imports, one row per imported name: `import a.b` -> ("a.b", static 0); `from M import n` ->
  ("M:n", static 1), M as written with its leading dots (`.`, `..pkg`); `from M import *` ->
  ("M:*", static 1, wildcard 1). `from __future__ import ...` is not stored;
- files.package is "" (a module's dotted name depends on the other files; see `module_name`).

Resolution of an import to a file of the repository (`PyGraph`), without running anything:

- a relative import is taken from the importing file's folder (`.` that folder, `..` its parent);
- an absolute name `a.b` is looked for as `a/b.py` or `a/b/__init__.py` under, in this order: the
  root of the importing file's package (the folder above its topmost folder that has an
  `__init__.py`; the file's own folder when it has none), the repository root, `src/`; then
  anywhere, when exactly one file of the repository ends in that path;
- `from M import n` names the module `M.n` when such a file exists, else the module `M`;
- a name that resolves to no file is not an edge: an absolute one counts as external (by its first
  segment), a relative one as unresolved.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath

from .common import GitUnavailable, run_git
from .symindex import SKIP_DIRS, Import, Index, _Parsed, _store_name

DB_PREFIX = "pyindex"
PY_SKIP_DIRS = SKIP_DIRS | {"__pycache__", "venv", "site-packages"}
_BOM = b"\xef\xbb\xbf"


class PyIndex(Index):
    DB_PREFIX = DB_PREFIX
    SUFFIX = ".py"

    def _list_files(self) -> list[str]:
        return list_python_files(self.root)

    def _parse_file(self, data: bytes) -> _Parsed:
        return parse_python_file(data)

    def _version(self) -> str:
        return _py_version()


def open_py_index(root: Path, rebuild: bool = False) -> PyIndex:
    return PyIndex(Path(root), rebuild)


def db_path(root: Path) -> Path:
    """The Python index file of this dx version (one file per version, as for the Java index)."""
    return Path(root) / ".dixit" / _store_name(DB_PREFIX, _py_version())


@lru_cache(maxsize=1)
def _py_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    from . import model, python_outline, symindex

    h = hashlib.sha256()
    for file in (python_outline.__file__, model.__file__, symindex.__file__, __file__):
        h.update(Path(file).read_bytes() + b"\0")
    for dist in ("tree-sitter", "tree-sitter-python"):
        try:
            h.update(f"{dist}={version(dist)}\0".encode())
        except PackageNotFoundError:
            h.update(f"{dist}=?\0".encode())
    return f"py{symindex.SCHEMA_VERSION}:{h.hexdigest()}"


# --- file listing -----------------------------------------------------------


def list_python_files(root: Path) -> list[str]:
    """Paths of the .py files to index, relative to root with '/', sorted: `git ls-files` (tracked
    and untracked, not ignored) in a git root, else a walk that skips folders named `.*`, `target`,
    `build`, `out`, `node_modules`, `__pycache__`, `venv` and `site-packages`."""
    paths = _git_python_files(root) if (root / ".git").exists() else None
    if paths is None:
        paths = _walk_python_files(root)
    return sorted(set(paths))


def _git_python_files(root: Path) -> list[str] | None:
    try:
        done = run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py",
                       timeout=60)
    except (GitUnavailable, OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    names = done.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    return [n for n in names if n.endswith(".py") and (root / n).is_file()]


def _walk_python_files(root: Path) -> list[str]:
    found: list[str] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in PY_SKIP_DIRS]
        rel = Path(folder).relative_to(root).as_posix()
        for f in files:
            if f.endswith(".py"):
                found.append(f if rel == "." else f"{rel}/{f}")
    return found


# --- parsing ----------------------------------------------------------------


_QUERY = """
(identifier) @id
(function_definition name: (identifier) @decl)
(class_definition name: (identifier) @decl)
(import_statement) @import
(import_from_statement) @from
"""


@lru_cache(maxsize=1)
def _query():
    from tree_sitter import Query, QueryCursor

    from .python_outline import _language

    return QueryCursor(Query(_language(), _QUERY))


def parse_python_file(data: bytes) -> _Parsed:
    from .python_outline import parse_python, parse_tree

    outline = parse_python(data)
    if data.startswith(_BOM):
        data = data[len(_BOM):]
    tree = parse_tree(data)
    captures = _query().captures(tree.root_node)

    occurrences: dict[tuple[str, int], int] = {}
    for node in captures.get("id", ()):
        occurrences.setdefault((_text(node), node.start_point.row + 1), 0)
    # A def or class name is a definition's name line when the outline lists that definition.
    known = {(m.name, m.end_line) for m in outline.members if m.kind != "constant"}
    from .python_outline import _last_row

    for node in captures.get("decl", ()):
        name = _text(node)
        if node.parent is not None and (name, _last_row(node.parent) + 1) in known:
            occurrences[(name, node.start_point.row + 1)] = 1
    for m in outline.members:
        if m.kind == "constant" and (m.name, m.start_line) in occurrences:
            occurrences[(m.name, m.start_line)] = 1

    imports: list[Import] = []
    for node in sorted([*captures.get("import", ()), *captures.get("from", ())], key=lambda n: n.start_byte):
        line = node.start_point.row + 1
        if node.type == "import_statement":
            for name in node.children_by_field_name("name"):
                module = _dotted(name)
                if module:
                    imports.append(Import(module, False, False, line))
            continue
        module_node = node.child_by_field_name("module_name")
        if module_node is None:
            continue
        module = "".join(_text(module_node).split())
        if any(c.type == "wildcard_import" for c in node.children):
            imports.append(Import(f"{module}:*", True, True, line))
        for name in node.children_by_field_name("name"):
            item = _dotted(name)
            if item:
                imports.append(Import(f"{module}:{item}", True, False, line))
    return _Parsed(outline.members, outline.partial, "", tuple(imports), occurrences)


def _text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _dotted(node) -> str:
    """The dotted name of an import's `dotted_name` or `aliased_import` (the name, not the alias)."""
    if node.type == "aliased_import":
        node = node.child_by_field_name("name")
    if node is None or node.type != "dotted_name":
        return ""
    return "".join(_text(node).split())


# --- modules and imports ----------------------------------------------------


def _folder(path: str) -> str:
    parent = PurePosixPath(path).parent.as_posix()
    return "" if parent == "." else parent


def _join(folder: str, rel: str) -> str:
    return f"{folder}/{rel}" if folder else rel


def package_root(path: str, files: set[str]) -> str:
    """The folder above the topmost folder holding `path` that has an `__init__.py` (the file's own
    folder when that has none); "" for the repository root."""
    folder = _folder(path)
    while folder and _join(folder, "__init__.py") in files:
        folder = _folder(folder)
    return folder


def module_name(path: str, files: set[str]) -> str:
    """The dotted module name of a file, from its package root: `src/dxit/common.py` with
    `src/dxit/__init__.py` -> `dxit.common`; a package's `__init__.py` is the package."""
    root = package_root(path, files)
    rel = path[len(root) + 1:] if root else path
    parts = rel.removesuffix(".py").split("/")
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


@dataclass
class PyDeps:
    edges: dict[str, list[str]] = field(default_factory=dict)  # path -> names imported from it
    external: Counter = field(default_factory=Counter)  # top-level package -> imports
    unresolved: list[str] = field(default_factory=list)  # relative imports that name no file


class PyGraph:
    """Import edges between the Python files of one refreshed index."""

    def __init__(self, index) -> None:
        self.index = index
        self.entries = {e.path: e for e in index.file_entries()}
        self.files = set(self.entries)
        self._by_tail: dict[str, list[str]] | None = None
        self._deps: dict[str, PyDeps] = {}

    def find(self, path: str) -> str | None:
        if path in self.files:
            return path
        folded = [p for p in self.files if p.lower() == path.lower()]
        return folded[0] if len(folded) == 1 else None

    def _module_file(self, folder: str, dotted: str) -> str | None:
        rel = dotted.replace(".", "/")
        for candidate in (_join(_join(folder, rel), "__init__.py") if rel else _join(folder, "__init__.py"),
                          _join(folder, rel + ".py") if rel else None):
            if candidate and candidate in self.files:
                return candidate
        return None

    def _tails(self) -> dict[str, list[str]]:
        """Every file under each of its path suffixes (`b.py`, `a/b.py`, `a/b/__init__.py`, ...)."""
        if self._by_tail is None:
            tails: dict[str, list[str]] = defaultdict(list)
            for path in self.files:
                parts = path.split("/")
                for i in range(len(parts)):
                    tails["/".join(parts[i:])].append(path)
            self._by_tail = tails
        return self._by_tail

    def resolve_absolute(self, importer: str, dotted: str) -> str | None:
        for folder in dict.fromkeys((package_root(importer, self.files), "", "src")):
            found = self._module_file(folder, dotted)
            if found:
                return found
        rel = dotted.replace(".", "/")
        hits = {*self._tails().get(rel + ".py", ()), *self._tails().get(rel + "/__init__.py", ())}
        return hits.pop() if len(hits) == 1 else None

    def _relative_base(self, importer: str, module: str) -> tuple[str | None, str]:
        """(folder the dots name, the dotted rest), folder None when the dots leave the repository."""
        level = len(module) - len(module.lstrip("."))
        folder: str | None = _folder(importer)
        for _ in range(level - 1):
            if not folder:
                return None, ""
            folder = _folder(folder)
        return folder, module[level:]

    def _resolve_module(self, importer: str, module: str) -> str | None:
        if module.startswith("."):
            folder, rest = self._relative_base(importer, module)
            return None if folder is None else self._module_file(folder, rest)
        return self.resolve_absolute(importer, module)

    def deps(self, path: str) -> PyDeps:
        if path not in self._deps:
            self._deps[path] = self._compute(path)
        return self._deps[path]

    def _compute(self, path: str) -> PyDeps:
        result = PyDeps()
        edges: dict[str, list[str]] = defaultdict(list)
        for imp in self.entries[path].imports:
            if imp.static:  # from M import n
                module, _, item = imp.name.partition(":")
                target = shown = None
                if not imp.wildcard:
                    sub = f"{module}.{item}" if module.strip(".") else f"{module}{item}"
                    target = self._resolve_module(path, sub)
                shown = item
                if target is None:
                    target = self._resolve_module(path, module)
            else:  # import a.b
                module = shown = imp.name
                target = self._resolve_module(path, module)
            if target is not None:
                if target != path and shown not in edges[target]:
                    edges[target].append(shown)
            elif module.startswith("."):
                result.unresolved.append(f"{module}:{imp.name.partition(':')[2]}" if imp.static else module)
            else:
                result.external[module.split(".")[0]] += 1
        result.edges = {p: names for p, names in edges.items() if names}
        return result

    def dependents(self, target: str, depth: int) -> list[tuple[str, int, str]]:
        """(path, depth, via) of the files that import `target`, each once at its smallest depth,
        sorted by depth then path; `via` is the file of the level above that it imports."""
        reverse: dict[str, set[str]] = defaultdict(set)
        for path in self.files:
            for dep in self.deps(path).edges:
                reverse[dep].add(path)
        found: list[tuple[str, int, str]] = []
        seen = {target}
        frontier = [target]
        for d in range(1, depth + 1):
            level: dict[str, str] = {}
            for f in sorted(frontier):
                for user in reverse.get(f, ()):
                    if user not in seen and user not in level:
                        level[user] = f
            found.extend((p, d, level[p]) for p in sorted(level))
            seen.update(level)
            frontier = list(level)
            if not frontier:
                break
        return found


def with_modules(definitions, files: set[str]):
    """The definitions with `package` set to their file's module name (for qualifiers and --fqn)."""
    names: dict[str, str] = {}
    out = []
    for d in definitions:
        if d.path not in names:
            names[d.path] = module_name(d.path, files)
        out.append(replace(d, package=names[d.path]))
    return out
