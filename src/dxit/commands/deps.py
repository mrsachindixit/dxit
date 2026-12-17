"""dx deps, dx dependents: the file dependency map of a Java repo (see dxit.filedeps)."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from ..common import DxError, find_root

PRECISION = "import-resolved"
MAX_TYPES = 5
MAX_PACKAGES = 10
MAX_DEPTH = 5

SCOPE = """\
Resolves type names to files of this repo by Java's import and package rules (single-type,
same-package, wildcard and static imports, fully qualified names), without type checking.
Not seen: inherited members and nested types, types used only through var, reflection,
Javadoc. A type parameter, local class, variable or method named like a repo type gives a
false edge. A name that several files could define is dropped and counted in the
`unresolved:` line of `deps`. `--limit` of `dependents` counts file lines only."""

CLASSES_SCOPE = """\
--classes [FOLDER] answers from compiled classes instead (precision exact, depth 1, read
with the JDK's javap as dx callers does): the files whose classes name one of FILE's
classes in their constant pool, descriptors or generic signatures. It sees what the
source rules above miss (fully qualified names, inherited nested types, var, generic
signatures) but not constants javac copies into the user, source-only annotations,
reflection, or source changed since the last build. A class is mapped to a file by its
package and SourceFile; `unmapped:` counts classes that map to no single file. Classes
come from FOLDER (a class folder or jar, repeatable), else from target/classes,
target/test-classes, build/classes/java/main, build/classes/java/test and
out/production/*. Put FILE before a bare --classes."""


REPO_SCOPE = """\
--repo all (or --repo NAME) also answers from the linked repositories (dx link) and the imported
metadata files (dx import, format 2), each resolving names by its own package and imports: a row of
another repository is written <repo>:<path>. A linked repository's index is refreshed first; one
reached through a link of a link is only read, with a note when it is out of date."""


def register(sub) -> None:
    p = sub.add_parser("deps", help="the files of this repo that a file depends on (Java, Python)",
                       description="List the files of this repo that FILE uses types from.\n" + SCOPE
                       + "\n\n" + REPO_SCOPE + " With --repo, FILE may also be <repo>:<path>.",
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file")
    p.add_argument("--json", action="store_true", help="print JSON")
    _add_repo_option(p)
    p.set_defaults(func=run)

    p = sub.add_parser("dependents", help="the files of this repo that depend on a file (Java, Python, or --classes)",
                       description="List the files of this repo that use types from FILE.\n" + SCOPE
                       + "\n\n" + REPO_SCOPE + " With --repo, FILE may also be <repo>:<path> or a type"
                       " name (Type, Outer.Type or pkg.Type), and --depth crosses repositories.\n\n"
                       + CLASSES_SCOPE,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file")
    p.add_argument("--depth", type=int, default=1,
                   help=f"also list dependents of dependents, up to this depth (1 to {MAX_DEPTH}, default 1)")
    p.add_argument("--limit", type=int, default=200, help="most file lines to print (default 200)")
    p.add_argument("--json", action="store_true", help="print JSON")
    _add_repo_option(p)
    p.add_argument("--classes", action="append", nargs="?", const="", metavar="FOLDER",
                   help="answer from compiled classes (exact): the files whose classes refer to FILE's classes;"
                        " FOLDER is a class folder or jar (repeatable), default the build output folders")
    p.set_defaults(func=run)


def _add_repo_option(p) -> None:
    p.add_argument("--repo", metavar="NAME|all",
                   help="also answer from linked repositories and imported metadata files, or from one of them")


def run(args: argparse.Namespace) -> str:
    if args.command == "dependents" and args.depth > MAX_DEPTH:
        raise DxError(f"--depth must be between 1 and {MAX_DEPTH}")
    from ..languages import language_of

    if language_of(args.file) == "python":
        if getattr(args, "classes", None) is not None:
            raise DxError("--classes reads compiled Java classes; it does not apply to a .py file")
        return _run_python(args)
    if args.command == "dependents" and args.classes is not None:
        from .exact import run_dependents

        return run_dependents(args)
    if getattr(args, "repo", None):
        return _run_network(args)
    root, rel = _locate(args.file)

    from ..filedeps import DepGraph
    from ..symindex import answer_status, open_index

    with open_index(root) as index:
        stats = index.refresh()
        graph = DepGraph(index, root)
        fid = graph.find(rel)
        if fid is None:
            raise DxError(f"not in the index: {rel} (git-ignored, or not a Java file of {root.name})")
        origin, notes = answer_status(stats)
        if args.command == "deps":
            return _deps(graph, fid, origin, notes, args.json)
        return _dependents(graph, fid, origin, notes, args)


def _locate(arg: str) -> tuple[Path, str]:
    """(repo root, path of the file relative to it with '/')."""
    shown = arg.replace("\\", "/")
    file = Path(arg)
    if file.suffix not in (".java", ".py"):
        raise DxError(f"unsupported file type '{file.suffix}' (only .java and .py): {shown}")
    if not file.is_file():
        raise DxError(f"file not found: {shown}")
    root = find_root(arg)
    return root, file.resolve().relative_to(root).as_posix()


def _names(types: dict[str, bool]) -> tuple[list[str], list[str]]:
    """(types used, types only imported), each sorted."""
    return (sorted(n for n, only in types.items() if not only),
            sorted(n for n, only in types.items() if only))


def _shown(types: dict[str, bool]) -> str:
    used, imported = _names(types)
    items = sorted([*used, *(f"{n} (import only)" for n in imported)])
    if len(items) > MAX_TYPES:
        items = [*items[:MAX_TYPES], f"+{len(items) - MAX_TYPES} more"]
    return ", ".join(items)


def _note_field(notes: list[str]) -> dict:
    """The JSON form of the note lines: {"note": text} when there is one."""
    return {"note": notes[0].removeprefix("note: ")} if notes else {}


def _deps(graph, fid: int, origin: str, notes: list[str], as_json: bool) -> str:
    path = graph.paths[fid]
    result = graph.deps(fid)
    edges = sorted(result.edges.items(), key=lambda e: graph.paths[e[0]])
    packages = sorted(result.external.items(), key=lambda p: (-p[1], p[0]))
    if as_json:
        return _json({
            "file": path, "command": "deps", "precision": PRECISION, "origin": origin, **_note_field(notes),
            "deps": [{"path": graph.paths[f], "types": used, "import_only": imported}
                     for f, types in edges for used, imported in [_names(types)]],
            "external": {"imports": sum(result.external.values()),
                         "packages": [{"package": p, "count": n} for p, n in packages]},
            "unresolved": sorted(result.unresolved),
        })
    rows = [f"# {path}  deps  {len(edges)} file(s)  {PRECISION}  {origin}", *notes]
    rows += [f"{graph.paths[f]}  {_shown(types)}" for f, types in edges]
    rows.append(f"external: {sum(result.external.values())} import(s) from {len(packages)} package(s)"
                " outside this repo")
    rows += [f"  {p}  {n}" for p, n in packages[:MAX_PACKAGES]]
    if result.unresolved:
        rows.append(f"unresolved: {len(result.unresolved)} name(s)")
    return "\n".join(rows) + "\n"


def _dependents(graph, fid: int, origin: str, notes: list[str], args: argparse.Namespace) -> str:
    path = graph.paths[fid]
    found = graph.dependents(fid, args.depth)
    shown, rest = found[: args.limit], found[args.limit:]
    if args.json:
        entries = []
        for d in shown:
            used, imported = _names(graph.deps(d.file_id).edges[d.via])
            entries.append({"path": graph.paths[d.file_id], "depth": d.depth,
                            "via": graph.paths[d.via], "types": used, "import_only": imported})
        return _json({"file": path, "command": "dependents", "precision": PRECISION, "origin": origin,
                      **_note_field(notes),
                      "depth": args.depth, "count": len(found), "dependents": entries,
                      "more": len(rest)})
    rows = [f"# {path}  dependents  {len(found)} file(s)  {PRECISION}  {origin}", *notes]
    counts: dict[int, int] = {}
    for d in found:
        counts[d.depth] = counts.get(d.depth, 0) + 1
    level = 1
    for d in shown:
        if d.depth != level:
            level = d.depth
            rows.append(f"depth {level}: {counts[level]} file(s)")
        if d.depth == 1:
            rows.append(f"{graph.paths[d.file_id]}  {_shown(graph.deps(d.file_id).edges[fid])}")
        else:
            rows.append(f"{graph.paths[d.file_id]}  via {graph.paths[d.via]}")
    if rest:
        rows.append(f"{len(rest)} more file(s)")
    return "\n".join(rows) + "\n"


def _json(data) -> str:
    import json

    return json.dumps(data, indent=2) + "\n"


# --- with --repo: across the repository network (see dxit.network) -------------------------------

_TYPE_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")


def _target(arg: str):
    """How the argument names the file: ("file", root, path), ("node", repo, path) or ("type", name)."""
    file = Path(arg)
    if file.is_file() or arg.endswith(".java") and ":" not in arg.replace("\\", "/")[2:]:
        root, rel = _locate(arg)
        return ("file", root, rel)
    repo, sep, path = arg.partition(":")
    if sep and repo and not (len(repo) == 1 and path.startswith(("\\", "/"))):
        return ("node", repo, path.replace("\\", "/"))
    if _TYPE_NAME.fullmatch(arg):
        return ("type", arg)
    root, rel = _locate(arg)  # raises the usual error
    return ("file", root, rel)


def _run_network(args: argparse.Namespace) -> str:
    from ..network import Node, listing, load_network
    from ..symindex import answer_status, open_index

    target = _target(args.file)
    if target[0] == "type" and args.command == "deps":
        _locate(args.file)  # deps takes a file: the usual error
    root = target[1] if target[0] == "file" else find_root()
    with listing(root, args.repo), open_index(root) as index:
        stats = index.refresh()
        origin, notes = answer_status(stats)
        with load_network(root, index, stats, args.repo) as net:
            if target[0] == "file":
                start = Node(net.this.name, target[2])
            elif target[0] == "node":
                start = Node(target[1], target[2])
            else:
                start = _type_node(net, target[1])
            member = net.member(start.repo)
            graph = net.graph(member) if member is not None and member in net.selected else None
            if graph is None:
                raise DxError(f"no linked repository named '{start.repo}' with an index to answer from")
            fid = graph.find(start.path)
            if fid is None:
                raise DxError(f"not in the index: {net.show(start)} (git-ignored, or not a Java file of {start.repo})")
            start = Node(start.repo, graph.paths[fid])
            origin = net.origin(origin)
            notes = [*notes, *net.lines(), *net.format1_lines(args.command)]
            if args.command == "deps":
                return _network_deps(net, member, graph, fid, start, origin, notes, args.json)
            return _network_dependents(net, start, origin, notes, args)


def _type_node(net, name: str):
    from ..filedeps import TypeDef
    from ..network import Node

    simple = name.rpartition(".")[2]
    files = set()
    for m in net.selected:
        if not m.usable or not m.has_files:
            continue
        for t in net.types_of(m):
            fqn = TypeDef(0, t.name, t.container, t.package).fqn
            if t.name == simple and (fqn == name or fqn.endswith("." + name)):
                files.add(Node(m.name, t.path))
    if not files:
        raise DxError(f"no type named '{name}' in the repositories asked")
    here = {n for n in files if n.repo == net.this.name}
    files = here or files  # a type of this repository wins over same-named ones elsewhere
    if len(files) > 1:
        shown = ", ".join(net.show(n) for n in sorted(files)[:5])
        raise DxError(f"'{name}' names types in {len(files)} files: {shown}; give the file or a qualified name")
    return files.pop()


def _network_deps(net, member, graph, fid: int, start, origin: str, notes: list[str], as_json: bool) -> str:
    result = graph.deps(fid)
    shown = {f: net.show(net.node_of(member, graph, f)) for f in result.edges}
    edges = sorted(result.edges.items(), key=lambda e: (e[0] < 0, shown[e[0]]))
    packages = sorted(result.external.items(), key=lambda p: (-p[1], p[0]))
    subject = net.show(start)
    if as_json:
        return _json({
            "file": subject, "command": "deps", "precision": PRECISION, "origin": origin, **_note_field(notes),
            "deps": [{"path": shown[f], "types": used, "import_only": imported}
                     for f, types in edges for used, imported in [_names(types)]],
            "external": {"imports": sum(result.external.values()),
                         "packages": [{"package": p, "count": n} for p, n in packages]},
            "unresolved": sorted(result.unresolved),
        })
    rows = [f"# {subject}  deps  {len(edges)} file(s)  {PRECISION}  {origin}", *notes]
    rows += [f"{shown[f]}  {_shown(types)}" for f, types in edges]
    rows.append(f"external: {sum(result.external.values())} import(s) from {len(packages)} package(s)"
                " outside these repos")
    rows += [f"  {p}  {n}" for p, n in packages[:MAX_PACKAGES]]
    if result.unresolved:
        rows.append(f"unresolved: {len(result.unresolved)} name(s)")
    return "\n".join(rows) + "\n"


def _network_dependents(net, start, origin: str, notes: list[str], args: argparse.Namespace) -> str:
    found = net.dependents(start, args.depth)
    shown, rest = found[: args.limit], found[args.limit:]
    subject = net.show(start)
    if args.json:
        entries = []
        for d in shown:
            used, imported = _names(d.types)
            entries.append({"path": net.show(d.node), "repo": d.node.repo, "depth": d.depth,
                            "via": net.show(d.via), "types": used, "import_only": imported})
        return _json({"file": subject, "command": "dependents", "precision": PRECISION, "origin": origin,
                      **_note_field(notes), "depth": args.depth, "count": len(found), "dependents": entries,
                      "more": len(rest)})
    rows = [f"# {subject}  dependents  {len(found)} file(s)  {PRECISION}  {origin}", *notes]
    counts: dict[int, int] = {}
    for d in found:
        counts[d.depth] = counts.get(d.depth, 0) + 1
    level = 1
    for d in shown:
        if d.depth != level:
            level = d.depth
            rows.append(f"depth {level}: {counts[level]} file(s)")
        if d.depth == 1:
            rows.append(f"{net.show(d.node)}  {_shown(d.types)}")
        else:
            rows.append(f"{net.show(d.node)}  via {net.show(d.via)}")
    if rest:
        rows.append(f"{len(rest)} more file(s)")
    return "\n".join(rows) + "\n"


# --- Python files (see dxit.pyindex) ------------------------------------------------------------


def _shown_names(names: list[str]) -> str:
    items = sorted(names)
    if len(items) > MAX_TYPES:
        items = [*items[:MAX_TYPES], f"+{len(items) - MAX_TYPES} more"]
    return ", ".join(items)


def _run_python(args: argparse.Namespace) -> str:
    """deps and dependents of a .py file: the files its imports name, the files whose imports name it."""
    if getattr(args, "repo", None):
        raise DxError("--repo answers for Java files only; leave it out for a .py file")
    root, rel = _locate(args.file)

    from ..pyindex import PyGraph, open_py_index
    from ..symindex import answer_status

    with open_py_index(root) as index:
        stats = index.refresh()
        graph = PyGraph(index)
    path = graph.find(rel)
    if path is None:
        raise DxError(f"not in the index: {rel} (git-ignored, or not a Python file of {root.name})")
    origin, notes = answer_status(stats)
    if args.command == "deps":
        result = graph.deps(path)
        edges = sorted(result.edges.items())
        packages = sorted(result.external.items(), key=lambda p: (-p[1], p[0]))
        if args.json:
            return _json({
                "file": path, "command": "deps", "precision": PRECISION, "origin": origin, **_note_field(notes),
                "deps": [{"path": p, "names": sorted(names)} for p, names in edges],
                "external": {"imports": sum(result.external.values()),
                             "packages": [{"package": p, "count": n} for p, n in packages]},
                "unresolved": sorted(result.unresolved),
            })
        rows = [f"# {path}  deps  {len(edges)} file(s)  {PRECISION}  {origin}", *notes]
        rows += [f"{p}  {_shown_names(names)}" for p, names in edges]
        rows.append(f"external: {sum(result.external.values())} import(s) from {len(packages)} package(s)"
                    " outside this repo")
        rows += [f"  {p}  {n}" for p, n in packages[:MAX_PACKAGES]]
        if result.unresolved:
            rows.append(f"unresolved: {len(result.unresolved)} relative import(s)")
        return "\n".join(rows) + "\n"
    found = graph.dependents(path, args.depth)
    shown, rest = found[: args.limit], found[args.limit:]
    if args.json:
        entries = [{"path": p, "depth": d, "via": via, "names": sorted(graph.deps(p).edges[via])}
                   for p, d, via in shown]
        return _json({"file": path, "command": "dependents", "precision": PRECISION, "origin": origin,
                      **_note_field(notes), "depth": args.depth, "count": len(found), "dependents": entries,
                      "more": len(rest)})
    rows = [f"# {path}  dependents  {len(found)} file(s)  {PRECISION}  {origin}", *notes]
    counts: dict[int, int] = {}
    for _p, d, _via in found:
        counts[d] = counts.get(d, 0) + 1
    level = 1
    for p, d, via in shown:
        if d != level:
            level = d
            rows.append(f"depth {level}: {counts[level]} file(s)")
        if d == 1:
            rows.append(f"{p}  {_shown_names(graph.deps(p).edges[via])}")
        else:
            rows.append(f"{p}  via {via}")
    if rest:
        rows.append(f"{len(rest)} more file(s)")
    return "\n".join(rows) + "\n"
