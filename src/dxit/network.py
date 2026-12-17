"""The repository network: this repository, the repositories linked from it (dx link) and those they
link to, up to MAX_DEPTH links away with cycles cut, and the metadata files imported here (dx import).

    with load_network(root, index, stats, select) as net:   # select: "all" or one repository name
        net.members            # every repository reached, this one first
        net.selected           # the ones that answer: all of them, or this one and the one named
        net.origin(origin)     # the header's origin field: this index's, then `<name> <origin>` per other index
        net.lines()            # note and skipped lines for the reader
        net.graph(member)      # a DepGraph of that repository that also knows the others' types
        net.dependents(node, depth), net.member_refs(targets, member), net.edges()

Who is who. A repository's name follows the name rule of dxit.links. Kinds: `this`; `linked`, a link
of this repository; `via <repo>`, a link of a linked repository (up to MAX_DEPTH links away); and
`imported`, a metadata file of this repository's `.dixit/imports/`. An imported file whose name, or the
name it was exported under, is that of a linked or reached checkout is the same repository: the
checkout answers, and the network view says whether the file still describes it.

Freshness. A directly linked repository (through a verified links file, see dxit.links) has its index
refreshed before the answer, exactly like this repository's own: the header's origin field says
`<name> refreshed N` or `<name> cached`. Every other checkout (reached through a link of a link, or
through an unverified links file) is never written: its stored index is opened read-only and compared
with its files, and when they differ the answer comes from the stored index with the note
`note: <name> index is out of date (N files changed); run dx index there`. An imported file is as old as
its `generated` date; one older than STALE_DAYS days gets a note. Nothing here runs a program other
than `git ls-files` through dxit.common.run_git (the file list of each index), and the commit shown
for a checkout is read from the files of its git directory.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .common import DxError, count, git_dir, read_inside
from .filedeps import DepGraph

MAX_DEPTH = 3


# --- the commit of a checkout, read from its git directory -----------------------------------------

_HEX = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


SMALL_BYTES = 4096  # HEAD, a loose ref and commondir are one short line
PACKED_REFS_BYTES = 4 * 1024 * 1024


def _small_text(path: Path, limit: int = SMALL_BYTES, whole: bool = False) -> str:
    """At most `limit` bytes of a file of a neighbour's git directory, as text: its first line, or
    all of it when `whole`; stripped."""
    with open(path, "rb") as f:
        text = f.read(limit).decode("utf-8", errors="replace").strip()
    return text if whole else (text.splitlines() or [""])[0].strip()


def head_commit(root: Path) -> str:
    """The commit HEAD of the checkout at `root` names, read from the files of its git directory (HEAD,
    the loose ref it points to, packed-refs; no git process), or "" when it cannot be read that way."""
    gd = git_dir(Path(root))
    if gd is None:
        return ""
    common = gd
    try:
        written = _small_text(gd / "commondir") if (gd / "commondir").is_file() else ""
        if written:
            common = (gd / written).resolve()
            if common not in gd.resolve().parents:
                return ""  # a linked worktree's common directory is the .git folder above it
        head = _small_text(gd / "HEAD")
    except (OSError, ValueError):
        return ""
    if _HEX.fullmatch(head):
        return head
    if not head.startswith("ref:"):
        return ""
    ref = head[4:].strip()
    if not re.fullmatch(r"refs/[A-Za-z0-9._/-]+", ref) or ".." in ref:
        return ""
    for base in (gd, common):
        try:
            value = _small_text(base / ref)
        except OSError:
            continue
        if _HEX.fullmatch(value):
            return value
    try:
        for line in _small_text(common / "packed-refs", PACKED_REFS_BYTES, whole=True).splitlines():
            value, _, name = line.partition(" ")
            if name.strip() == ref and _HEX.fullmatch(value):
                return value
    except OSError:
        pass
    return ""


# --- the members ------------------------------------------------------------------------------------


@dataclass(eq=False)
class Member:
    name: str
    kind: str  # this | linked | via | imported
    root: Path | None = None  # None for an imported file
    via: str = ""  # kind via: the repository whose link reached it
    depth: int = 0
    writable: bool = False  # its index may be refreshed (written): this one, and direct links
    imported: object | None = None  # dxit.imported.ImportedRepo
    index: object | None = None  # dxit.symindex.Index, once opened
    origin: str = ""  # the origin word of its index ("" without one)
    state: str = ""  # freshness, as the network view prints it
    usable: bool = True  # it has data to answer from
    artifact: str = ""  # live: the Maven artifactId of the root pom (evidence, and a --repo alias)
    same_as: str = ""  # imported: the checkout of the same repository in this network
    changed: frozenset = frozenset()  # live, not refreshed: files that differ from its stored index
    left_out: int = 0  # lines of those files that an answer left out
    notes: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"via {self.via}" if self.kind == "via" else self.kind

    @property
    def live(self) -> bool:
        return self.root is not None

    @property
    def has_files(self) -> bool:
        """Whether it can say which of its files use what (a live index, or an imported format 2 file)."""
        if self.live:
            return self.index is not None
        return self.imported is not None and self.imported.format >= 2


@dataclass(frozen=True, order=True)
class Node:
    """One file of one repository of the network."""
    repo: str
    path: str


@dataclass(frozen=True)
class NetDependent:
    node: Node
    depth: int
    via: Node
    types: dict  # type display name -> only imported


@dataclass(frozen=True)
class RefRow:
    node: Node
    line: int
    enclosing: str
    how: str  # "" (qualified), "static import", "static import *", "inside the type"
    text: str  # the source line, "" for an imported file

    @property
    def name_match(self) -> bool:
        return self.how in ("static import *", "inside the type")


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    files: int  # files of source with an import of target's types
    declared: str  # the build declarations ("pom: g:a v ...; npm: ..."), "" when none
    no_index: bool = False  # an end is a checkout without an index: only the declaration is known


class Network:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.members: list[Member] = []
        self.selected: list[Member] = []
        self.has_links = False  # this repository has a links file with links in it
        self.notes: list[str] = []
        self.skipped: list[str] = []
        self.imported_skipped: list[tuple[str, str]] = []  # (name, reason) of unusable import files
        self._graphs: dict[int, object] = {}
        self._types: dict[int, list] = {}
        self._projects: dict[int, object] = {}

    def __enter__(self) -> "Network":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        for m in self.members:
            if m.index is not None and m.kind != "this":
                m.index.close()
                m.index = None

    # --- lookups --------------------------------------------------------------------------------

    @property
    def this(self) -> Member:
        return self.members[0]

    def member(self, name: str) -> Member | None:
        for m in self.members:
            if m.name == name and not m.same_as:
                return m
        return None

    def resolve(self, name: str) -> Member | None:
        """The repository `name` names: its name, the checkout an imported file of that name describes,
        or a Maven artifactId that identifies exactly one live repository (DxError when several)."""
        found = self.member(name)
        if found is None:
            same = [m for m in self.members if m.name == name and m.same_as]
            found = self.member(same[0].same_as) if same else None
        if found is None:
            named = [m for m in self.members if m.live and m.artifact == name]
            if len(named) > 1:
                raise DxError(f"'{name}' is the artifactId of {len(named)} repositories "
                              f"({', '.join(m.name for m in named)}); use the folder name")
            found = named[0] if named else None
        return found

    def others(self) -> list[Member]:
        """The selected repositories other than this one that can answer."""
        return [m for m in self.selected if m.kind != "this" and m.usable]

    def answering(self) -> list[Member]:
        """This repository, then the others that can say which of their files use what."""
        return [m for m in self.selected if m.usable and m.has_files]

    def show(self, node: Node) -> str:
        """A row's path: as it is for this repository, `<repo>:<path>` for another."""
        return node.path if node.repo == self.this.name else f"{node.repo}:{node.path}"

    # --- the header and the lines under it ----------------------------------------------------

    def origin(self, this_origin: str) -> str:
        parts = [this_origin] + [f"{m.name} {m.origin}" for m in self.selected
                                 if m.kind != "this" and m.index is not None and m.origin]
        return ", ".join(parts)

    def lines(self) -> list[str]:
        """Note lines (links ignored, indexes out of date, stored rows left out, old imported files), then
        skipped lines. Call after the answer is worked out: it counts what the answer left out."""
        out = list(self.notes)
        for m in self.selected:
            out += m.notes
            if m.kind in ("this", "imported") or m.index is None:
                continue
            if m.index.rejected_count():
                out.append(f"note: {m.name}: {count(m.index.rejected_count(), 'stored row')} of its index "
                           "failed the checks and were left out; run dx index there")
            if m.left_out:
                out.append(f"note: {m.name}: {count(m.left_out, 'line')} of files changed since its index "
                           "left out; run dx index there")
        return out + self.skipped

    def read_source(self, member: Member, path: str):
        """The lines of a file of a live repository, or [] when it cannot be read: a path that does not
        resolve to a place inside the repository is never read (see dxit.common.read_inside)."""
        from .common import read_inside, split_lines

        try:
            return split_lines(read_inside(member.root, path))
        except OSError:
            return []

    def format1_lines(self, view: str) -> list[str]:
        """A line per selected format 1 import, saying it cannot give `view`."""
        return [f"note: imported {m.name} is a format 1 file: it gives definitions only, no {view};"
                " export it again with this dx" for m in self.selected
                if m.kind == "imported" and m.usable and m.imported.format < 2]

    # --- types, graphs and coordinates ---------------------------------------------------------

    def types_of(self, member: Member) -> list:
        """The types `member` defines, as dxit.filedeps.ForeignType."""
        from .filedeps import ForeignType
        from .symindex import TYPE_KINDS

        key = id(member)
        if key not in self._types:
            out = []
            if member.live and member.index is not None:
                files = {e.id: (e.path, e.package) for e in member.index.file_entries()}
                for d in member.index.type_definitions():
                    path, package = files[d.file_id]
                    out.append(ForeignType(member.name, path, d.name, d.container, package))
            elif member.imported is not None:
                out = [ForeignType(member.name, d.path, d.name, d.container, d.package)
                       for d in member.imported.definitions if d.kind in TYPE_KINDS]
            self._types[key] = out
        return self._types[key]

    def foreign_for(self, member: Member) -> list:
        return [t for m in self.selected if m is not member and m.usable for t in self.types_of(m)]

    def graph(self, member: Member):
        """The dependency graph of `member`, knowing the types of the other selected repositories;
        None when it has no file data (a format 1 import, a checkout without an index)."""
        from .filedeps import DepGraph

        key = id(member)
        if key not in self._graphs:
            if not member.usable or not member.has_files:
                self._graphs[key] = None
            elif member.live:
                graph = DepGraph(member.index, member.root, self.foreign_for(member))
                if member.kind != "this":
                    graph.confine, graph.skip_paths = True, set(member.changed)
                self._graphs[key] = graph
            else:
                self._graphs[key] = ImportedGraph(member.imported, self.foreign_for(member))
        return self._graphs[key]

    def project(self, member: Member):
        """The build coordinates of `member` (dxit.coords.build_project; an imported file holds Maven
        coordinates only), or None."""
        from .buildinfo import Coordinate, MavenProject
        from .coords import build_project

        key = id(member)
        if key not in self._projects:
            if member.live:
                self._projects[key] = build_project(member.root)
            elif member.imported is not None and member.imported.artifacts:
                r = member.imported
                self._projects[key] = MavenProject([Coordinate(*c) for c in r.artifacts],
                                                   [Coordinate(*c) for c in r.dependencies])
            else:
                self._projects[key] = None
        return self._projects[key]

    def project_notes(self) -> list[str]:
        """A note per repository whose build files were refused or skipped."""
        return [f"note: {m.name}: {n}" for m in self.members
                for n in (getattr(self._projects.get(id(m)), "notes", None) or [])]

    def node_of(self, member: Member, graph, fid: int) -> Node:
        repo, path = graph.node(fid)
        return Node(repo or member.name, path)

    def _candidates(self, member: Member, graph, names: list[str]) -> set[int]:
        if isinstance(graph, ImportedGraph):
            return graph.candidates(names)
        return graph.index.files_using(names)

    def type_names(self, node: Node) -> set[str]:
        m = self.member(node.repo)
        graph = self.graph(m) if m is not None else None
        if graph is None:
            return set()
        fid = graph.ids.get(node.path)
        return {t.name for t in graph.types_in.get(fid, ())} if fid is not None else set()

    # --- dependents across repositories ---------------------------------------------------------

    def dependents(self, start: Node, depth: int) -> list[NetDependent]:
        """Files of every answering repository that depend on `start`, each once at its smallest
        depth, by depth, then repository (in network order), then path."""
        frontier, seen = {start}, {start}
        found: list[NetDependent] = []
        for d in range(1, depth + 1):
            names = sorted({n for node in frontier for n in self.type_names(node)})
            if not names:
                break
            level: list[NetDependent] = []
            for m in self.answering():
                graph = self.graph(m)
                for fid in sorted(self._candidates(m, graph, names), key=graph.paths.__getitem__):
                    node = self.node_of(m, graph, fid)
                    if node in seen:
                        continue
                    hits = [(self.node_of(m, graph, key), types) for key, types in graph.deps(fid).edges.items()]
                    hits = [h for h in hits if h[0] in frontier]
                    if hits:
                        via, types = min(hits, key=lambda h: h[0])
                        level.append(NetDependent(node, d, via, types))
            found += level
            seen.update(x.node for x in level)
            frontier = {x.node for x in level}
            if not frontier:
                break
        return found

    # --- uses of one member of a type, across repositories ----------------------------------------

    def find_types(self, qualifier: str, member_name: str) -> list[tuple[Member, object]]:
        """[(repository, ForeignType)]: the types named by `qualifier` (`Type`, `Outer.Type` or
        `pkg.Type`) that define a member `member_name`, in the selected repositories; only this
        repository's when it has one."""
        from .filedeps import TypeDef

        simple = qualifier.rpartition(".")[2]
        out = []
        for m in self.selected:
            if not m.usable:
                continue
            for t in self.types_of(m):
                if t.name != simple:
                    continue
                fqn = TypeDef(0, t.name, t.container, t.package).fqn
                if fqn != qualifier and not fqn.endswith("." + qualifier):
                    continue
                container = f"{t.container}.{t.name}" if t.container else t.name
                if any(d.name == member_name and d.container == container and d.path == t.path
                       for d in self._definitions(m, member_name)):
                    out.append((m, t))
        here = [x for x in out if x[0] is self.this]
        return here or out  # a type of this repository wins over same-named ones elsewhere

    def _definitions(self, m: Member, name: str) -> list:
        if m.live:
            return m.index.definitions(name) if m.index is not None else []
        return [d for d in m.imported.definitions if d.name == name]

    def member_refs(self, targets: list[tuple[Member, object]], member_name: str) -> list[RefRow]:
        """The lines of every answering repository that use member `member_name` of one of
        `targets`: written `Type.member` or `Type::member` where `Type` resolves to the target by the
        file's own package and imports (import-resolved); used bare in a file with a single static
        import of it (import-resolved) or a static wildcard import of its type (name-match); used
        bare inside the target type itself (name-match)."""
        from .filedeps import TypeDef

        keys = {(m.name, TypeDef(0, t.name, t.container, t.package).fqn) for m, t in targets}
        simple_names = {t.name for _m, t in targets}
        fqns = {fqn for _r, fqn in keys}
        rows: list[RefRow] = []
        for m in self.answering():
            graph = self.graph(m)
            own_files = {t.path: t for tm, t in targets if tm is m}
            shadowing = {d.path for d in self._definitions(m, member_name)}
            per_file = self._uses_of_member(m, graph, member_name, simple_names)
            for fid, found in sorted(per_file.items(), key=lambda x: graph.paths[x[0]]):
                path = graph.paths[fid]
                resolved = graph.deps(fid).resolved
                static_one = any(i.static and not i.wildcard and i.name.rpartition(".")[0] in fqns
                                 and i.name.rpartition(".")[2] == member_name for i in graph.imports[fid])
                static_all = any(i.static and i.wildcard and i.name[:-2] in fqns for i in graph.imports[fid])
                import_lines = {i.line for i in graph.imports[fid] if i.line}
                if m.live and path in m.changed:
                    m.left_out += len(found)  # its index is behind this file: the lines would not match
                    continue
                lines = graph.source(fid) if m.live else []
                for line, qualifiers, bare, enclosing in found:
                    if line in import_lines:
                        continue
                    how = None
                    for q in qualifiers:
                        t = resolved.get(q)
                        if t is not None and self._target_key(m, graph, t) in keys:
                            how = ""
                        elif path in own_files and q == own_files[path].name:
                            how = ""  # the type names itself
                    if how is None and bare:
                        if path not in shadowing and static_one:
                            how = "static import"
                        elif path not in shadowing and static_all:
                            how = "static import *"
                        elif path in own_files and self._inside(m, own_files[path], line):
                            how = "inside the type"
                    if how is None:
                        continue
                    text = lines[line - 1].strip() if line <= len(lines) else ""
                    rows.append(RefRow(Node(m.name, path), line, enclosing, how, text))
        return rows

    def _target_key(self, m: Member, graph, t) -> tuple[str, str]:
        repo, _path = graph.node(t.file_id)
        return (repo or m.name, t.fqn)

    def _uses_of_member(self, m: Member, graph, member_name: str, simple_names: set[str]):
        """{file id: [(line, qualifiers written before the member, used bare, enclosing member)]} for
        the lines of `m` that name `member_name`."""
        from .filedeps import is_bare

        out: dict[int, list] = {}
        if m.live:
            pattern = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*(?:\.|::)\s*" + re.escape(member_name) + r"(?![\w$])")
            by_path: dict[str, list] = {}
            for r in m.index.references(member_name):
                by_path.setdefault(r.path, []).append(r)
            for path, found in by_path.items():
                fid = graph.ids.get(path)
                if fid is None:
                    continue
                lines = graph.source(fid)
                for r in found:
                    text = lines[r.line - 1] if r.line <= len(lines) else ""
                    qualifiers = {q.group(1) for q in pattern.finditer(text)} & simple_names
                    out.setdefault(fid, []).append((r.line, qualifiers, is_bare(text, member_name), r.enclosing))
            return out
        for i, f in enumerate(m.imported.files, 1):
            entries: dict[int, list] = {}
            for q, name, line in f.qualified:
                if name == member_name and q in simple_names:
                    entries.setdefault(line, [set(), False])[0].add(q)
            for line in f.bare.get(member_name, ()):
                entries.setdefault(line, [set(), False])[1] = True
            if entries:
                out[i] = [(line, q, b, self._enclosing(m, f.path, line)) for line, (q, b) in sorted(entries.items())]
        return out

    def _inside(self, m: Member, t, line: int) -> bool:
        container = t.container
        for d in self._definitions(m, t.name):
            if d.path == t.path and d.container == container and d.start_line <= line <= d.end_line:
                return True
        return False

    def _enclosing(self, m: Member, path: str, line: int) -> str:
        """The innermost recorded definition of an imported file that holds the line."""
        best = None
        for d in m.imported.definitions:
            if d.path == path and d.start_line <= line <= d.end_line:
                if best is None or (d.end_line - d.start_line) < (best.end_line - best.start_line):
                    best = d
        return best.name if best is not None else ""

    # --- the network view ---------------------------------------------------------------------

    def edges(self) -> list[Edge]:
        """Who uses whom among the usable repositories: files of A with an import line that names a
        type of B (as dx repos counts), with the build declarations of B in A where there are some."""
        from .links import declarations, evidence

        # A checkout without an index still has a pom: its declarations count, its code use does not.
        usable = [m for m in self.selected if (m.usable or m.live) and not m.same_as]
        out: list[Edge] = []
        for a in usable:
            files_of_a = self._file_imports(a)
            used = (count_uses(files_of_a, self.fqns(a), {b.name: self.fqns(b) for b in usable if b is not a})
                    if files_of_a is not None else {})
            for b in usable:
                if a is b:
                    continue
                files = len(used.get(b.name, ()))
                declared = "; ".join(evidence(d, art, b.name) for d, art in
                                     declarations(self.project(a), self.project(b)))
                if files or declared:
                    out.append(Edge(a.name, b.name, files, declared,
                                    a.index is None and a.live or b.index is None and b.live))
        return out

    def fqns(self, m: Member) -> set[str]:
        """The fully qualified names of the types `m` defines."""
        from .filedeps import TypeDef

        return {TypeDef(0, t.name, t.container, t.package).fqn for t in self.types_of(m)}

    def _file_imports(self, m: Member) -> list[tuple[str, tuple]] | None:
        """[(path, imports)] of a repository's files, or None when it cannot say."""
        from .symindex import Import

        if m.live:
            if m.index is None:
                return None
            return [(e.path, e.imports) for e in m.index.file_entries()]
        if m.imported is None or m.imported.format < 2:
            return None
        return [(f.path, tuple(Import(n, s, w, 0) for n, s, w in f.imports)) for f in m.imported.files]


def count_uses(files, local: set[str], others: dict[str, set[str]]) -> dict[str, dict[str, set[str]]]:
    """{other repository: {path: names it uses}}: a file uses another repository when one of its import
    lines names a type that repository defines (by fully qualified name), a static import names a
    member of one, or a wildcard import names a package or type in which it defines one. A type that
    `local` (the file's own repository) defines is never credited. `files` is [(path, imports)]."""
    types: dict[str, set[str]] = {}
    scopes: dict[str, set[str]] = {}
    for name, fqns in others.items():
        types[name] = fqns - local
        scopes[name] = {fqn.rpartition(".")[0] for fqn in types[name]}
    used: dict[str, dict[str, set[str]]] = {name: {} for name in others}
    for path, imports in files:
        for imp in imports:
            written = imp.name
            base = written[:-2] if imp.wildcard and written.endswith(".*") else written
            if imp.static and not imp.wildcard and not any(base in types[n] for n in others):
                base = base.rpartition(".")[0]  # import static a.B.member names the type a.B
            for name in others:
                hit = (base in scopes[name]) if imp.wildcard and not imp.static else (base in types[name])
                if hit:
                    used[name].setdefault(path, set()).add(written if imp.wildcard and not imp.static else base)
    return used


# --- imported files as graphs --------------------------------------------------------------------


class _ImportedIndex:
    """The accessors of dxit.symindex.Index that DepGraph reads, answered from a format 2 file. Its
    identifier occurrences are the names the exporter recorded as possibly outside its repository."""

    def __init__(self, repo) -> None:
        from .symindex import TYPE_KINDS

        self.repo = repo
        self.ids = {f.path: i for i, f in enumerate(repo.files, 1)}
        self.extra: dict[str, int] = {}
        for d in repo.definitions:
            if d.kind in TYPE_KINDS and d.path not in self.ids and d.path not in self.extra:
                self.extra[d.path] = len(repo.files) + len(self.extra) + 1
        self.packages = {d.path: d.package for d in repo.definitions}

    def file_entries(self):
        from .symindex import FileEntry, Import

        out = [FileEntry(i, f.path, f.package, tuple(Import(n, s, w, 0) for n, s, w in f.imports))
               for i, f in enumerate(self.repo.files, 1)]
        out += [FileEntry(i, path, self.packages.get(path, ""), ()) for path, i in self.extra.items()]
        return out

    def type_definitions(self):
        from .symindex import TYPE_KINDS, TypeDefinition

        defs = [d for d in self.repo.definitions if d.kind in TYPE_KINDS]
        ids = {**self.ids, **self.extra}
        rows = sorted(((ids[d.path], d.start_line, d.name, d.container) for d in defs))
        return [TypeDefinition(fid, name, container) for fid, _line, name, container in rows]

    def occurrences_in_file(self, fid: int):
        if not 1 <= fid <= len(self.repo.files):
            return []
        return [(name, line) for name, lines in self.repo.files[fid - 1].types.items() for line in lines]

    def files_using(self, names) -> set[int]:
        wanted = set(names)
        return {i for i, f in enumerate(self.repo.files, 1) if wanted & f.types.keys()}


class ImportedGraph(DepGraph):
    """A DepGraph of an imported format 2 file: edges to other repositories are resolved from the
    recorded names by the same rules; edges inside it are the ones the exporter recorded."""

    def __init__(self, repo, foreign) -> None:
        super().__init__(_ImportedIndex(repo), None, foreign)
        self.stored = {i: f.deps for i, f in enumerate(repo.files, 1)}
        self.users: dict[int, set[int]] = {}
        for i, deps in self.stored.items():
            for index, _used, _only in deps:
                self.users.setdefault(index + 1, set()).add(i)
        # The names written in import lines (a live index has them as occurrences too).
        self.imported_names = {i: {part for name, _s, _w in f.imports for part in name.split(".")}
                               for i, f in enumerate(repo.files, 1)}

    def _compute(self, fid: int):
        result = super()._compute(fid)
        for index, used, only in self.stored.get(fid, ()):
            edges = result.edges.setdefault(index + 1, {})
            for t in used:
                edges[t] = False
            for t in only:
                edges.setdefault(t, True)
        return result

    def candidates(self, names) -> set[int]:
        """Files that may depend on a file defining one of `names`: the recorded names, and the
        recorded users of this repository's own files that define one."""
        wanted = set(names)
        owners = {fid for fid, types in self.types_in.items() if fid > 0 and any(t.name in wanted for t in types)}
        found = set(self.index.files_using(names))
        found |= {fid for fid, parts in self.imported_names.items() if parts & wanted}
        for fid in owners:
            found |= self.users.get(fid, set())
        return found


# --- loading -------------------------------------------------------------------------------------


def _walk_links(root: Path, this: Member, net: Network) -> None:
    """Add the checkouts reached through links (breadth first, up to MAX_DEPTH, cycles and second
    repositories of one name left out) to `net.members`. Only the links of a verified links file (one
    that `dx link` wrote on this machine for that very root) are followed; the others are counted and
    named in one note, and nothing at their targets is touched."""
    from .links import NOTE_KEY, artifact_id, read_links, repo_name, target_problem

    own = read_links(root)
    net.has_links = bool(own.links)
    net.skipped += [f"skipped: {p}" for p in own.problems]
    ignored = 0 if own.verified else len(own.links)
    key_damaged = own.key_damaged
    seen = {os.path.normcase(str(Path(root).resolve()))}
    names = {this.name}
    queue = [(link, this, 1) for link in own.links] if own.verified else []
    while queue:
        link, parent, depth = queue.pop(0)
        target, why = target_problem(link.path, parent.root)
        if target is None:
            if why != "this repository":
                net.skipped.append(f"skipped: link {link.name} of {parent.name}: {why}")
            continue
        key = os.path.normcase(str(target))
        if key in seen:
            continue  # a cycle, or a second way to a repository already reached
        seen.add(key)
        name = repo_name(target)
        if name in names:
            net.skipped.append(f"skipped: link {link.name} of {parent.name}: another repository is named {name}")
            continue
        names.add(name)
        m = Member(name, "linked" if depth == 1 else "via", root=target, artifact=artifact_id(target),
                   via="" if depth == 1 else parent.name, depth=depth, writable=depth == 1)
        net.members.append(m)
        if depth < MAX_DEPTH:
            sub = read_links(target)
            net.skipped += [f"skipped: links of {name}: {p}" for p in sub.problems]
            key_damaged = key_damaged or sub.key_damaged
            if sub.verified:
                queue += [(sub_link, m, depth + 1) for sub_link in sub.links]
            else:
                ignored += len(sub.links)
    if ignored:
        net.notes.append(f"note: {count(ignored, 'link')} ignored: not made by dx link on this machine; "
                         "run dx link (or dx link --discover) to create them again")
    if key_damaged:
        net.notes.append("note: " + NOTE_KEY)


@contextmanager
def listing(root: Path, select: str = "all"):
    """Around an answer across the network: list the Java files of this repository and of the
    checkouts the answer will open, all at once (see dxit.symindex.prefetch_java_files), and drop
    any listing left unused at the end."""
    from .links import artifact_id, repo_name
    from .symindex import forget_prefetched, prefetch_java_files

    net = Network(Path(root))
    this = Member(repo_name(root), "this", root=Path(root), artifact=artifact_id(root))
    net.members.append(this)
    _walk_links(root, this, net)
    roots = [m.root for m in net.members if select in ("all", m.name) or m is this]
    try:
        prefetch_java_files(roots)
        yield
    finally:
        forget_prefetched()


def load_network(root: Path, index, stats, select: str = "all") -> Network:
    """The network of the repository at `root`, whose own index is `index` (refreshed, with `stats`).
    `select` is "all" or the name of one repository; DxError when no repository has that name. The
    selected checkouts' indexes are opened: refreshed when directly linked through a verified links
    file, else read-only and checked against their files."""
    from .imported import load_imported_checked
    from .links import artifact_id, repo_name
    from .symindex import answer_status

    net = Network(Path(root))
    origin = answer_status(stats)[0]
    net.members.append(Member(repo_name(root), "this", root=Path(root), artifact=artifact_id(root), writable=True, index=index,
                              origin=origin, state=origin))
    _walk_links(root, net.this, net)
    live_names = {m.name for m in net.members}
    repos, net.imported_skipped = load_imported_checked(root)
    for r in repos:
        # The same repository as a checkout of the network: by the name it was imported under, or by
        # the name it was exported under (that of another checkout than this one).
        same = r.name if r.name in live_names else r.repo if r.repo in live_names and r.repo != net.this.name else ""
        net.members.append(Member(r.name, "imported", imported=r, same_as=same))
    _select(net, select)
    _open(net)
    return net


def _select(net: Network, select: str) -> None:
    if select == "all":
        net.selected = [m for m in net.members if not m.same_as]
        return
    chosen = net.resolve(select)
    if chosen is None:
        reason = dict(net.imported_skipped).get(select)
        if reason:
            raise DxError(f"imported repo '{select}' is not usable: {reason}")
        if len([m for m in net.members if m.live]) == 1:
            raise DxError(f"no imported repo named '{select}'")
        raise DxError(f"no linked or imported repo named '{select}'")
    net.selected = [net.this] + ([chosen] if chosen is not net.this else [])


def _open(net: Network) -> None:
    from .symindex import answer_status, open_index, open_index_read_only

    for m in net.members:
        if m.kind == "imported":
            days = m.imported.age_days()
            m.state = f"exported {m.imported.date}" + (f", {count(days, 'day')} old" if days is not None else "")
            if days is not None and days > _stale_days():
                m.notes.append(f"note: imported {m.name} is {count(days, 'day')} old ({m.imported.date})")
    for m in net.selected:
        if m.kind in ("this", "imported"):
            continue
        if m.writable:
            try:
                m.index = open_index(m.root)
                stats = m.index.refresh()
            except DxError as e:
                m.usable, m.state = False, "unusable"
                m.notes.append(f"note: {m.name}: {e}")
                if m.index is not None:
                    m.index.close()
                    m.index = None
                continue
            m.origin, notes = answer_status(stats)
            m.state = m.origin
            m.notes += [f"note: {m.name}: {n.removeprefix('note: ')}" for n in notes]
            _vet(m)
            continue
        m.index = open_index_read_only(m.root)
        if m.index is None:
            m.usable, m.state = False, "no index"
            m.notes.append(f"note: {m.name} has no index that this dx can read; run dx index there")
            continue
        changed = m.index.pending_changes()
        m.changed = frozenset(m.index.changed_paths)
        _vet(m)
        m.origin = "cached"
        if changed:
            m.state = f"out of date ({count(changed, 'file')} changed)"
            m.notes.append(f"note: {m.name} index is out of date ({count(changed, 'file')} changed); "
                           "run dx index there")
        else:
            m.state = "current"


def _vet(m: Member) -> None:
    """Check every stored row of a reached repository's index that a graph or a view will use now, so
    that the notes are complete before the answer starts (the rest is checked when it is read)."""
    m.index.untrusted = True
    m.index.vet()
    m.index.file_entries()
    m.index.type_definitions()


def _stale_days() -> int:
    from .imported import STALE_DAYS

    return STALE_DAYS


def checkout_differs(member: Member, imported) -> int | None:
    """How many files of an imported format 2 file differ from the checkout `member` (by the SHA-256
    of the bytes with CRLF made LF; files on one side only count too), or None when it cannot say."""
    import hashlib

    if imported.format < 2 or member.index is None:
        return None
    recorded = {f.path: f.sha256 for f in imported.files}
    paths = member.index.files()
    differ = 0
    for path in paths:
        try:
            data = read_inside(member.root, path)
        except OSError:
            differ += 1
            continue
        if recorded.pop(path, None) != hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest():
            differ += 1
    return differ + len(recorded)
