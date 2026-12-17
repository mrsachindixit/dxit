"""dx link: neighbour repositories of this one on this machine (see dxit.links)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError, count, find_root

PRECISION = "detected"

LINK_HELP = """\
Record a neighbour repository of this one: another checkout on this machine whose metadata dx may
then read. The link goes into <root>/.dixit/links.json, which is local to this machine: dx export
never copies it, and its absolute paths are printed only by --list. The folder must be a repository
root (it holds .git, a build file or .dixit/, and no folder above it is the repository), and not this
repository, your home folder or a drive root.

A repository's name is its folder name; the same name is used in rows written <repo>:<path>, in
--repo <name> and in dx export. The Maven artifactId is shown as evidence (pom: <group>:<artifact>),
and --repo accepts it as an alias when it names exactly one repository. Two folders with the same
name cannot both be linked.

--discover FOLDER looks at the folders directly inside FOLDER (one level) and links every repository
that this one declares as a dependency (upstream) or that declares this one (downstream), with the
declaration as evidence: pom.xml (pom:), Gradle (gradle:), package.json (npm:), pyproject.toml
(python:), Cargo.toml (cargo:) and go.mod (go:). Maven and Gradle coordinates match each other. When
the linked checkout has another version than the one declared, the line says so: (lib is 1.3.0), with
", not in <range>" when the declared range does not hold it, and ", declared <range>: not evaluated"
when dx cannot judge the range. Repositories whose build files name no coordinates are linked only by
hand: dx link <folder>. Build files are read as data: nothing is built, run or fetched.

With links, dx repos shows the network, and --repo all on def, refs, deps and dependents also answers
from the linked repositories' indexes. A directly linked repository's index is refreshed (written) like
this one's; repositories linked from a linked one are read only."""


def register(sub) -> None:
    p = sub.add_parser("link", help="link a neighbour repository on this machine", description=LINK_HELP,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?", help="the root folder of a neighbour repository")
    p.add_argument("--discover", metavar="FOLDER",
                   help="link the repositories directly inside FOLDER that depend on this one or that it depends on")
    p.add_argument("--list", action="store_true", help="list the links, with their paths")
    p.add_argument("--remove", metavar="NAME", help="remove a link")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> str:
    chosen = sum(bool(x) for x in (args.folder, args.discover, args.list, args.remove))
    if chosen != 1:
        raise DxError("link takes one of: <folder>, --discover <folder>, --list, --remove <name>")
    root = find_root()
    if args.list:
        return _list(root)
    if args.remove:
        return _remove(root, args.remove)
    if args.discover:
        return _discover(root, args.discover)
    return _link(root, args.folder)


def _existing(root: Path) -> tuple[list, list[str]]:
    """(links to keep when writing, lines about links dropped because this machine did not write them)."""
    from ..links import read_links

    current = read_links(root)
    if current.key_damaged:
        from ..links import KeyProblem, NOTE_KEY

        raise KeyProblem(NOTE_KEY)  # never replace a key file that may only be briefly unreadable
    if current.verified:
        return _rename(current.links)
    if not current.present:
        return [], []
    dropped = [link.name for link in current.links]
    if not dropped and not current.problems:
        return [], []
    return [], [f"dropped: {len(dropped)} link(s) could not be verified (copied, or the link key changed); "
                "link again" + (f": {', '.join(dropped)}" if dropped else "")]


def _rename(links: list) -> tuple[list, list[str]]:
    """Links stamped by an older dx are named by artifactId; a link's name is its folder's name, so
    each is renamed (the caller writes the file again, which stamps it again)."""
    from ..links import Link, repo_name

    kept: list[Link] = []
    notes: list[str] = []
    for link in links:
        name = repo_name(Path(link.path))
        if any(k.name == name for k in kept):
            notes.append(f"dropped: link {link.name} (another link is already named {name}; "
                         f"link the folder again after removing that one)")
            continue
        if name != link.name:
            notes.append(f"renamed: link {link.name} is now named {name} (the folder's name); "
                         "nothing for you to do, use the new name in --repo and in rows")
        kept.append(Link(name, link.path))
    return kept, notes


def _check_name(name: str, this_name: str, links: list, path: Path) -> None:
    import os

    if name == this_name:
        raise DxError(f"refused: the repository there has the same name as this one ({name})")
    for link in links:
        if link.name == name and os.path.normcase(link.path) != os.path.normcase(str(path)):
            raise DxError(f"a link named '{name}' already exists; remove it first: dx link --remove {name}")


def _link(root: Path, folder: str) -> str:
    from ..coords import build_project
    from ..links import Link, check_target, relation, repo_name, write_links

    target = check_target(folder, root)
    this_name, name = repo_name(root), repo_name(target)
    links, dropped = _existing(root)
    _check_name(name, this_name, links, target)
    already = any(link.name == name for link in links)
    if not already:
        links.append(Link(name, str(target)))
    write_links(root, links)
    other = build_project(target)
    direction, why = relation(build_project(root), other, name, this_name)
    row = f"{name}  {direction}" + (f"  {why}" if why else "  (linked by hand)")
    rows = [f"# {root.name}  link  1 linked  {PRECISION}  fresh", *dropped,
            *(f"note: {name}: {n}" for n in (other.notes if other is not None else [])),
            row + ("  (already linked)" if already else "")]
    return "\n".join(rows) + "\n"


def _discover(root: Path, folder: str) -> str:
    from ..coords import build_project
    from ..links import Link, check_target, relation, repo_name, write_links

    import os

    from ..links import is_local_path

    if not is_local_path(os.path.abspath(folder)):
        raise DxError(f"refused: {folder.replace(chr(92), '/')} is not a local path; link a local checkout")
    base = Path(folder)
    if not base.is_dir():
        raise DxError(f"not a folder: {folder}")
    from ..coords import has_coordinates

    this = build_project(root)
    if not has_coordinates(this):
        raise DxError("this repository has no build coordinates (no pom.xml, Gradle build, package.json, "
                      "pyproject.toml, Cargo.toml or go.mod that names it or a dependency); "
                      "link neighbours by hand: dx link <folder>")
    this_name = repo_name(root)
    links, dropped = _existing(root)
    rows: list[str] = []
    unrelated: list[str] = []
    no_pom: list[str] = []
    linked = 0
    try:
        children = sorted((c for c in base.iterdir() if c.is_dir() and not c.name.startswith(".")),
                          key=lambda c: c.name.lower())
    except OSError as e:
        raise DxError(f"cannot read {folder}: {e.strerror or e}") from None
    for child in children:
        try:
            target = check_target(child, root)
        except DxError:
            continue  # not a repository root (or this repository): not a neighbour
        other = build_project(target)
        name = repo_name(target)
        rows += [f"note: {name}: {n}" for n in (other.notes if other is not None else [])]
        if not has_coordinates(other):
            no_pom.append(name)
            continue
        direction, why = relation(this, other, name, this_name)
        if not why:
            unrelated.append(name)
            continue
        try:
            _check_name(name, this_name, links, target)
        except DxError as e:
            rows.append(f"not linked: {name}: {str(e).removeprefix('refused: ')}")
            continue
        already = any(link.name == name for link in links)
        if not already:
            links.append(Link(name, str(target)))
        linked += 1
        rows.append(f"{name}  {direction}  {why}" + ("  (already linked)" if already else ""))
    if linked or dropped:
        write_links(root, links)
    out = [f"# {root.name}  link --discover  {linked} linked  {PRECISION}  fresh", *dropped, *rows]
    if unrelated:
        out.append(f"not related: {', '.join(unrelated)}")
    if no_pom:
        out.append(f"no build coordinates (link by hand): {', '.join(no_pom)}")
    if not children:
        out.append(f"no folders inside {Path(folder).name}")
    return "\n".join(out) + "\n"


def _list(root: Path) -> str:
    from ..coords import build_project
    from ..links import check_target, read_links, relation, repo_name

    current = read_links(root)
    this, this_name = build_project(root), repo_name(root)
    rows = [f"# {root.name}  links  {count(len(current.links), 'link')}  {PRECISION}  fresh"]
    rows += [f"skipped: {p}" for p in current.problems]
    if current.key_damaged:
        from ..links import NOTE_KEY

        rows.append("note: " + NOTE_KEY)
    if current.links and not current.verified:
        rows.append(f"note: {count(len(current.links), 'link')} ignored: not made by dx link on this machine; "
                    "run dx link (or dx link --discover) to create them again")
    for link in current.links:
        shown = link.path.replace("\\", "/")
        if not current.verified:
            rows.append(f"{link.name}  not followed  {shown}")
            continue
        try:
            target = check_target(link.path, root)
        except DxError as e:
            rows.append(f"{link.name}  not usable: {e}  {shown}")
            continue
        name = repo_name(target)
        direction, _why = relation(this, build_project(target), name, this_name)
        rows.append(f"{name}  {direction}  {shown}")
    if not current.links:
        rows.append("no links; add one with: dx link <folder> or dx link --discover <folder>")
    return "\n".join(rows) + "\n"


def _remove(root: Path, name: str) -> str:
    from ..links import read_links, write_links

    current = read_links(root)
    from ..links import repo_name

    def named(link) -> bool:  # by its stored name, or by its folder's name (links of an older dx)
        return link.name == name or repo_name(Path(link.path)) == name

    if not any(named(link) for link in current.links):
        raise DxError(f"no link named '{name}'")
    keep = [link for link in current.links if not named(link)]
    # Links this machine did not write stay unstamped (read only) when one of them is removed.
    write_links(root, keep, stamp=current.verified)
    return f"# {root.name}  link {name}  removed  {PRECISION}  fresh\n"
