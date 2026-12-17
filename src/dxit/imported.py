"""Metadata files published by other repos (dx export) and imported here (dx import).

    load_imported(root) -> list[ImportedRepo]    # sorted by name; bad files are left out
    load_imported_checked(root) -> (repos, skipped)  # skipped: [(name, reason)] for bad files
    parse_metadata(data: bytes) -> ImportedRepo  # raises MetadataError with the first problem
    imports_dir(root) -> Path                    # <root>/.dixit/imports
    valid_name(name) -> bool                     # a usable `dx import --as` name

The file format is JSON: {"format": 1, "repo", "commit" (string or null), "dirty" (bool, or null when the exporter could not tell),
"generated", "tool_version", "definitions": [{name, kind, signature, container, path,
package, start_line, end_line, fqn (types only)}]}. Paths are relative to the exporting repo.

Format 2 (written by dx export since the repository network) holds all of format 1 and:

    "build":   {"artifacts": [[group, artifact, version]], "dependencies": [[group, artifact, version, scope]]}
               the Maven coordinates of the exporting repository (empty lists without a pom.xml)
    "network": {"repos": [{"name", "kind"}], "edges": [{"from", "to", "files", "declared"}]}
               the exporter's network: repository names and kinds (linked, via <repo>, imported)
               and who uses whom (files = files with an import of the other's types; declared = the
               pom declaration, "" when none); never a local path
    "files":   [{"path", "sha256", "package", "imports": [[name, static 0/1, wildcard 0/1]],
                 "deps": [[file index, [types used], [types only imported]]],
                 "types": {Name: [lines]}, "qualified": [[Name, member, line]], "bare": {name: [lines]}}]
               one entry per Java file, sorted by path: the SHA-256 of its bytes with CRLF made LF, its
               dependencies inside the repository (indexes into "files"), and the names that may refer
               to another repository (see dxit.filedeps.DepGraph.export_record)

    "tag":     the release tag that points at "commit" in the exporting repository (the highest
               version when several do), or null; optional, so a file without it loads too, and a
               reader that predates it ignores it. Shown as `@<tag> (<commit>)`.

A format 1 file still loads; it gives definitions only.

An imported file is untrusted: it is checked when imported and again on every load.
Every string has no control, bidirectional or zero-width characters and at most
MAX_STRING characters; `commit` is empty/null or 7 to 64 hex digits; `path` is relative with `/` and no `..` segment or drive
letter; line numbers are integers from 1 with end not before start. The file is at most
MAX_FILE_BYTES and holds at most MAX_DEFINITIONS definitions, MAX_FILES files and MAX_ENTRIES
entries in its "files" section (imports, dependencies, names and line numbers together).
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

FORMAT_VERSION = 2
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_DEFINITIONS = 500_000
MAX_FILES = 200_000
MAX_ENTRIES = 20_000_000
MAX_NETWORK = 1000  # repositories, edges and build coordinates, each
MAX_STRING = 2000
STALE_DAYS = 30  # an imported file older than this gets a note wherever it is used
TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation"})
_STR_FIELDS = ("name", "kind", "signature", "container", "path", "package")
# C0 and C1 controls, line and paragraph separators, zero-width and bidirectional formatting
# characters (U+200B-U+200F, U+202A-U+202E, U+2060-U+2069, U+FEFF).
UNSAFE_CHARS = "\x00-\x1f\x7f-\x9f\u2028\u2029\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff"
_CONTROL = re.compile(f"[{UNSAFE_CHARS}]")
_COMMIT = re.compile(r"[0-9a-fA-F]{7,64}")
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]{0,99}")  # a release tag as recorded and shown
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DRIVE = re.compile(r"^[A-Za-z]:")


class MetadataError(ValueError):
    """The file is not usable metadata; the message is one line for the user."""


@dataclass(frozen=True)
class ImportedDefinition:
    name: str
    kind: str
    signature: str
    container: str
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


@dataclass(frozen=True, eq=False)
class ImportedFile:
    """One Java file of a format 2 metadata file (see the module docstring)."""
    path: str
    sha256: str
    package: str
    imports: tuple[tuple[str, bool, bool], ...]  # (name as written, static, wildcard)
    deps: tuple[tuple[int, tuple[str, ...], tuple[str, ...]], ...]  # (file index, used, import only)
    types: dict[str, tuple[int, ...]]
    qualified: tuple[tuple[str, str, int], ...]
    bare: dict[str, tuple[int, ...]]


@dataclass(frozen=True, eq=False)
class ImportedRepo:
    name: str  # the name it was imported under (set by load_imported)
    repo: str  # the exporting repo's own name
    commit: str  # "" when the exporter was not in git
    generated: str
    definitions: list[ImportedDefinition]
    dirty: bool | None = False  # the exporting working tree had uncommitted changes (None: unknown)
    format: int = 1
    files: tuple[ImportedFile, ...] = ()
    artifacts: tuple[tuple[str, ...], ...] = ()  # Maven (group, artifact, version)
    dependencies: tuple[tuple[str, ...], ...] = ()  # (group, artifact, version, scope)
    network_repos: tuple[tuple[str, str], ...] = ()  # (name, kind)
    network_edges: tuple[tuple[str, str, int, str], ...] = ()  # (from, to, files, declared)
    tag: str = ""  # the exporter's tag on `commit` ("" when none was recorded)

    @property
    def date(self) -> str:
        return self.generated[:10]

    def age_days(self, today: datetime.date | None = None) -> int | None:
        """Whole days since the file was generated (None when the date cannot be read)."""
        try:
            made = datetime.date.fromisoformat(self.date)
        except ValueError:
            return None
        return ((today or datetime.datetime.now(datetime.timezone.utc).date()) - made).days

    @property
    def label(self) -> str:
        """What follows `@` wherever the version of imported data is shown."""
        if not self.commit:
            return f"unknown ({self.date})"
        commit = self.commit[:10] + ("+unknown" if self.dirty is None else "+dirty" if self.dirty else "")
        return f"{self.tag} ({commit})" if self.tag else commit


def valid_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name)) and name != "all"


def imports_dir(root: Path) -> Path:
    return Path(root) / ".dixit" / "imports"


def check_text(value: object, what: str) -> str:
    """`value` when it is a clean string, else MetadataError."""
    if not isinstance(value, str):
        raise MetadataError(f"{what} is not a string")
    if len(value) > MAX_STRING:
        raise MetadataError(f"{what} is longer than {MAX_STRING} characters")
    if _CONTROL.search(value):
        raise MetadataError(f"{what} contains a control character")
    return value


def _check_path(path: str, what: str) -> None:
    if (not path or path.startswith("/") or "\\" in path or _DRIVE.match(path)
            or any(part in ("..", "") for part in path.split("/"))):
        raise MetadataError(f"{what} is not a relative path with '/' and no '..': {path[:60]!r}")


def is_clean(value: object) -> bool:
    """Whether `value` is a string that may be shown: not too long, no control, bidirectional or
    zero-width character (the check that imported files get, see check_text)."""
    return isinstance(value, str) and len(value) <= MAX_STRING and not _CONTROL.search(value)


def is_safe_path(path: object) -> bool:
    """Whether `path` is a clean relative path with '/' only: no `..`, drive, root, backslash or colon."""
    if not is_clean(path) or ":" in path:
        return False
    try:
        _check_path(path, "path")
    except MetadataError:
        return False
    return True


def parse_metadata(data: bytes) -> ImportedRepo:
    if len(data) > MAX_FILE_BYTES:
        raise MetadataError(f"file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except RecursionError:
        raise MetadataError("JSON is nested too deeply") from None
    except (ValueError, UnicodeDecodeError):
        raise MetadataError("not valid JSON") from None
    if not isinstance(doc, dict) or "format" not in doc:
        raise MetadataError("no format version")
    version = doc["format"]
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise MetadataError(f"bad format version {str(version)[:20]}")
    if version > FORMAT_VERSION:
        raise MetadataError(
            f"format version {version} is newer than this dx reads "
            f"(up to {FORMAT_VERSION}); upgrade dx or export again with an older dx")
    repo = check_text(doc.get("repo"), "repo")
    generated = check_text(doc.get("generated"), "generated")
    if not _DATE.match(generated):
        raise MetadataError("generated is not a date")
    commit = doc.get("commit")
    if commit is not None:
        commit = check_text(commit, "commit")
        if commit and not _COMMIT.fullmatch(commit):
            raise MetadataError("commit is not 7 to 64 hex digits")
    tag = doc.get("tag")
    if tag is not None and not (isinstance(tag, str) and TAG.fullmatch(tag) and is_clean(tag)):
        raise MetadataError("tag is not a tag name")
    dirty = doc.get("dirty", False)
    if dirty is not None and not isinstance(dirty, bool):
        raise MetadataError("dirty is not true, false or null")
    if "tool_version" in doc:
        check_text(doc["tool_version"], "tool_version")
    defs = doc.get("definitions")
    if not isinstance(defs, list):
        raise MetadataError("definitions is not a list")
    if len(defs) > MAX_DEFINITIONS:
        raise MetadataError(f"more than {MAX_DEFINITIONS} definitions")
    out: list[ImportedDefinition] = []
    for i, d in enumerate(defs, 1):
        where = f"definition {i}"
        if not isinstance(d, dict):
            raise MetadataError(f"{where} is not an object")
        values = [check_text(d.get(k), f"{where} {k}") for k in _STR_FIELDS]
        _check_path(values[4], f"{where} path")
        if "fqn" in d:
            check_text(d["fqn"], f"{where} fqn")
        start, end = d.get("start_line"), d.get("end_line")
        for label, n in (("start_line", start), ("end_line", end)):
            if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                raise MetadataError(f"{where} {label} is not a line number")
        if end < start:
            raise MetadataError(f"{where} ends before it starts")
        out.append(ImportedDefinition(*values[:5], start, end, values[5]))
    meta = ImportedRepo(repo, repo, commit or "", generated, out, dirty, tag=(tag or "") if commit else "")
    if version >= 2:
        meta = replace(meta, format=version, **_parse_format2(doc))
    return meta


_SHA256 = re.compile(r"[0-9a-f]{64}")
_JAVA_NAME = re.compile(r"[A-Za-z_$][\w$]*")


def _lines(value, what: str) -> tuple[int, ...]:
    if not isinstance(value, list) or not value:
        raise MetadataError(f"{what} is not a list of line numbers")
    for n in value:
        if type(n) is not int or n < 1:
            raise MetadataError(f"{what} holds something other than a line number")
    return tuple(value)


def _names_to_lines(value, what: str) -> dict[str, tuple[int, ...]]:
    if not isinstance(value, dict):
        raise MetadataError(f"{what} is not an object")
    out = {}
    for name, lines in value.items():
        if len(name) > MAX_STRING or not _JAVA_NAME.fullmatch(name):
            raise MetadataError(f"{what} holds a name that is not a Java name")
        out[name] = _lines(lines, f"{what} {name}")
    return out


def _coordinates(value, what: str) -> tuple[tuple[str, str, str], ...]:
    if not isinstance(value, list) or len(value) > MAX_NETWORK:
        raise MetadataError(f"{what} is not a list of at most {MAX_NETWORK} coordinates")
    out = []
    for c in value:
        if not isinstance(c, list) or len(c) not in (3, 4):
            raise MetadataError(f"{what} holds something other than [group, artifact, version(, scope)]")
        out.append(tuple(check_text(x, what) for x in c))
    return tuple(out)


def _parse_format2(doc: dict) -> dict:
    """The format 2 sections of a metadata file, checked (see the module docstring)."""
    fields: dict = {}
    build = doc.get("build", {})
    if not isinstance(build, dict):
        raise MetadataError("build is not an object")
    fields["artifacts"] = _coordinates(build.get("artifacts", []), "build artifacts")
    fields["dependencies"] = _coordinates(build.get("dependencies", []), "build dependencies")
    network = doc.get("network", {})
    if not isinstance(network, dict):
        raise MetadataError("network is not an object")
    repos, edges = network.get("repos", []), network.get("edges", [])
    if not isinstance(repos, list) or not isinstance(edges, list) or max(len(repos), len(edges)) > MAX_NETWORK:
        raise MetadataError(f"network repos and edges are not lists of at most {MAX_NETWORK}")
    fields["network_repos"] = tuple(
        (r["name"], check_text(r.get("kind"), "network repo kind")) for r in repos
        if (isinstance(r, dict) and isinstance(r.get("name"), str) and valid_name(r["name"]))
        or _raise("network repos holds an entry without a usable name"))
    rows = []
    for e in edges:
        if not isinstance(e, dict) or not all(isinstance(e.get(k), str) and valid_name(e[k]) for k in ("from", "to")):
            raise MetadataError("network edges holds an entry without usable names")
        files = e.get("files", 0)
        if type(files) is not int or files < 0:
            raise MetadataError("network edges holds a file count that is not a number")
        rows.append((e["from"], e["to"], files, check_text(e.get("declared", ""), "network edge declared")))
    fields["network_edges"] = tuple(rows)
    files = doc.get("files", [])
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise MetadataError(f"files is not a list of at most {MAX_FILES} files")
    entries = 0
    out: list[ImportedFile] = []
    for i, f in enumerate(files, 1):
        where = f"file {i}"
        if not isinstance(f, dict):
            raise MetadataError(f"{where} is not an object")
        path = check_text(f.get("path"), f"{where} path")
        _check_path(path, f"{where} path")
        digest = f.get("sha256")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise MetadataError(f"{where} sha256 is not 64 hex digits")
        package = check_text(f.get("package", ""), f"{where} package")
        imports = f.get("imports", [])
        deps = f.get("deps", [])
        qualified = f.get("qualified", [])
        if not all(isinstance(x, list) for x in (imports, deps, qualified)):
            raise MetadataError(f"{where} imports, deps or qualified is not a list")
        checked_imports = []
        for imp in imports:
            if (not isinstance(imp, list) or len(imp) != 3 or imp[1] not in (0, 1) or imp[2] not in (0, 1)
                    or isinstance(imp[1], bool) or isinstance(imp[2], bool)):
                raise MetadataError(f"{where} imports holds something other than [name, 0/1, 0/1]")
            checked_imports.append((check_text(imp[0], f"{where} import"), bool(imp[1]), bool(imp[2])))
        checked_deps = []
        for d in deps:
            if (not isinstance(d, list) or len(d) != 3 or type(d[0]) is not int or not 0 <= d[0] < len(files)
                    or not isinstance(d[1], list) or not isinstance(d[2], list)):
                raise MetadataError(f"{where} deps holds something other than [file index, [types], [types]]")
            checked_deps.append((d[0], tuple(check_text(t, f"{where} dep type") for t in d[1]),
                                 tuple(check_text(t, f"{where} dep type") for t in d[2])))
        checked_qualified = []
        for q in qualified:
            if (not isinstance(q, list) or len(q) != 3 or type(q[2]) is not int or q[2] < 1
                    or not all(isinstance(x, str) and len(x) <= MAX_STRING and _JAVA_NAME.fullmatch(x) for x in q[:2])):
                raise MetadataError(f"{where} qualified holds something other than [Name, member, line]")
            checked_qualified.append((q[0], q[1], q[2]))
        types = _names_to_lines(f.get("types", {}), f"{where} types")
        bare = _names_to_lines(f.get("bare", {}), f"{where} bare")
        entries += (len(checked_imports) + len(checked_deps) + len(checked_qualified)
                    + sum(len(v) + 1 for v in types.values()) + sum(len(v) + 1 for v in bare.values()))
        if entries > MAX_ENTRIES:
            raise MetadataError(f"files holds more than {MAX_ENTRIES} entries")
        out.append(ImportedFile(path, digest, package, tuple(checked_imports), tuple(checked_deps), types,
                                tuple(checked_qualified), bare))
    fields["files"] = tuple(out)
    return fields


def _raise(message: str):
    raise MetadataError(message)


def load_imported_checked(root: Path) -> tuple[list[ImportedRepo], list[tuple[str, str]]]:
    folder = imports_dir(root)
    try:
        files = sorted(folder.glob("*.json"))
    except OSError:
        return [], []
    repos: list[ImportedRepo] = []
    skipped: list[tuple[str, str]] = []
    for file in files:
        if not valid_name(file.stem):
            skipped.append((_CONTROL.sub("?", file.stem)[:64], "not a usable name"))
            continue
        try:
            meta = parse_metadata(file.read_bytes())
        except OSError as e:
            skipped.append((file.stem, f"cannot read: {e.strerror or e}"))
        except (MetadataError, RecursionError, ValueError) as e:
            skipped.append((file.stem, str(e)))
        else:
            repos.append(replace(meta, name=file.stem))
    return repos, skipped


def load_imported(root: Path) -> list[ImportedRepo]:
    return load_imported_checked(root)[0]


def skipped_lines(skipped: list[tuple[str, str]]) -> list[str]:
    return [f"skipped: {name}: {reason}" for name, reason in skipped]
