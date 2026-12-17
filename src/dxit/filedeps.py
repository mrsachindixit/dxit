"""File dependency map for Java, computed from the symbol index (dxit.symindex).

File A depends on file B of the same repo when A uses a type that B defines and the
name resolves to B by Java's lookup order applied to what the index knows, without
type checking:

    (a) a single-type import of the type's fully qualified name (an explicit import
        decides the name: one of a type outside the repo means no edge);
    (b) a top-level type of A's own package;
        names of java.lang (`JAVA_LANG`) stop here: no edge;
    (c) a wildcard import of the package (or type) that holds it;
    (d) the fully qualified name written in a line where the name occurs.

The first rule that yields exactly one file wins. When no rule does and one of them
yielded several files, the name is unresolved. A nested type is used when a line
names it `Outer.Inner` (`Outer` being its enclosing or outermost type) and `Outer`
resolved to its file; lines that also name it on its own go through the rules above.
A static import of a member counts as use of its type. A single-type import whose
name never occurs elsewhere in the file still makes an edge, marked import only.
Names of types that A defines itself (top-level or nested) make no edge.

An occurrence is a candidate use of a type when its text equals the simple name of a
type defined in the repo (identifier or type_identifier alike), on a line that is not
an import line.

The index is read through the accessors of `dxit.symindex.Index` (after `refresh()`).

Other repositories (dxit.network): `DepGraph(index, root, foreign)` also knows the types of other
repositories (`ForeignType`), which get negative file ids, and resolves names to them by the same
rules, so that a name resolves to this repository's own type or to another repository's, whichever
the file's package and imports say. `FileDeps.resolved` keeps what each simple name of a file
resolved to. `export_record(fid)` gives what an imported metadata file (format 2) needs of one file:
its dependencies inside the repository, and its names that may refer to types of other repositories.
A graph whose `root` is None has no source lines (an imported file): the rules that read a line, (d)
and `Outer.Inner`, then find nothing.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .common import read_inside, split_lines


# Public top-level types of java.lang (Java 21), imported implicitly into every file.
JAVA_LANG = frozenset("""
Appendable AutoCloseable CharSequence Cloneable Comparable Iterable Readable Runnable
Boolean Byte Character Class ClassLoader ClassValue Compiler Double Enum Float
InheritableThreadLocal Integer Long Math Module ModuleLayer Number Object Package Process
ProcessBuilder ProcessHandle Record Runtime RuntimePermission ScopedValue SecurityManager
Short StackTraceElement StackWalker StrictMath String StringBuffer StringBuilder
StringTemplate System Thread ThreadGroup ThreadLocal Throwable Void
ArithmeticException ArrayIndexOutOfBoundsException ArrayStoreException ClassCastException
ClassNotFoundException CloneNotSupportedException EnumConstantNotPresentException Exception
IllegalAccessException IllegalArgumentException IllegalCallerException
IllegalMonitorStateException IllegalStateException IllegalThreadStateException
IndexOutOfBoundsException InstantiationException InterruptedException
LayerInstantiationException MatchException NegativeArraySizeException NoSuchFieldException
NoSuchMethodException NullPointerException NumberFormatException
ReflectiveOperationException RuntimeException SecurityException
StringIndexOutOfBoundsException TypeNotPresentException UnsupportedOperationException
WrongThreadException
AbstractMethodError AssertionError BootstrapMethodError ClassCircularityError
ClassFormatError Error ExceptionInInitializerError IllegalAccessError
IncompatibleClassChangeError InstantiationError InternalError LinkageError
NoClassDefFoundError NoSuchFieldError NoSuchMethodError OutOfMemoryError
StackOverflowError ThreadDeath UnknownError UnsatisfiedLinkError
UnsupportedClassVersionError VerifyError VirtualMachineError
Deprecated FunctionalInterface Override SafeVarargs SuppressWarnings
""".split())


@dataclass(frozen=True)
class TypeDef:
    file_id: int
    name: str
    container: str  # dotted enclosing type names, "" at top level
    package: str

    @property
    def owner(self) -> str:
        return ".".join(p for p in (self.package, self.container) if p)

    @property
    def fqn(self) -> str:
        return f"{self.owner}.{self.name}" if self.owner else self.name

    @property
    def display(self) -> str:
        return f"{self.container}.{self.name}" if self.container else self.name


@dataclass(frozen=True)
class ForeignType:
    """A type defined in another repository: its name there, and the file (relative to that root)."""
    repo: str
    path: str
    name: str
    container: str
    package: str


@dataclass
class FileDeps:
    edges: dict[int, dict[str, bool]] = field(default_factory=dict)  # file id -> {type: import only}
    external: Counter = field(default_factory=Counter)  # package -> imports
    unresolved: list[str] = field(default_factory=list)
    resolved: dict[str, TypeDef] = field(default_factory=dict)  # simple name used -> the type it names


@dataclass(frozen=True)
class Dependent:
    file_id: int
    depth: int
    via: int  # the file id it depends on (the target at depth 1)


_AMBIGUOUS = object()


class DepGraph:
    """Dependency edges of the files of one refreshed index. Answers are computed on demand."""

    def __init__(self, index, root: Path | None, foreign=()) -> None:
        self.root = root
        self.index = index
        self.paths: dict[int, str] = {}
        self.packages: dict[int, str] = {}
        self.imports: dict[int, tuple] = {}
        for entry in index.file_entries():
            self.paths[entry.id] = entry.path
            self.packages[entry.id] = entry.package
            self.imports[entry.id] = entry.imports
        self.ids = {path: fid for fid, path in self.paths.items()}
        self.by_name: dict[str, list[TypeDef]] = defaultdict(list)
        self.by_fqn: dict[str, list[TypeDef]] = defaultdict(list)
        self.types_in: dict[int, list[TypeDef]] = defaultdict(list)
        self.owners: set[str] = set()
        for d in index.type_definitions():
            self._add_type(TypeDef(d.file_id, d.name, d.container, self.packages[d.file_id]))
        # Types of other repositories: one negative id per (repository, file).
        self.foreign: dict[int, tuple[str, str]] = {}  # id -> (repository, path)
        self.foreign_ids: dict[tuple[str, str], int] = {}
        for f in foreign:
            key = (f.repo, f.path)
            fid = self.foreign_ids.get(key)
            if fid is None:
                fid = self.foreign_ids[key] = -(len(self.foreign_ids) + 1)
                self.foreign[fid] = key
                self.paths[fid] = f"{f.repo}:{f.path}"
            self._add_type(TypeDef(fid, f.name, f.container, f.package))
        self._deps: dict[int, FileDeps] = {}
        self._lines: dict[int, list[str]] = {}
        self.confine = False  # a repository dx only reads: a file is read only from inside its root
        self.skip_paths: set[str] = set()  # files whose text is not read (changed since the index)

    def _add_type(self, t: TypeDef) -> None:
        self.by_name[t.name].append(t)
        self.by_fqn[t.fqn].append(t)
        self.types_in[t.file_id].append(t)
        self.owners.add(t.owner)

    def node(self, fid: int) -> tuple[str, str]:
        """(repository, path) of a file id: ("", path) for this graph's own files."""
        return self.foreign.get(fid) or ("", self.paths[fid])

    def find(self, path: str) -> int | None:
        fid = self.ids.get(path)
        if fid is None:
            folded = [f for p, f in self.ids.items() if p.lower() == path.lower()]
            fid = folded[0] if len(folded) == 1 else None
        return fid

    # --- one file ----------------------------------------------------------

    def deps(self, fid: int) -> FileDeps:
        if fid not in self._deps:
            self._deps[fid] = self._compute(fid)
        return self._deps[fid]

    def _compute(self, fid: int) -> FileDeps:
        imports = self.imports[fid]
        import_lines = {i.line for i in imports}
        own = {t.name for t in self.types_in.get(fid, ())}
        occurrences: dict[str, list[int]] = defaultdict(list)
        for name, line in self.index.occurrences_in_file(fid):
            if name in self.by_name and name not in own and line not in import_lines:
                occurrences[name].append(line)

        single: dict[str, set[str]] = defaultdict(set)  # simple name -> imported fqns
        wildcards: set[str] = set()
        static_types: list[str] = []
        result = FileDeps()
        for imp in imports:
            name, static, wildcard = imp.name, imp.static, imp.wildcard
            if wildcard:
                prefix = name[:-2]
                wildcards.add(prefix)
                if static:
                    static_types.append(prefix)
                internal = prefix in self.owners
                outside = prefix
            elif static:
                type_fqn = name.rpartition(".")[0]
                static_types.append(type_fqn)
                internal = type_fqn in self.by_fqn
                outside = type_fqn
            else:
                single[name.rpartition(".")[2]].add(name)
                internal = name in self.by_fqn
                outside = name
            if not internal:
                result.external[_package_of(outside, is_type=not wildcard)] += 1

        # A use written `Outer.Inner` names a nested type through its enclosing type; the
        # lines where the name also occurs on its own go through the lookup rules.
        qualified: list[TypeDef] = []
        bare: dict[str, list[int]] = {}
        for name, lines in occurrences.items():
            inner = [t for t in self.by_name[name] if t.container and t.file_id != fid]
            if not inner:
                bare[name] = lines
                continue
            text = self._source(fid)
            patterns = {t.container.rpartition(".")[2] for t in inner}
            pattern = _qualified_use(patterns, name)
            alone = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
            rest = []
            for line in lines:
                source = text[line - 1] if line <= len(text) else ""
                used = {m.group(1) for m in pattern.finditer(source)}
                qualified += [t for t in inner if t.container.rpartition(".")[2] in used]
                if not used or alone.search(pattern.sub("", source)):
                    rest.append(line)
            if rest:
                bare[name] = rest

        resolved: dict[str, TypeDef] = {}
        uses: list[TypeDef] = []
        for name in sorted(bare):
            found = self._resolve(fid, name, bare[name], single, wildcards)
            if isinstance(found, TypeDef):
                resolved[name] = found
                uses.append(found)
            elif found is _AMBIGUOUS:
                result.unresolved.append(name)
        # Shallow first, so that `A.B.C` can lean on `A.B` resolved through `A`.
        for t in sorted(set(qualified), key=lambda t: (t.container.count("."), t.container, t.name)):
            parts = t.container.split(".")
            if any(o is not None and o.file_id == t.file_id
                   for o in (resolved.get(parts[-1]), resolved.get(parts[0]))):
                resolved.setdefault(t.name, t)
                uses.append(t)

        edges: dict[int, dict[str, bool]] = defaultdict(dict)
        for t in uses:
            edges[t.file_id][t.display] = False
        for type_fqn in static_types:
            t = _one_file(self.by_fqn.get(type_fqn, ()))
            if t is not None:
                edges[t.file_id][t.display] = False
        for simple, fqns in single.items():
            if simple in bare:  # used on its own: resolved above
                continue
            for fqn in fqns:
                t = _one_file(self.by_fqn.get(fqn, ()))
                if t is not None:
                    edges[t.file_id].setdefault(t.display, True)
        edges.pop(fid, None)
        result.edges = dict(edges)
        result.resolved = resolved
        return result

    def _resolve(self, fid: int, name: str, lines: list[int], single: dict[str, set[str]],
                 wildcards: set[str]):
        candidates = [t for t in self.by_name[name] if t.file_id != fid]
        if not candidates:
            return None
        ambiguous = False

        def pick(found: list[TypeDef]) -> TypeDef | None:
            nonlocal ambiguous
            t = _one_file(found)
            if t is None and found:
                ambiguous = True
            return t

        def fall_through():
            return _AMBIGUOUS if ambiguous else None

        if name in single:  # (a) an explicit import decides the name
            return pick([t for t in candidates if t.fqn in single[name]]) or fall_through()
        package = self.packages[fid]
        found = pick([t for t in candidates if not t.container and t.package == package])  # (b)
        if found:
            return found
        if name in JAVA_LANG:
            return fall_through()
        found = pick([t for t in candidates if t.owner in wildcards])  # (c)
        if found:
            return found
        text = self._source(fid)  # (d)
        qualified = [t for t in candidates if t.owner and any(
            _names_fqn(text[line - 1], t.fqn) for line in lines if line <= len(text))]
        return pick(qualified) or fall_through()

    def _source(self, fid: int) -> list[str]:
        if fid not in self._lines:
            try:
                if self.root is None or fid < 0:
                    raise OSError("no source")
                path = self.paths[fid]
                if path in self.skip_paths:
                    raise OSError("changed since the index")
                data = read_inside(self.root, path) if self.confine else (self.root / path).read_bytes()
                self._lines[fid] = split_lines(data)
            except OSError:
                self._lines[fid] = []
        return self._lines[fid]

    def source(self, fid: int) -> list[str]:
        """The lines of one of this graph's own files ([] when unreadable or without a root)."""
        return self._source(fid)

    # --- what an imported metadata file keeps of one file ----------------------

    def export_record(self, fid: int, defined: set[str], index_of: dict[str, int]) -> dict:
        """The format 2 record of file `fid` (see dxit.imported) without path and hash: package,
        imports, dependencies inside the repository (as indexes given by `index_of`), and the names
        that may refer to another repository's types or members: `types` (names starting with an
        upper-case letter that do not resolve to a type of this repository), `qualified`
        (`Name.member` and `Name::member` written after one of those names) and `bare` (unqualified
        uses of a member that a static import from outside the repository may give: the imported
        member of a single static import, or, with a static wildcard import, every name that no
        definition of the repository has and that java.lang does not define). `defined` holds every
        definition name of the repository."""
        deps = self.deps(fid)
        imports = self.imports[fid]
        import_lines = {i.line for i in imports}
        own = {t.name for t in self.types_in.get(fid, ())}
        explicit = {i.name.rpartition(".")[2] for i in imports if not i.static and not i.wildcard}
        lines = self._source(fid)
        by_name: dict[str, list[int]] = defaultdict(list)
        for name, line in self.index.occurrences_in_file(fid):
            if line not in import_lines:
                by_name[name].append(line)
        types: dict[str, list[int]] = {}
        for name in sorted(by_name):
            if (name[:1].isupper() and name not in own and name not in deps.resolved
                    and (name not in JAVA_LANG or name in explicit)):
                types[name] = sorted(by_name[name])
        qualified: list[list] = []
        for name, found in types.items():
            pattern = re.compile(r"(?<![\w$])" + re.escape(name) + r"\s*(?:\.|::)\s*([A-Za-z_$][\w$]*)")
            for line in found:
                text = lines[line - 1] if line <= len(lines) else ""
                qualified.extend([name, m.group(1), line] for m in pattern.finditer(text))
        single: set[str] = set()
        wildcard = False
        for i in imports:
            if not i.static:
                continue
            owner = i.name[:-2] if i.wildcard else i.name.rpartition(".")[0]
            if owner in self.by_fqn:
                continue  # a type of this repository
            if i.wildcard:
                wildcard = True
            else:
                single.add(i.name.rpartition(".")[2])
        bare: dict[str, list[int]] = {}
        for name in sorted(by_name):
            if name in single or (wildcard and name not in defined and name not in JAVA_LANG):
                found = sorted(line for line in by_name[name]
                               if line <= len(lines) and is_bare(lines[line - 1], name))
                if found:
                    bare[name] = found
        edges = sorted(((index_of[self.paths[f]], *_names_of(t)) for f, t in deps.edges.items()
                        if f > 0 and self.paths.get(f) in index_of), key=lambda e: e[0])
        return {"package": self.packages[fid],
                "imports": [[i.name, int(i.static), int(i.wildcard)] for i in imports],
                "deps": [list(e) for e in edges], "types": types,
                "qualified": sorted(qualified, key=lambda q: (q[2], q[0], q[1])), "bare": bare}

    # --- dependents --------------------------------------------------------

    def dependents(self, target: int, depth: int) -> list[Dependent]:
        """Files that depend on `target`, each once at its smallest depth, sorted by depth then path."""
        found: list[Dependent] = []
        seen = {target}
        frontier = [target]
        for d in range(1, depth + 1):
            if not frontier:
                break
            wanted = set(frontier)
            names = sorted({t.name for f in frontier for t in self.types_in.get(f, ())})
            level: list[Dependent] = []
            for fid in sorted(self.index.files_using(names) - seen, key=self.paths.__getitem__):
                hits = [f for f in self.deps(fid).edges if f in wanted]
                if hits:
                    level.append(Dependent(fid, d, min(hits, key=self.paths.__getitem__)))
            found.extend(level)
            seen.update(x.file_id for x in level)
            frontier = [x.file_id for x in level]
        return found


def _names_of(types: dict[str, bool]) -> tuple[list[str], list[str]]:
    """(types used, types only imported), each sorted."""
    return (sorted(n for n, only in types.items() if not only), sorted(n for n, only in types.items() if only))


def is_bare(text: str, name: str) -> bool:
    """Whether `name` occurs in the line `text` without a qualifier (not after `.` or `::`)."""
    for m in re.finditer(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", text):
        before = text[:m.start()].rstrip()
        if not before.endswith(".") and not before.endswith("::"):
            return True
    return False


def _one_file(types) -> TypeDef | None:
    """The first of `types` when they all lie in one file, else None."""
    files = {t.file_id for t in types}
    return types[0] if len(files) == 1 else None


def _qualified_use(qualifiers: set[str], name: str) -> re.Pattern:
    """`Q.name` for any Q of `qualifiers`; group 1 is the Q found."""
    alternatives = "|".join(sorted((re.escape(q) for q in qualifiers), key=len, reverse=True))
    return re.compile(r"(?<![\w$])(" + alternatives + r")\s*\.\s*" + re.escape(name) + r"(?![\w$])")


def _names_fqn(line: str, fqn: str) -> bool:
    return re.search(r"(?<![\w$.])" + re.escape(fqn) + r"(?![\w$])", line) is not None


def _package_of(dotted: str, is_type: bool) -> str:
    """The package part of an imported name: the segments before the first capitalised one."""
    parts = dotted.split(".")
    package = []
    for part in parts:
        if part[:1].isupper():
            break
        package.append(part)
    if is_type and len(package) == len(parts):
        package = parts[:-1]
    return ".".join(package) or dotted
