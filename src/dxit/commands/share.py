"""dx export, dx import, dx repos: published metadata shared between repos (see dxit.imported).

A repo exports a small JSON file about itself (for example from CI); another repo
imports it and can then look names up in it (dx def --repo) or see which of its
files use it (dx repos). Everything is local: there is no server.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from ..common import DxError, count, find_root
from ..imported import UNSAFE_CHARS

EXPORT_HELP = """\
Write the definitions of this repo's symbol index to one JSON file (default
<root>/.dixit/export/dixit-metadata.json) that other repos can import. Paths are
relative to this repo. Annotation names stay in signatures, annotation arguments are
dropped. --public-only keeps the public API: a definition whose enclosing types are all
public and that is itself public, meaning an explicit 'public' modifier (annotations
before it are skipped), or a member of an interface or annotation type without an
access modifier, or an enum constant. Protected members are left out. The file records
the HEAD commit, and "dirty" when the exported Java files differ from it (a changed, new or
deleted file), found by comparing blob ids from git ls-tree with the files' own (git status is
never run); null, shown as +unknown, when that cannot be decided. It also records the tag that
points at that commit (the highest version when several do; null when none), read with git log;
answers from the imported file then show @<tag> (<commit>). Without a .git folder, or
before the first commit, no commit is recorded and dirty is false."""

IMPORT_HELP = """\
Copy a metadata file made by dx export into <root>/.dixit/imports/<name>.json.
Only local paths are accepted; fetching the file from a server (for example a CI
artifact) is left to whoever wires this into CI. The file is checked (format version,
shape, no control characters, relative paths, size limits) and a file from a newer
format version is refused. --list shows the imported repos; --remove deletes one."""

REPOS_HELP = """\
Show which imported repos this repo uses: a file here uses an imported repo when one
of its import lines names a type that repo exports (by fully qualified name), or a
wildcard import names a package or type in which it exports one. No type checking.
A type defined in this repo itself is never credited to an import."""

MAX_NAMES = 5
_TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation"})
_MODIFIERS = frozenset({"public", "protected", "private", "static", "final", "abstract", "default",
                        "synchronized", "native", "transient", "volatile", "strictfp", "sealed",
                        "non-sealed"})
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_UNSAFE = re.compile(f"[{UNSAFE_CHARS}]")  # what dx import refuses in a string


def register(sub) -> None:
    p = sub.add_parser("export", help="write this repo's definitions to a metadata file",
                       description=EXPORT_HELP)
    p.add_argument("--out", metavar="FILE", help="where to write (default .dixit/export/dixit-metadata.json)")
    p.add_argument("--public-only", action="store_true", help="only the public API")
    p.add_argument("--name", metavar="REPO", help="repo name to record (default: the root folder's name)")
    p.set_defaults(func=run)

    p = sub.add_parser("import", help="import another repo's metadata file", description=IMPORT_HELP)
    p.add_argument("file", nargs="?", help="a local metadata file made by dx export")
    p.add_argument("--as", dest="name", metavar="NAME", help="the name to import it under")
    p.add_argument("--list", action="store_true", help="list the imported repos")
    p.add_argument("--remove", metavar="NAME", help="delete an imported repo")
    p.set_defaults(func=run)

    p = sub.add_parser("repos", help="linked and imported repos, freshness, and version skew", description=REPOS_HELP)
    p.add_argument("--uses", metavar="NAME", help="the files here that use this imported repo")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> str:
    if args.command == "export":
        return _run_export(args)
    if args.command == "import":
        return _run_import(args)
    return _run_repos(args)


def _root() -> Path:
    return find_root()


def _shown(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _git(root: Path, *argv: str) -> str | None:
    """Stdout of a git command in `root` (dxit.common.run_git), or None when git is not run
    (no `.git`, no git program) or fails."""
    import subprocess

    from ..common import GitUnavailable, run_git

    try:
        done = run_git(root, *argv, timeout=60)
    except (GitUnavailable, OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else None


def _head(root: Path) -> str | None:
    commit = (_git(root, "rev-parse", "HEAD") or "").strip()
    return commit if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) else None


def _version_key(tag: str) -> tuple:
    """Order tags by their numbers (v1.10.0 after v1.9.0), then by text."""
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"(\d+)", tag) if p), tag


def tag_from_decoration(text: str) -> str | None:
    """The tag to record from `git log -1 --format=%D` output (`HEAD -> main, tag: v1.0, ...`): the
    highest version among the tags that dx import accepts (dxit.imported.TAG), or None."""
    from ..imported import TAG, is_clean

    tags = [ref[len("tag: "):] for line in text.splitlines() for ref in line.split(", ") if ref.startswith("tag: ")]
    tags = [t for t in tags if TAG.fullmatch(t) and is_clean(t)]
    return max(tags, key=_version_key) if tags else None


def _tag(root: Path, commit: str) -> str | None:
    """The release tag that points at `commit` in this repository, read with git log (refs only, no
    file content)."""
    return tag_from_decoration(_git(root, "log", "-1", "--no-show-signature", "--format=%D", commit, "--") or "")


# --- whether the exported files differ from the commit (without git status) ----
#
# git status reads working-tree files through git's filters and writes git's index (which can run
# hooks), so dx never runs it. Instead the commit's blob ids come from `git ls-tree` and the files'
# blob ids are computed here.

_OBJECT_HASH = {40: "sha1", 64: "sha256"}  # object id length -> the repository's hash algorithm


def git_blob_id(data: bytes, algorithm: str) -> str:
    """The id git gives a blob holding `data`: the hash of `blob <size>\\0` followed by the bytes."""
    import hashlib

    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest()


def tree_differs(tree: dict[str, str], paths: list[str], root: Path, algorithm: str) -> bool | None:
    """Whether the files `paths` (relative to `root`) differ from the commit's blobs `tree` (path ->
    blob id, for the same kind of file). A file is unchanged when its bytes, or its bytes with CRLF
    turned into LF (a checkout with line-ending conversion), hash to the blob id. A file not in the
    commit, or a commit file missing on disk, is a difference. None when a file cannot be read."""
    for path in paths:
        if path not in tree:
            return True
        try:
            data = (root / path).read_bytes()
        except OSError:
            return None
        if git_blob_id(data, algorithm) != tree[path] and git_blob_id(data.replace(b"\r\n", b"\n"), algorithm) != tree[path]:
            return True
    listed = set(paths)
    return any(path not in listed and not (root / path).exists() for path in tree)


def _tree_state(root: Path, commit: str, paths: list[str]) -> bool | None:
    """True when the exported Java files differ from `commit`, False when they match, None when it
    cannot be decided (unknown hash algorithm, ls-tree failed, an unreadable file)."""
    algorithm = _OBJECT_HASH.get(len(commit))
    out = _git(root, "ls-tree", "-r", "-z", commit) if algorithm else None
    if out is None:
        return None
    tree: dict[str, str] = {}
    for entry in out.split("\0"):
        head, tab, path = entry.partition("\t")
        fields = head.split()
        # blobs only (not submodules), and not symbolic links, whose blob is the link text
        if tab and len(fields) == 3 and fields[1] == "blob" and fields[0] != "120000" and path.endswith(".java"):
            tree[path] = fields[2]
    return tree_differs(tree, paths, root, algorithm)


def _tool_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("dxit")
    except PackageNotFoundError:
        return "unknown"


def _write_atomic(target: Path, data: bytes, root: Path) -> None:
    """Write `target` in one try; a failure names the path (relative to the root when inside it)."""
    from ..common import dixit_folder, replace_file

    try:
        if target.resolve().is_relative_to((root / ".dixit").resolve()):
            dixit_folder(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        replace_file(target, data)
    except OSError as e:
        raise DxError(f"cannot write {_shown(target, root)}: {e.strerror or e}") from None


# --- signatures and the public API -------------------------------------------


def strip_annotation_args(sig: str) -> str:
    """Annotation names stay, their (...) arguments go: `@A(x = "(")` becomes `@A`."""
    out: list[str] = []
    i, n = 0, len(sig)
    while i < n:
        if sig[i] != "@" or sig.startswith("@interface", i):
            out.append(sig[i])
            i += 1
            continue
        j = i + 1
        while j < n and (sig[j].isalnum() or sig[j] in "_.$"):
            j += 1
        out.append(sig[i:j])
        k = j
        while k < n and sig[k].isspace():
            k += 1
        if k < n and sig[k] == "(":
            depth, quote = 0, ""
            while k < n:
                ch = sig[k]
                k += 1
                if quote:
                    if ch == "\\":
                        k += 1
                    elif ch == quote:
                        quote = ""
                elif ch in "\"'":
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            j = k
        i = j
    return "".join(out)


def clean_signature(sig: str, limit: int = 2000) -> str:
    """Annotation arguments dropped, control characters and runs of blanks made one space."""
    text = " ".join(_CONTROL.sub(" ", strip_annotation_args(sig)).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _modifiers(signature: str) -> set[str]:
    mods: set[str] = set()
    for token in signature.split():
        if token.startswith("@"):
            continue
        if token not in _MODIFIERS:
            break
        mods.add(token)
    return mods


def public_api(definitions) -> list:
    """The definitions that are public API: the definition and every enclosing type is public."""
    types = {(d.path, d.container, d.name): d for d in definitions if d.kind in _TYPE_KINDS}
    memo: dict[tuple[str, str], tuple[str, bool]] = {}

    def own_public(d, parent_kind: str | None) -> bool:
        if d.kind == "enum_constant":
            return True
        mods = _modifiers(d.signature)
        if "public" in mods:
            return True
        return parent_kind in ("interface", "annotation") and not mods & {"private", "protected"}

    def scope(path: str, container: str) -> tuple[str, bool]:
        """(kind of the type `container` names, whether it and its enclosing types are public)."""
        key = (path, container)
        if key not in memo:
            outer, _, name = container.rpartition(".")
            t = types.get((path, outer, name))
            if t is None:
                memo[key] = ("", False)
            else:
                parent_kind, parent_ok = scope(path, outer) if outer else (None, True)
                memo[key] = (t.kind, parent_ok and own_public(t, parent_kind))
        return memo[key]

    keep = []
    for d in definitions:
        kind, ok = scope(d.path, d.container) if d.container else (None, True)
        if ok and own_public(d, kind):
            keep.append(d)
    return keep


_JAVA_NAME = re.compile(r"[A-Za-z_$][\w$]*")


def render_metadata(doc: dict) -> str:
    """The text of a metadata file: JSON with sorted keys, indented by one space as format 1 was,
    except that each entry of "files" is one compact line (the section is large)."""
    import json

    parts = []
    for key in sorted(doc):
        value = doc[key]
        if key == "files" and value:
            body = "[\n" + ",\n".join("  " + json.dumps(f, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                                      for f in value) + "\n ]"
        else:
            body = json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False).replace("\n", "\n ")
        parts.append(f" {json.dumps(key)}: {body}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def _clean_name(name: str) -> bool:
    return bool(_JAVA_NAME.fullmatch(name)) and not _UNSAFE.search(name) and len(name) <= 2000


def _files_section(index, root: Path, paths: list[str], definitions) -> tuple[list[dict], int]:
    """The "files" section of format 2 (see dxit.imported) and how many names or imports were left
    out because dx import would refuse them (control or invisible characters, not a Java name)."""
    import hashlib

    from ..filedeps import DepGraph

    graph = DepGraph(index, root)
    defined = {d.name for d in definitions}
    index_of = {path: i for i, path in enumerate(paths)}
    out, left_out = [], 0
    for path in paths:
        fid = graph.ids.get(path)
        if fid is None or _UNSAFE.search(path):
            continue
        record = graph.export_record(fid, defined, index_of)
        try:
            data = (root / path).read_bytes()
        except OSError:
            data = b""
        before = (len(record["imports"]) + len(record["types"]) + len(record["bare"]) + len(record["qualified"])
                  + sum(len(d[1]) + len(d[2]) for d in record["deps"]))
        record["imports"] = [i for i in record["imports"] if not _UNSAFE.search(i[0]) and len(i[0]) <= 2000]
        record["types"] = {k: v for k, v in record["types"].items() if _clean_name(k)}
        record["bare"] = {k: v for k, v in record["bare"].items() if _clean_name(k)}
        record["qualified"] = [q for q in record["qualified"] if _clean_name(q[0]) and _clean_name(q[1])]
        record["deps"] = [[d[0], [t for t in d[1] if not _UNSAFE.search(t)], [t for t in d[2] if not _UNSAFE.search(t)]]
                          for d in record["deps"]]
        if _UNSAFE.search(record["package"]):
            record["package"] = ""
        after = (len(record["imports"]) + len(record["types"]) + len(record["bare"]) + len(record["qualified"])
                 + sum(len(d[1]) + len(d[2]) for d in record["deps"]))
        left_out += before - after
        out.append({"path": path, "sha256": hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest(), **record})
    return out, left_out


def _network_section(root: Path, index, stats) -> dict:
    """This repository's network for format 2: names, kinds and edges, never a path."""
    from ..network import load_network

    with load_network(root, index, stats, "all") as net:
        repos = [{"name": m.name, "kind": m.label} for m in net.members if m.kind != "this" and not m.same_as]
        edges = [{"from": e.source, "to": e.target, "files": e.files, "declared": e.declared} for e in net.edges()]
    return {"repos": repos, "edges": [e for e in edges if not _UNSAFE.search(e["declared"])]}


def _run_export(args: argparse.Namespace) -> str:
    import datetime
    import json

    from ..imported import MetadataError, check_text
    from ..symindex import NOTE_BUSY, TYPE_KINDS, answer_status, open_index

    from ..buildinfo import maven_project
    from ..links import repo_name

    root = _root()
    name = repo_name(root) if args.name is None else args.name
    try:
        check_text(name, "repo name")
    except MetadataError as e:
        raise DxError(f"not a usable repo name: {e}") from None
    network = {"repos": [], "edges": []}
    with open_index(root) as index:
        stats = index.refresh()
        definitions = index.definitions()
        paths = index.files()
        files, files_left_out = _files_section(index, root, paths, definitions)
        if _has_links(root):
            network = _network_section(root, index, stats)
    if stats.note == NOTE_BUSY:  # the file would record a state the repo may no longer have
        raise DxError("the index is being rebuilt by another dx; try again")
    origin, notes = answer_status(stats)
    if args.public_only:
        definitions = public_api(definitions)
    rows = []
    left_out = 0
    for d in sorted(definitions, key=lambda d: (d.path, d.start_line, d.end_line, d.container, d.name, d.kind)):
        row = {"name": d.name, "kind": d.kind, "signature": clean_signature(d.signature),
               "container": d.container, "path": d.path, "package": d.package,
               "start_line": d.start_line, "end_line": d.end_line}
        if d.kind in TYPE_KINDS:
            row["fqn"] = d.fqn
        if any(_UNSAFE.search(v) for v in row.values() if isinstance(v, str)):
            left_out += 1  # dx import would refuse the whole file for this one string
            continue
        rows.append(row)
    target = Path(args.out) if args.out else root / ".dixit" / "export" / "dixit-metadata.json"
    commit = _head(root)
    dirty = False if commit is None else _tree_state(root, commit, paths)
    tag = None if commit is None else _tag(root, commit)
    project = maven_project(root)
    doc = {
        "format": 2,
        "repo": name,
        "commit": commit,
        "tag": tag,
        "dirty": dirty,
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool_version": _tool_version(),
        "definitions": rows,
        "build": {"artifacts": [[c.group, c.artifact, c.version] for c in (project.artifacts if project else [])],
                  "dependencies": [[c.group, c.artifact, c.version, c.scope]
                                   for c in (project.dependencies if project else [])]},
        "network": network,
        "files": files,
    }
    if any(_UNSAFE.search(x) for c in doc["build"]["artifacts"] + doc["build"]["dependencies"] for x in c):
        doc["build"] = {"artifacts": [], "dependencies": []}  # dx import would refuse the whole file
    data = render_metadata(doc).encode("utf-8")
    _write_atomic(target, data, root)
    defined_in = len({r["path"] for r in rows})
    scope = "public " if args.public_only else ""
    out = [f"# {root.name}  export  {count(len(rows), 'definition')}  syntax  {origin}",
           *notes,
           f"wrote {_shown(target, root)}",
           f"{count(len(rows), scope + 'definition')} in {defined_in} file(s)  {len(data)} bytes"]
    if network["repos"]:
        out.append(f"network: {count(len(network['repos']), 'repository', 'repositories')}, "
                   f"{count(len(network['edges']), 'edge')}")
    if left_out:
        out.append(f"left out: {left_out} definition(s) with control or invisible characters")
    if files_left_out:
        out.append(f"left out: {files_left_out} name(s) or import(s) with control or invisible characters")
    if dirty:
        out.append(f"working tree has uncommitted changes; recorded as {commit[:10]}+dirty")
    elif dirty is None:
        out.append(f"working tree state unknown: the files could not be compared with the commit;"
                   f" recorded as {commit[:10]}+unknown")
    return "\n".join(out) + "\n"


def _run_import(args: argparse.Namespace) -> str:
    from ..imported import (MetadataError, imports_dir, load_imported_checked, parse_metadata,
                            skipped_lines, valid_name)

    root = _root()
    folder = imports_dir(root)
    chosen = sum(bool(x) for x in (args.file, args.list, args.remove))
    if chosen > 1:
        raise DxError("import takes one of: <file> --as <name>, --list, --remove <name>")
    if args.list:
        repos, skipped = load_imported_checked(root)
        rows = [f"# {root.name}  imports  {len(repos)} imported  syntax  fresh"]
        rows += skipped_lines(skipped)
        rows += [f"{r.name}  @{r.label}  {count(len(r.definitions), 'definition')}  {r.date}" for r in repos]
        return "\n".join(rows) + "\n"
    if args.remove:
        target = folder / f"{args.remove}.json"
        if not valid_name(args.remove) or not target.is_file():
            raise DxError(f"no imported repo named '{args.remove}'")
        try:
            target.unlink()
        except OSError as e:
            raise DxError(f"cannot remove {args.remove}: {e.strerror or e}") from None
        return f"# {root.name}  import {args.remove}  removed  syntax  fresh\n"
    if not args.file:
        raise DxError("import needs a metadata file and --as <name>, or --list, or --remove <name>")
    if not args.name:
        raise DxError("import needs --as <name>")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", args.file):
        raise DxError(f"only local files can be imported (fetch it first): {args.file}")
    if not valid_name(args.name):
        raise DxError(f"not a usable name '{args.name}' (1 to 64 letters, digits, '.', '_' or '-', "
                      "starting with a letter or digit; 'all' is reserved)")
    source = Path(args.file)
    if not source.is_file():
        raise DxError(f"file not found: {args.file}")
    try:
        data = source.read_bytes()
    except OSError as e:
        raise DxError(f"cannot read {args.file}: {e.strerror or e}") from None
    try:
        meta = parse_metadata(data)
    except MetadataError as e:
        raise DxError(f"{args.file} is not a valid metadata file: {e}") from None
    _write_atomic(folder / f"{args.name}.json", data, root)
    return (f"# {root.name}  import {args.name}  {count(len(meta.definitions), 'definition')}  syntax  fresh\n"
            f"{args.name}  @{meta.label}  from repo {meta.repo}\n")


def _uses(index, repos) -> dict[str, dict[str, set[str]]]:
    """{imported repo name: {local path: names it uses}} (see dxit.network.count_uses)"""
    from ..network import count_uses
    from ..symindex import TYPE_KINDS

    local = {d.fqn for d in index.definitions() if d.kind in TYPE_KINDS}
    files = [(e.path, e.imports) for e in sorted(index.file_entries(), key=lambda e: e.path)]
    return count_uses(files, local, {r.name: {d.fqn for d in r.definitions if d.kind in TYPE_KINDS} for r in repos})


def _uses_lines(files: dict[str, set[str]], name: str, used: dict) -> list[str]:
    """`<path>  <names>` per file here that uses `name`, with `(also in ...)` for a name that other
    repositories define too."""
    rows = []
    for path in sorted(files):
        names = []
        for n in sorted(files[path]):
            also = sorted(o for o in used if o != name and n in used[o].get(path, ()))
            names.append(f"{n} (also in {', '.join(also)})" if also else n)
        shown = ", ".join(names[:MAX_NAMES])
        if len(names) > MAX_NAMES:
            shown += f", +{len(names) - MAX_NAMES} more"
        rows.append(f"{path}  {shown}")
    return rows


def _has_links(root: Path) -> bool:
    from ..links import read_links

    found = read_links(root)
    return bool(found.links or found.problems)


def _run_repos(args: argparse.Namespace) -> str:
    from ..imported import load_imported_checked, skipped_lines
    from ..symindex import answer_status, open_index

    root = _root()
    if _has_links(root):
        return _run_network(root, args)
    repos, skipped = load_imported_checked(root)
    if args.uses and args.uses not in {r.name for r in repos}:
        reason = dict(skipped).get(args.uses)
        raise DxError(f"imported repo '{args.uses}' is not usable: {reason}" if reason
                      else f"no imported repo named '{args.uses}'")
    with open_index(root) as index:
        stats = index.refresh()
        used = _uses(index, repos) if repos else {}
    origin, notes = answer_status(stats)
    by_name = {r.name: r for r in repos}
    if args.uses:
        files = used[args.uses]
        rows = [f"# {root.name}  repos --uses {args.uses} @{by_name[args.uses].label}  "
                f"{len(files)} file(s)  import-resolved  {origin}", *notes]
        rows += skipped_lines(skipped)
        rows += _uses_lines(files, args.uses, used)
        return "\n".join(rows) + "\n"
    rows = [f"# {root.name}  repos  {len(repos)} imported  import-resolved  {origin}", *notes]
    rows += skipped_lines(skipped)
    for r in repos:
        rows.append(f"{r.name}  @{r.label}  {count(len(r.definitions), 'definition')}"
                    f"  used by {len(used[r.name])} file(s) here")
    if not repos:
        rows.append("no repos imported; add one with: dx import <metadata file> --as <name>")
    return "\n".join(rows) + "\n"


# --- the network view (with links; see dxit.network) ------------------------------------------


def _commit(member) -> str:
    from ..network import head_commit

    if member.kind == "imported":
        return member.imported.label
    return head_commit(member.root)[:10] or "-"


def _run_network(root: Path, args: argparse.Namespace) -> str:
    from ..imported import skipped_lines
    from ..network import checkout_differs, listing, load_network
    from ..symindex import answer_status, open_index

    with listing(root), open_index(root) as index:
        stats = index.refresh()
        origin, notes = answer_status(stats)
        with load_network(root, index, stats, "all") as net:
            if args.uses:
                return _network_uses(root, net, args.uses, origin, notes)
            kinds = [m.kind for m in net.members]
            rows = [f"# {root.name}  repos  {kinds.count('linked')} linked  {kinds.count('via')} via  "
                    f"{kinds.count('imported')} imported  import-resolved  {net.origin(origin)}", *notes]
            rows += net.lines()
            rows += skipped_lines(net.imported_skipped)
            listed = []
            for m in net.members:
                state = m.state
                if m.same_as:
                    live = net.member(m.same_as)
                    differ = checkout_differs(live, m.imported) if live is not None else None
                    state += f", the same repository as {m.same_as}"
                    if differ is None:
                        state += " (not compared: format 1, or no index there)"
                    elif differ:
                        state += f", files changed since: {differ}"
                        rows.append(f"note: imported {m.name} no longer describes the checkout {m.same_as} "
                                    f"(files changed since: {differ}); answers use the checkout")
                    else:
                        state += ", which it still describes"
                    rows += m.notes  # not selected (the checkout answers), so not in net.lines()
                if m.artifact and m.artifact != m.name:
                    state += f"  artifact {m.artifact}"  # evidence; the name is the folder's
                listed.append(f"{m.name}  {m.label}  @{_commit(m)}  {state}")
            rows += listed
            rows += net.format1_lines("file dependencies (its uses of other repositories are not counted)")
            edges = net.edges()
            rows += net.project_notes()
            rows.append(f"edges: {len(edges)}")
            for e in edges:
                if e.files and e.declared:
                    rows.append(f"{e.source} uses {e.target}: {count(e.files, 'file')}  {e.declared}")
                elif e.files:
                    rows.append(f"{e.source} uses {e.target}: {count(e.files, 'file')}  no build declaration")
                else:
                    rows.append(f"{e.source} declares {e.target}: {e.declared}  "
                                + ("declared, no index" if e.no_index else "no code use"))
            computed = {(e.source, e.target) for e in edges}
            for m in net.selected:
                if m.kind != "imported":
                    continue
                for source, target, files, declared in m.imported.network_edges:
                    if (source, target) not in computed:
                        rows.append(f"recorded by {m.name}: {source} uses {target}: {count(files, 'file')}"
                                    + (f"  {declared}" if declared else ""))
            return "\n".join(rows) + "\n"


def _network_uses(root: Path, net, name: str, origin: str, notes: list[str]) -> str:
    from ..network import count_uses

    target = net.resolve(name)
    if target is None or target.kind == "this":
        raise DxError(f"no linked or imported repo named '{name}'")
    if not target.usable:
        raise DxError(f"{name} cannot answer: {target.state}")
    this = net.this
    files = [(e.path, e.imports) for e in this.index.file_entries()]
    others = {m.name: net.fqns(m) for m in net.selected if m.kind != "this" and m.usable}
    used = count_uses(files, net.fqns(this), others)
    found = used[target.name]
    rows = [f"# {root.name}  repos --uses {target.name} @{_commit(target)}  {len(found)} file(s)  "
            f"import-resolved  {net.origin(origin)}", *notes, *net.lines()]
    rows += _uses_lines(found, target.name, used)
    return "\n".join(rows) + "\n"
