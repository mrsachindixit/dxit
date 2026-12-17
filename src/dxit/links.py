"""Links between local checkouts: `<root>/.dixit/links.json`, written by `dx link`.

A link records a neighbour repository of this one: its name (`repo_name`) and the absolute path of
its root on this machine. The file is machine-local state: `dx export` never copies it, and its paths
appear in no output except `dx link --list`.

    read_links(root) -> LinkFile            # the links, whether this machine wrote them, problems
    write_links(root, links)                # stamps and writes the file
    check_target(folder, this_root) -> Path # the neighbour's root, or DxError with the reason
    repo_name(root) -> str                  # the name rule
    artifact_id(root) -> str                # the Maven artifactId, evidence only

The name rule: a repository's name is its folder's name, with every run of characters other than
letters, digits, '.', '_' and '-' made '-' (1 to 64 characters, starting with a letter or digit, not
`all`). The same name is used for links, for the `<repo>:<path>` rows of other repositories, for
`--repo <name>` and as `dx export`'s default. The Maven artifactId is never a name; it is shown as
evidence (`dx link`, the network view) and `--repo` accepts it as an alias when it identifies exactly
one repository of the network.

Every links.json is untrusted data when it is read: its format, its size, each name and each path are
checked (a path must be a local one, see `is_local_path`, and is judged as a string before any
filesystem call). A file is *verified* when its `stamp` is the HMAC-SHA256, under a key kept in dx's
per-user cache folder (`link.key`), of this root's path and its links, which only `dx link` on this
machine writes. Only the links of a verified file are followed, in this repository and in every
repository reached through links; the links of any other file (committed to the repository, copied,
written on another machine, or checked with a key file that is damaged) are never followed: nothing at
their targets is opened, listed or run. dx refreshes (writes) only the index of a directly linked
repository; every other reached repository's index is opened read-only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import ntpath
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .common import DxError, dixit_folder, find_root, replace_file, user_cache_dir

FORMAT_VERSION = 1
MAX_LINKS = 100
MAX_FILE_BYTES = 1024 * 1024
MAX_PATH = 1000
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f  ​-‏‪-‮⁠-⁩﻿]")


@dataclass(frozen=True)
class Link:
    name: str
    path: str  # absolute, as recorded


@dataclass
class LinkFile:
    links: list[Link] = field(default_factory=list)
    verified: bool = False  # written by dx link on this machine for this root
    present: bool = False  # the file exists
    problems: list[str] = field(default_factory=list)  # one line per entry left out (no paths)
    key_damaged: bool = False  # the key file exists but cannot be used: nothing can be verified


def links_file(root: Path) -> Path:
    return Path(root) / ".dixit" / "links.json"


# --- the name rule ------------------------------------------------------------------------


def usable_name(name: str) -> bool:
    from .imported import valid_name

    return valid_name(name)


def artifact_id(root: Path) -> str:
    """The artifactId of the root pom.xml when it is a usable name, else "" (evidence, not a name)."""
    from .buildinfo import maven_artifact_id

    artifact = maven_artifact_id(root)
    return artifact if artifact and usable_name(artifact) else ""


def repo_name(root: Path) -> str:
    """The folder name of the repository's root, made usable."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(root).resolve().name).lstrip("-._")[:64].rstrip("-") or "repo"
    return name if usable_name(name) else f"{name[:55]}-repo"


# --- which folders may be linked ------------------------------------------------------------


def is_local_path(path: str, windows: bool | None = None) -> bool:
    r"""Whether `path` names a place on this machine, judged from the string alone (no filesystem
    call): on Windows a drive-letter path (`C:\x`, `C:/x`), never `\\host\share`, `//host/share`,
    `\\?\`, `\\.\` or anything that splits into a UNC drive; elsewhere an absolute `/` path."""
    if not isinstance(path, str) or not path:
        return False
    if (os.name == "nt") if windows is None else windows:
        if path[:2] in ("\\\\", "//", "\\/", "/\\"):
            return False
        drive, rest = ntpath.splitdrive(path)
        return bool(re.fullmatch("[A-Za-z]:", drive)) and rest[:1] in ("\\", "/")
    return path.startswith("/")


def _is_drive_root(path: Path) -> bool:
    return path.parent == path


def target_problem(folder: str | Path, this_root: Path) -> tuple[Path | None, str]:
    """(the resolved root of the repository at `folder`, "") when it may be linked from `this_root`,
    else (None, the reason, without the path): it must be a folder, a repository root by the common
    root rule (dxit.common.find_root gives the folder itself), and not `this_root`, the user's home
    folder or a drive root."""
    text = str(folder)
    if not Path(text).is_absolute():
        text = os.path.abspath(text)  # typed relative to the current folder; a link's path is absolute
    if not is_local_path(text):
        return None, "not a local path"
    path = Path(text)
    try:
        if not path.is_dir():
            return None, "not a folder"
        resolved = path.resolve()
        home = Path.home().resolve()
        this = Path(this_root).resolve()
    except OSError as e:
        return None, f"cannot be read ({e.strerror or e})"
    if _is_drive_root(resolved):
        return None, "a drive root"
    if resolved == home:
        return None, "your home folder"
    if resolved == this:
        return None, "this repository"
    try:
        found = find_root(str(resolved))
    except DxError:
        found = None
    if found != resolved:
        inside = f", it lies inside the repository {found.name}" if found is not None else ""
        return None, f"not a repository root (a root holds .git, a build file or .dixit/{inside})"
    return resolved, ""


def check_target(folder: str | Path, this_root: Path) -> Path:
    """The resolved root of the repository at `folder` (see target_problem), or DxError."""
    target, why = target_problem(folder, this_root)
    if target is None:
        shown = str(folder).replace("\\", "/")
        if why == "not a local path":
            raise DxError(f"refused: {shown} is not a local path; link a local checkout")
        if why in ("a drive root", "your home folder", "this repository"):
            raise DxError(f"refused: {shown} is {why}")
        raise DxError(f"{why}: {shown}" if why == "not a folder" else f"{shown} is {why}"
                      if why.startswith("not a repository root") else f"{shown} {why}")
    return target


# --- what the build files say ------------------------------------------------------------------


def declarations(declaring, declared) -> list[tuple[object, object]]:
    """(dependency, artifact): each dependency that the project `declaring` declares on an artifact
    that the project `declared` produces (dxit.coords.build_project; Maven and Gradle coordinates
    match each other). Either may be None (no coordinates)."""
    if declaring is None or declared is None:
        return []
    produced = {a.key: a for a in declared.artifacts}
    return [(d, produced[d.key]) for d in declaring.dependencies if d.key in produced]


_HIDDEN_SCOPES = {"maven": {"compile"}, "gradle": {"implementation", "api", "compile"}}


def evidence(dependency, artifact, name: str) -> str:
    """`<build>: <coordinate> <declared version or range>` (`pom:`, `gradle:`, `npm:`, `python:`,
    `cargo:`, `go:`), then the scope when it is not the default one (`test`, `dev`,
    `testImplementation`, ...), then, when the repository `name` that produces the artifact has
    another version than the text declared, `(<name> is <version>)`, with `, not in <declared>` when
    the declared range does not hold that version and `, declared <declared>: not evaluated` when dx
    cannot judge the range exactly (see dxit.coords.in_range)."""
    from .coords import LABELS, in_range

    text = f"{LABELS.get(dependency.kind, dependency.kind)}: {dependency}"
    if dependency.scope and dependency.scope not in _HIDDEN_SCOPES.get(dependency.kind, ()):
        text += f" {dependency.scope}"
    if dependency.version and artifact.version and dependency.version != artifact.version:
        verdict = in_range(dependency.kind, dependency.version, artifact.version)
        if verdict is False:
            text += f" ({name} is {artifact.version}, not in {dependency.version})"
        elif verdict is None:
            text += f" ({name} is {artifact.version}, declared {dependency.version}: not evaluated)"
        else:
            text += f" ({name} is {artifact.version})"
    return text


def relation(this, other, other_name: str, this_name: str) -> tuple[str, str]:
    """(direction, evidence) between this repository and a neighbour, from their build projects:
    `upstream` when this one declares the other, `downstream` when the other declares this one."""
    up = declarations(this, other)
    down = declarations(other, this)
    parts = [evidence(d, a, other_name) for d, a in up] + [evidence(d, a, this_name) for d, a in down]
    if up and down:
        return "upstream and downstream", "; ".join(parts)
    if up:
        return "upstream", "; ".join(parts)
    if down:
        return "downstream", "; ".join(parts)
    return "no declared dependency", ""


# --- the stamp ---------------------------------------------------------------------------------


class KeyProblem(DxError):
    """The key file exists but cannot be read or is not a key."""


NOTE_KEY = ("dx's link key file (link.key in its per-user cache folder) needs attention: it is damaged or "
            "unreadable, so no link can be verified; delete it, then run dx link again")


def _key(create: bool) -> bytes | None:
    """The per-user key of link stamps. None when there is no key file (and not `create`); a new key
    is made only when no key file exists. A key file that exists but cannot be read, or is not 32
    bytes, is never replaced: KeyProblem."""
    path = user_cache_dir() / "link.key"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = None
    except OSError as e:
        raise KeyProblem(NOTE_KEY + f" ({e.strerror or e})") from None
    if data is not None:
        if len(data) == 32:
            return data
        raise KeyProblem(NOTE_KEY)
    if not create:
        return None
    key = os.urandom(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_file(path, key)
    except OSError as e:
        raise DxError(f"cannot write the link key in dx's per-user cache folder: {e.strerror or e}") from None
    return key


def _stamp(key: bytes, root: Path, links: list[Link]) -> str:
    payload = json.dumps({"root": os.path.normcase(str(Path(root).resolve())),
                          "links": [[link.name, link.path] for link in links]}, sort_keys=True)
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


# --- reading and writing -------------------------------------------------------------------------


def read_links(root: Path) -> LinkFile:
    """The links of `<root>/.dixit/links.json`, checked as untrusted data. Entries that fail a check
    are left out and named in `problems`; a file that cannot be used at all gives no links."""
    target = links_file(root)
    out = LinkFile()
    try:
        if not target.is_file():
            return out
        out.present = True
        if target.stat().st_size > MAX_FILE_BYTES:
            out.problems.append(f"links file is larger than {MAX_FILE_BYTES // 1024} KB")
            return out
        doc = json.loads(target.read_bytes().decode("utf-8-sig"))
    except OSError as e:
        out.problems.append(f"cannot read the links file: {e.strerror or e}")
        return out
    except (ValueError, UnicodeDecodeError, RecursionError):
        out.problems.append("the links file is not valid JSON")
        return out
    if not isinstance(doc, dict) or doc.get("format") != FORMAT_VERSION or not isinstance(doc.get("links"), list):
        out.problems.append("the links file has an unknown format")
        return out
    entries = doc["links"]
    if len(entries) > MAX_LINKS:
        out.problems.append(f"the links file holds more than {MAX_LINKS} links; only the first {MAX_LINKS} are read")
        entries = entries[:MAX_LINKS]
    names: set[str] = set()
    for i, entry in enumerate(entries, 1):
        name = entry.get("name") if isinstance(entry, dict) else None
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not usable_name(name):
            out.problems.append(f"link {i}: not a usable name")
            continue
        if (not isinstance(path, str) or not path or len(path) > MAX_PATH or _CONTROL.search(path)
                or not is_local_path(path) or not Path(path).is_absolute()):
            out.problems.append(f"link {name}: not a local absolute path")
            continue
        if name in names:
            out.problems.append(f"link {name}: named twice")
            continue
        names.add(name)
        out.links.append(Link(name, path))
    stamp = doc.get("stamp")
    try:
        key = _key(create=False)
    except KeyProblem:
        out.key_damaged, key = True, None
    out.verified = (key is not None and isinstance(stamp, str) and not out.problems
                    and hmac.compare_digest(stamp, _stamp(key, root, out.links)))
    return out


def write_links(root: Path, links: list[Link], stamp: bool = True) -> None:
    """Write `<root>/.dixit/links.json`, with a stamp for this machine unless `stamp` is False.
    DxError when it cannot be written."""
    links = sorted(links, key=lambda link: link.name)
    doc = {"format": FORMAT_VERSION, "links": [{"name": link.name, "path": link.path} for link in links]}
    if stamp:
        doc["stamp"] = _stamp(_key(create=True), root, links)
    data = (json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        dixit_folder(root)
        replace_file(links_file(root), data)
    except OSError as e:
        raise DxError(f"cannot write .dixit/links.json: {e.strerror or e}") from None
