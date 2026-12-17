"""dx index, dx def, dx refs: the cross-file Java symbol index (see dxit.symindex)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError, count, find_root, repo_path, under

KINDS = ("class", "interface", "enum", "record", "method", "constructor", "field", "function", "constant")
TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation"})
MAX_TEXT = 120
MAX_MORE_FILES = 20

REFS_HELP = """\
The lines that use a simple name, outside comments and strings, with the enclosing member
(name-match: other symbols with the same name are included).

With --repo all (or --repo NAME) the linked repositories (dx link) are searched too, and a row of
another repository is written <repo>:<path>:<line>; --in narrows this repository's rows only.
NAME may then also be Type.member: the uses of that member of that type, in this repository and the
others, each file read with its own package and imports: written Type.member or Type::member where
Type resolves to that type (a same-named type of the file's own repository does not count), bare
after a single static import of it, or bare after a static wildcard import of the type or inside
the type itself (these two are name matches and say so). Imported metadata files (format 2) answer
Type.member only, from the names they recorded."""

INDEX_HELP = """\
Build or refresh the symbol index (<root>/.dixit/index.<key8>.sqlite). dx def and dx refs
refresh it themselves before every query. A file is re-read when its size or
modified time changed, or when it was modified within 2 s of the previous refresh.
Not seen: a same-size rewrite whose tool then restores an old modified time
(archive extraction, cp -p, rsync -t); run dx index --rebuild after such a change."""


def register(sub) -> None:
    p = sub.add_parser("index", help="build or refresh the symbol index of a repo",
                       description=INDEX_HELP)
    p.add_argument("path", nargs="?", help="a folder in the repo (default: current)")
    p.add_argument("--rebuild", action="store_true", help="start from an empty index")
    p.set_defaults(func=run)

    p = sub.add_parser("def", help="where a name is defined, across the repo")
    p.add_argument("name", help="Name, Outer.Name, pkg.Type, Type.member, Type#member or pkg.Type#member")
    p.add_argument("--kind", choices=KINDS)
    p.add_argument("--in", dest="prefix", metavar="PATH",
                   help="only files in this folder (or this file), relative to the current folder")
    p.add_argument("--fqn", action="store_true", help="append the fully qualified name")
    _add_repo_option(p)
    p.set_defaults(func=run)

    p = sub.add_parser("refs", help="lines that use a name, across the repo (by name only)",
                       description=REFS_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("name", help="a simple name; with --repo also Type.member (or pkg.Type.member, Type#member)")
    p.add_argument("--in", dest="prefix", metavar="PATH",
                   help="only files in this folder (or this file), relative to the current folder")
    p.add_argument("--limit", type=int, default=200, help="most lines to print (default 200)")
    p.add_argument("--repo", metavar="NAME|all",
                   help="also search linked repositories and imported metadata files, or one of them")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> str:
    if args.command == "index":
        return _run_index(args)
    if args.command == "def":
        return _run_def(args)
    return _run_refs(args)


def _under(prefix: str) -> str:
    """The header's ` under <prefix>` when --in narrowed the answer."""
    return f" under {prefix}" if prefix else ""


def _open(root: Path, rebuild: bool = False):
    from ..symindex import open_index

    return open_index(root, rebuild)


def _listing(root: Path, repo: str | None):
    """With --repo: the network's file listings, started all at once (dxit.network.listing)."""
    from contextlib import nullcontext

    if not repo:
        return nullcontext()
    from ..network import listing

    return listing(root, repo)


def _size(n: int) -> str:
    return f"{n / 1048576:.1f} MB"


def _status(stats) -> tuple[str, list[str]]:
    from ..symindex import answer_status

    return answer_status(stats)


def _python(root: Path, query, rebuild: bool = False):
    """(refresh stats, query(index)) of the Python index of `root` (dxit.pyindex), or (None, None)
    when the repository has no Python file: then every answer is exactly the Java one."""
    from ..pyindex import open_py_index

    with open_py_index(root, rebuild) as py:
        stats = py.refresh()
        if stats.files == 0:
            return None, None
        return stats, query(py)


def _combined(stats, py_stats):
    """One RefreshStats for the Java and the Python index (the Java one alone without Python files)."""
    if py_stats is None:
        return stats
    from dataclasses import replace

    changed = stats.changed + py_stats.changed
    if "built" in (stats.origin, py_stats.origin):
        origin = "built"
    else:
        origin = "cached" if changed == 0 else f"refreshed {changed}"
    return replace(stats, files=stats.files + py_stats.files,
                   definitions=stats.definitions + py_stats.definitions,
                   partial=stats.partial + py_stats.partial, changed=changed, origin=origin,
                   seconds=stats.seconds + py_stats.seconds, size_bytes=stats.size_bytes + py_stats.size_bytes,
                   note=stats.note or py_stats.note)


def _py_definitions(py, simple: str) -> list:
    from ..pyindex import with_modules

    return with_modules(py.definitions(simple), set(py.files()))


def _run_index(args: argparse.Namespace) -> str:
    root = find_root(args.path, explicit=True)
    with _open(root, args.rebuild) as index:
        s = index.refresh()
    py_s, _ = _python(root, lambda py: None, args.rebuild)
    total = _combined(s, py_s)
    origin, notes = _status(total)
    rows = [
        f"# {root.name}  index  {count(total.files, 'file')}  {count(total.definitions, 'definition')}  syntax"
        f"  {origin}",
        *notes,
        f"elapsed {total.seconds:.2f} s  index {_size(total.size_bytes)}",
    ]
    if py_s is not None:
        rows.append(f"python: {count(py_s.files, 'file')}  {count(py_s.definitions, 'definition')}")
    if total.partial:
        rows.append(f"partial: {total.partial} file(s)")
    return "\n".join(rows) + "\n"


def _parse_query(query: str) -> tuple[str, str, bool]:
    """(qualifier, simple name, member only). `pkg.Type#member` and `Type.member` both work."""
    if "#" in query:
        qualifier, _, simple = query.partition("#")
        member_only = True
    else:
        qualifier, _, simple = query.rpartition(".")
        member_only = False
    if not simple or "#" in simple or (member_only and not qualifier):
        raise DxError(f"not a name: '{query}'")
    return qualifier, simple, member_only


def _owner(d) -> str:
    """package.container: what a qualifier is matched against."""
    return ".".join(p for p in (d.package, d.container) if p)


def _qualified(owner: str, qualifier: str) -> bool:
    return not qualifier or owner == qualifier or owner.endswith("." + qualifier)


def _run_def(args: argparse.Namespace) -> str:
    query = args.name.strip()
    qualifier, simple, member_only = _parse_query(query)
    root = find_root()
    prefix = repo_path(root, args.prefix) if args.prefix else ""

    def keep(d, fold: bool = False) -> bool:
        owner, q = (_owner(d).lower(), qualifier.lower()) if fold else (_owner(d), qualifier)
        return (_qualified(owner, q)
                and not (member_only and d.kind in TYPE_KINDS)
                and (args.kind is None or d.kind == args.kind)
                and under(d.path, prefix))

    def shown_as(d) -> str:
        """`d` written in the form of the query, for the letter-case hint."""
        if not qualifier:
            return d.name
        depth = qualifier.count(".") + 1
        owner = ".".join(_owner(d).split(".")[-depth:])
        return f"{owner}{'#' if member_only else '.'}{d.name}"

    linked: list = []  # [(repository name, definitions)] of linked repositories
    net_lines: list[str] = []
    other_repos = False  # links exist: the header counts other repositories, not imported ones
    py_stats, py_found = _python(root, lambda py: [d for d in _py_definitions(py, simple) if keep(d)])
    with _listing(root, args.repo), _open(root) as index:
        stats = index.refresh()
        origin, notes = _status(_combined(stats, py_stats))
        found = [d for d in index.definitions(simple) if keep(d)]
        if py_found:
            found = sorted(found + py_found, key=lambda d: (d.path, d.start_line, d.end_line))
        imported = _Imported()  # empty without --repo
        if args.repo:
            from ..network import load_network

            with load_network(root, index, stats, args.repo) as net:
                for m in net.others():
                    if m.live:
                        hits = [d for d in m.index.definitions(simple) if keep(d)]
                        if hits:
                            linked.append((m.name, hits))
                imported = _imported_matches(net, simple, keep)
                other_repos = any(m.live for m in net.members if m.kind != "this")
                origin, net_lines = net.origin(origin), net.lines()
        hints: set[str] = set()
        if not found and not imported and not linked:
            for other in index.definition_names_ignoring_case(simple):
                for d in index.definitions(other):
                    if keep(d, fold=True) and shown_as(d) != query:
                        hints.add(shown_as(d))
            if py_stats is not None:
                _s, py_hints = _python(root, lambda py: [d for other in py.definition_names_ignoring_case(simple)
                                                         for d in _py_definitions(py, other)])
                for d in py_hints or ():
                    if keep(d, fold=True) and shown_as(d) != query:
                        hints.add(shown_as(d))
    if not found and not imported and not linked:
        message = f"no definition named '{query}'"
        if args.kind:
            message += f" of kind {args.kind}"
        if prefix:
            message += f" under '{prefix}'"
        if hints:
            message += f" (differs only in letter case: {', '.join(sorted(hints)[:5])})"
        raise DxError(message)

    files = len({d.path for d in found})
    if other_repos:
        hits = sum(len(h) for _, h in linked) + sum(len(h) for _, h in imported)
        extra = f"  + {hits} in {len(linked) + len(imported)} other repo(s)"
    else:
        extra = _imported_header(imported)
    rows = [f"# def {query}  {len(found)} definition(s) in {files} file(s){_under(prefix)}{extra}"
            f"  syntax  {origin}",
            *notes, *net_lines]
    rows.extend(imported.skipped)
    rows.extend(_def_row(d, "", args.fqn) for d in found)
    for name, hits in linked:
        rows.extend(_def_row(d, name, args.fqn) for d in hits)
    rows.extend(_imported_rows(imported, args.fqn))
    return "\n".join(rows) + "\n"


def _def_row(d, repo: str, with_fqn: bool) -> str:
    """One definition: `<path>` (`<repo>:<path>` for another repository), container, signature, lines."""
    rng = f"L{d.start_line}" if d.start_line == d.end_line else f"L{d.start_line}-L{d.end_line}"
    row = f"{repo + ':' if repo else ''}{d.path}  {d.container or '-'}  {d.signature}  {rng}"
    return row + f"  {d.fqn}" if with_fqn else row


# --- dx def --repo: definitions from imported metadata (see dxit.imported) ----


def _add_repo_option(p) -> None:
    p.add_argument("--repo", metavar="NAME|all",
                   help="also show definitions from an imported repo (dx import), or from all of them")


class _Imported(list):
    """[(repo, definitions)] of the imported repos asked for, plus how to show them."""

    asked = False  # --repo was given
    skipped: list[str] = []  # `skipped: <name>: <reason>` lines for bad import files
    others: dict = {}  # (hit fqn) -> names of all imported repos that have it


def _imported_matches(net, simple: str, keep) -> _Imported:
    """The definitions named `simple` (and kept by `keep`) of the imported files that `net`
    selected; `others` records, for each hit, every imported file that has the same name."""
    from ..imported import skipped_lines

    out = _Imported()
    out.asked, out.skipped, out.others = True, skipped_lines(net.imported_skipped), {}
    chosen = {id(m.imported) for m in net.selected if m.kind == "imported" and m.usable}
    for m in net.members:
        if m.kind != "imported":
            continue
        r = m.imported
        hits = [d for d in r.definitions if d.name == simple and keep(d)]
        for d in hits:
            out.others.setdefault(d.fqn, []).append(r.name)
        if hits and id(r) in chosen:
            out.append((r, sorted(hits, key=lambda d: (d.path, d.start_line, d.end_line))))
    return out


def _imported_header(imported: _Imported) -> str:
    if not imported.asked:
        return ""
    return f"  + {sum(len(h) for _, h in imported)} in {len(imported)} imported repo(s)"


def _imported_rows(imported: _Imported, with_fqn: bool) -> list[str]:
    rows: list[str] = []
    for r, hits in imported:
        rows.append(f"from {r.name} @ {r.label}:")
        for d in hits:
            row = _def_row(d, r.name, with_fqn)
            also = sorted(n for n in imported.others.get(d.fqn, []) if n != r.name)
            if also:
                row += f"  (also in {', '.join(also)})"
            rows.append(row)
    return rows


def _run_refs(args: argparse.Namespace) -> str:
    from ..common import split_lines

    name = args.name.strip()
    if args.repo:
        return _run_network_refs(args, name)
    if not name or "." in name or "#" in name:
        raise DxError(f"refs takes a simple name, not '{args.name}' (try: dx def {args.name})")
    root = find_root()
    prefix = repo_path(root, args.prefix) if args.prefix else ""
    py_stats, py_answer = _python(root, lambda py: (py.references(name), len(py.definitions(name))))
    with _open(root) as index:
        stats = index.refresh()
        refs = [r for r in index.references(name) if under(r.path, prefix)]
        definitions = len(index.definitions(name))
    if py_answer is not None:
        py_refs = [r for r in py_answer[0] if under(r.path, prefix)]
        if py_refs:
            refs = sorted(refs + py_refs, key=lambda r: (r.path, r.line))
        definitions += py_answer[1]
        stats = _combined(stats, py_stats)

    files = sorted({r.path for r in refs})
    origin, notes = _status(stats)
    rows = [
        f"# refs {name}  {len(refs)} line(s) in {len(files)} file(s){_under(prefix)}  name-match  {origin}",
        *notes,
        f"matches by name only; {definitions} definition(s) of this name exist",
    ]
    shown, rest = refs[: args.limit], refs[args.limit:]
    source: dict[str, list[str]] = {}
    for r in shown:
        if r.path not in source:
            try:
                source[r.path] = split_lines((root / r.path).read_bytes())
            except OSError:
                source[r.path] = []
        text = source[r.path][r.line - 1] if r.line <= len(source[r.path]) else ""
        text = text.strip()[:MAX_TEXT].rstrip()
        row = f"{r.path}:{r.line}  in {r.enclosing or '-'}"
        rows.append(f"{row}  {text}" if text else row)
    remaining: dict[str, int] = {}
    for r in rest:
        remaining[r.path] = remaining.get(r.path, 0) + 1
    more = sorted(remaining)
    for path in more[:MAX_MORE_FILES]:
        rows.append(f"{path}  {remaining[path]} more")
    if len(more) > MAX_MORE_FILES:
        hidden = more[MAX_MORE_FILES:]
        rows.append(f"{len(hidden)} more file(s), {sum(remaining[p] for p in hidden)} more line(s)")
    return "\n".join(rows) + "\n"


# --- dx refs --repo: across the repository network (see dxit.network) ------------------------


def _limited(found: list[tuple[str, str]], limit: int) -> list[str]:
    """Rows of (shown path, row) cut at `limit`, then `<path>  N more` per remaining file."""
    rows = [row for _path, row in found[:limit]]
    remaining: dict[str, int] = {}
    for path, _row in found[limit:]:
        remaining[path] = remaining.get(path, 0) + 1
    more = list(remaining)
    rows += [f"{path}  {remaining[path]} more" for path in more[:MAX_MORE_FILES]]
    if len(more) > MAX_MORE_FILES:
        hidden = more[MAX_MORE_FILES:]
        rows.append(f"{len(hidden)} more file(s), {sum(remaining[p] for p in hidden)} more line(s)")
    return rows


def _line_text(lines: list[str], line: int) -> str:
    text = lines[line - 1] if line <= len(lines) else ""
    return text.strip()[:MAX_TEXT].rstrip()


def _run_network_refs(args: argparse.Namespace, name: str) -> str:
    from ..common import split_lines
    from ..network import Node, load_network

    if not name:
        raise DxError(f"not a name: '{args.name}'")
    qualifier, simple, _member_only = _parse_query(name)
    root = find_root()
    prefix = repo_path(root, args.prefix) if args.prefix else ""
    with _listing(root, args.repo), _open(root) as index:
        stats = index.refresh()
        origin, notes = _status(stats)
        with load_network(root, index, stats, args.repo) as net:
            origin = net.origin(origin)
            found: list[tuple[str, str]] = []  # (shown path, row)
            if not qualifier:
                definitions = len(index.definitions(simple))
                repos = [(net.this, [r for r in index.references(simple) if under(r.path, prefix)])]
                for m in net.others():
                    if m.live:
                        repos.append((m, m.index.references(simple)))
                        definitions += len(m.index.definitions(simple))
                imported_notes = [f"note: imported {m.name} holds no name occurrences; refs --repo answers"
                                  f" Type.member from it" for m in net.others() if not m.live]
                for m, refs in repos:
                    source: dict[str, list[str]] = {}
                    for r in refs:
                        if m is not net.this and r.path in m.changed:
                            m.left_out += 1  # its index is behind this file: the line would not match
                            continue
                        if r.path not in source:
                            if m is net.this:
                                try:
                                    source[r.path] = split_lines((m.root / r.path).read_bytes())
                                except OSError:
                                    source[r.path] = []
                            else:
                                source[r.path] = net.read_source(m, r.path)
                        shown = net.show(Node(m.name, r.path))
                        row = f"{shown}:{r.line}  in {r.enclosing or '-'}"
                        text = _line_text(source[r.path], r.line)
                        found.append((shown, f"{row}  {text}" if text else row))
                files = len({path for path, _row in found})
                lines = [*notes, *net.lines(), *imported_notes]
                rows = [f"# refs {simple}  {len(found)} line(s) in {files} file(s){_under(prefix)}  name-match"
                        f"  {origin}", *lines, f"matches by name only; {definitions} definition(s) of this name exist"]
                return "\n".join(rows + _limited(found, args.limit)) + "\n"
            targets = net.find_types(qualifier, simple)
            if not targets:
                raise DxError(f"no type named '{qualifier}' that defines '{simple}' in the repositories asked")
            name_match = 0
            for r in net.member_refs(targets, simple):
                if r.node.repo == net.this.name and not under(r.node.path, prefix):
                    continue
                shown = net.show(r.node)
                tag = f"  ({r.how}{', name-match' if r.name_match else ''})" if r.how else ""
                row = f"{shown}:{r.line}  in {r.enclosing or '-'}{tag}"
                found.append((shown, f"{row}  {r.text[:MAX_TEXT].rstrip()}" if r.text else row))
                name_match += r.name_match
            from ..filedeps import TypeDef

            kinds = ", ".join(f"{TypeDef(0, t.name, t.container, t.package).fqn} in {m.name}" for m, t in targets)
            files = len({path for path, _row in found})
            precision = "import-resolved+name-match" if name_match else "import-resolved"
            lines = [*notes, *net.lines(), *net.format1_lines("refs")]
            rows = [f"# refs {name}  {len(found)} line(s) in {files} file(s){_under(prefix)}  {precision}  {origin}",
                    *lines, f"type: {kinds}"]
            if name_match:
                rows.append(f"name-match: {name_match} line(s) through a static wildcard import or inside the type")
            return "\n".join(rows + _limited(found, args.limit)) + "\n"
