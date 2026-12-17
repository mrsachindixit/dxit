"""Build coordinates of a repository, from every build file dx reads as data (see dxit.links).

    build_project(root) -> MavenProject | None   # what the repository produces and declares
    in_range(kind, declared, actual)             # True, False, "plain" or None (see below)

A coordinate has a `kind`, the build that wrote it: `maven` (pom.xml), `gradle`, `npm`, `python`,
`cargo` or `go`. Maven and Gradle share one space of names (`group:artifact`); every other kind has
its own (`npm:@acme/lib`, `python:acme-lib`, ...), with the names normalised as the registry does
(PEP 503 for Python; case and `-`/`_` for Cargo).

What is read, as data only (nothing is evaluated, run or fetched):
- Gradle: settings.gradle(.kts) (`rootProject.name`, `include`), the build.gradle(.kts) of the root and
  of every included project (`group`, `version`, dependencies written as "group:name:version" strings,
  `group: , name: , version:` maps, or `libs.<alias>` of gradle/libs.versions.toml), gradle.properties
  (`group`, `version` and the properties a `$name` version names). `project(":x")` is a module of the
  same repository, not a coordinate. Comments are removed; nothing else (plugins, scripts, buildSrc).
- npm: package.json `name`, `version`, `dependencies`, `devDependencies`, `peerDependencies`,
  `optionalDependencies`, and the package.json of every `workspaces` folder.
- Python: pyproject.toml `[project]` (`name`, `version`, PEP 508 `dependencies` and
  `optional-dependencies`), `[dependency-groups]`, and the members of `[tool.uv.workspace]`.
- Cargo: Cargo.toml `[package]`, `[dependencies]`, `[dev-dependencies]`, `[build-dependencies]`,
  `[target.*.*dependencies]`, `[workspace.package]`, `[workspace.dependencies]` and the members of
  `[workspace]`.
- Go: go.mod `module` and `require` lines, and the go.mod of every `use` folder of go.work. A Go module's
  own version is a git tag, which is not read: Go edges show the declaration without a skew.

Every file is checked first: one larger than MAX_FILE_BYTES, one that resolves outside the repository,
one that is not valid JSON or TOML, is skipped with a note; a workspace pattern that would leave the
repository is refused with a note; values with control or invisible characters are shown as <invalid>.
"""

from __future__ import annotations

import json
import posixpath
import re
import tomllib
from pathlib import Path

from .buildinfo import Coordinate, MavenProject, maven_project

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 200
MAX_MEMBERS = 200  # workspace members read per build
MAX_COORDINATES = 1000  # dependencies kept per repository (dx import's limit on build coordinates)

LABELS = {"maven": "pom", "gradle": "gradle", "npm": "npm", "python": "python", "cargo": "cargo", "go": "go"}


# --- reading files as data ------------------------------------------------------------------------


def _read(root: Path, rel: str, notes: list[str]) -> bytes | None:
    """The bytes of `root/rel` when it is a file inside the repository of at most MAX_FILE_BYTES; None
    (with a note, unless the file does not exist) otherwise."""
    path = root / rel
    try:
        if not path.is_file():
            return None
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()):
            notes.append(f"{rel} lies outside the repository; not read")
            return None
        if resolved.stat().st_size > MAX_FILE_BYTES:
            notes.append(f"{rel} is larger than {MAX_FILE_BYTES // 1024} KB; not read")
            return None
        return resolved.read_bytes()
    except OSError as e:
        notes.append(f"{rel} cannot be read ({e.strerror or 'error'}); not read")
        return None


def _text(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace")


_JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"?|([{\[])|([}\]])')


def _json_too_deep(text: str, limit: int = MAX_JSON_DEPTH) -> bool:
    """True when JSON container nesting (`{` / `[` outside strings) exceeds `limit`."""
    depth = 0
    for m in _JSON_TOKEN.finditer(text):
        if m.group(1):
            depth += 1
            if depth > limit:
                return True
        elif m.group(2):
            depth = max(0, depth - 1)
    return False


def _json(root: Path, rel: str, notes: list[str]) -> dict | None:
    data = _read(root, rel, notes)
    if data is None:
        return None
    text = _text(data)
    if _json_too_deep(text):
        notes.append(f"{rel} is not valid JSON; not read")
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        notes.append(f"{rel} is not valid JSON; not read")
        return None
    if not isinstance(doc, dict):
        notes.append(f"{rel} is not a JSON object; not read")
        return None
    return doc


def _toml(root: Path, rel: str, notes: list[str]) -> dict | None:
    data = _read(root, rel, notes)
    if data is None:
        return None
    try:
        return tomllib.loads(_text(data))
    except (tomllib.TOMLDecodeError, RecursionError, ValueError):
        notes.append(f"{rel} is not valid TOML; not read")
        return None


def _str(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _members(root: Path, file: str, patterns, notes: list[str], marker: str) -> list[str]:
    """The folders (relative, '/') matched by the workspace `patterns` of `file` that hold `marker`;
    a pattern that is absolute or leaves the repository is refused with a note."""
    out: list[str] = []
    if not isinstance(patterns, list):
        return out
    for pat in patterns:
        if not isinstance(pat, str) or not pat.strip() or pat.startswith("!"):
            continue
        clean = posixpath.normpath(pat.strip().replace("\\", "/"))
        if posixpath.isabs(clean) or re.match(r"^[A-Za-z]:", clean) or clean == ".." or clean.startswith("../"):
            notes.append(f"{file}: workspace pattern '{pat[:80]}' leaves the repository; not read")
            continue
        try:
            hits = sorted(root.glob(clean)) if any(c in clean for c in "*?[") else [root / clean]
        except (NotImplementedError, ValueError, OSError):
            notes.append(f"{file}: workspace pattern '{pat[:80]}' cannot be used; not read")
            continue
        for hit in hits:
            try:
                rel = hit.relative_to(root).as_posix()
            except ValueError:
                continue
            if "node_modules" in hit.parts or rel in out or rel == ".":
                continue
            if (hit / marker).is_file():
                out.append(rel)
            if len(out) >= MAX_MEMBERS:
                notes.append(f"{file}: more than {MAX_MEMBERS} workspace members; only the first are read")
                return out
    return out


# --- Gradle -----------------------------------------------------------------------------------------

_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT = re.compile(r"(?:^|(?<=\s))//.*$", re.M)
_GROUP = re.compile(r"""^\s*(?:project\.)?group\s*(?:=\s*)?\(?\s*['"]([^'"\s]+)['"]""", re.M)
_VERSION = re.compile(r"""^\s*(?:project\.)?version\s*(?:=\s*)?\(?\s*['"]([^'"\s]+)['"]""", re.M)
_ROOT_NAME = re.compile(r"""rootProject\.name\s*=\s*['"]([^'"]+)['"]""")
_INCLUDE = re.compile(r"""^\s*include\b(.*?)(?:\n\s*\n|\n\s*(?=[A-Za-z_]\w*\s*[({=.])|\Z)""", re.M | re.S)
_QUOTED = re.compile(r"""['"]([^'"]+)['"]""")
_GRADLE_STRING = re.compile(
    r"""\b([A-Za-z_]\w*)\s*\(?\s*['"]([^'"\s:@$]+):([^'"\s:@$]+)(?::([^'"\s:@]*))?(?:[:@][^'"]*)?['"]""")
_GRADLE_MAP = re.compile(
    r"""\b([A-Za-z_]\w*)\s*\(?\s*group\s*[:=]\s*['"]([^'"]+)['"]\s*,\s*name\s*[:=]\s*['"]([^'"]+)['"]"""
    r"""(?:\s*,\s*version\s*[:=]\s*['"]([^'"]+)['"])?""")
_GRADLE_ALIAS = re.compile(r"""\b([A-Za-z_]\w*)\s*\(?\s*libs\.([A-Za-z_][\w.]*)""")
_NOT_A_CONFIGURATION = {"id", "group", "version", "include", "project", "plugin", "apply", "from", "mavenBom",
                        "url", "uri", "maven", "set", "put", "println", "exec", "commandLine", "args", "add"}
_DEFAULT_CONFIGURATIONS = {"implementation", "api", "compile"}


def _gradle_source(data: bytes) -> str:
    return _LINE_COMMENT.sub("", _BLOCK_COMMENT.sub("", _text(data)))


def _properties(data: bytes | None) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in _text(data or b"").splitlines():
        m = re.match(r"^\s*([\w.-]+)\s*[=:]\s*(.*?)\s*$", line)
        if m and not line.lstrip().startswith(("#", "!")):
            props.setdefault(m.group(1), m.group(2))
    return props


def _gradle_value(value: str, props: dict[str, str]) -> str:
    """A version or group as written, with `$name`/`${name}` taken from gradle.properties; "" when a
    reference is left that cannot be resolved (nothing is evaluated)."""
    def sub(m):
        return props.get(m.group(1) or m.group(2), "\0")

    out = re.sub(r"\$\{([\w.]+)\}|\$(\w+)", sub, value)
    return "" if "\0" in out or "$" in out else out


def _catalog(root: Path, notes: list[str]) -> dict[str, tuple[str, str, str]]:
    """The libraries of gradle/libs.versions.toml: alias with '.' -> (group, name, version)."""
    doc = _toml(root, "gradle/libs.versions.toml", notes) or {}
    versions = doc.get("versions") if isinstance(doc.get("versions"), dict) else {}
    out: dict[str, tuple[str, str, str]] = {}
    libraries = doc.get("libraries") if isinstance(doc.get("libraries"), dict) else {}
    for alias, spec in libraries.items():
        group = name = version = ""
        if isinstance(spec, str):
            parts = spec.split(":")
            if len(parts) >= 2:
                group, name, version = parts[0], parts[1], parts[2] if len(parts) > 2 else ""
        elif isinstance(spec, dict):
            module = _str(spec.get("module"))
            if module.count(":") == 1:
                group, name = module.split(":")
            else:
                group, name = _str(spec.get("group")), _str(spec.get("name"))
            v = spec.get("version")
            if isinstance(v, str):
                version = v
            elif isinstance(v, dict):
                ref = v.get("ref")
                version = _str(versions.get(ref)) if isinstance(ref, str) else _str(v.get("strictly") or v.get("require"))
        if group and name:
            out[re.sub(r"[-_.]+", ".", alias)] = (group, name, version.strip())
    return out


def _gradle(root: Path, notes: list[str]) -> tuple[list[Coordinate], list[Coordinate]]:
    settings_rel = next((f for f in ("settings.gradle.kts", "settings.gradle") if (root / f).is_file()), None)
    build_rel = next((f for f in ("build.gradle.kts", "build.gradle") if (root / f).is_file()), None)
    if settings_rel is None and build_rel is None:
        return [], []
    props = _properties(_read(root, "gradle.properties", notes))
    root_name, includes = root.name, []
    if settings_rel is not None:
        data = _read(root, settings_rel, notes)
        source = _gradle_source(data) if data is not None else ""
        m = _ROOT_NAME.search(source)
        if m:
            root_name = m.group(1)
        for block in _INCLUDE.finditer(source):
            for path in _QUOTED.findall(block.group(1)):
                path = ":" + path.strip().strip(":")
                if path != ":" and path not in includes and ".." not in path and "/" not in path and "\\" not in path:
                    includes.append(path)
    includes = includes[:MAX_MEMBERS]
    catalog = _catalog(root, notes)
    projects = [(root_name, build_rel)]
    for path in includes:
        folder = path.strip(":").replace(":", "/")
        rel = next((f"{folder}/{f}" for f in ("build.gradle.kts", "build.gradle") if (root / folder / f).is_file()), None)
        projects.append((path.rsplit(":", 1)[-1], rel))
    root_group = root_version = ""
    artifacts: list[Coordinate] = []
    deps: list[Coordinate] = []
    for i, (name, rel) in enumerate(projects):
        data = _read(root, rel, notes) if rel else None
        source = _gradle_source(data) if data is not None else ""
        group = _gradle_value((_GROUP.findall(source) or [""])[0], props)
        version = _gradle_value((_VERSION.findall(source) or [""])[0], props)
        if i == 0:
            root_group = group or _gradle_value(props.get("group", ""), props)
            root_version = version or _gradle_value(props.get("version", ""), props)
        group, version = group or root_group, version or root_version
        if group:
            artifacts.append(Coordinate(group, name, version, "", "gradle"))
        for m in _GRADLE_STRING.finditer(source):
            if m.group(1) not in _NOT_A_CONFIGURATION:
                deps.append(Coordinate(m.group(2), m.group(3), _gradle_value(m.group(4) or "", props),
                                       m.group(1), "gradle"))
        for m in _GRADLE_MAP.finditer(source):
            if m.group(1) not in _NOT_A_CONFIGURATION:
                deps.append(Coordinate(m.group(2), m.group(3), _gradle_value(m.group(4) or "", props),
                                       m.group(1), "gradle"))
        for m in _GRADLE_ALIAS.finditer(source):
            alias = m.group(2)
            if m.group(1) in _NOT_A_CONFIGURATION or alias.split(".")[0] in ("versions", "plugins", "bundles"):
                continue
            found = catalog.get(re.sub(r"[-_.]+", ".", alias))
            if found:
                deps.append(Coordinate(found[0], found[1], found[2], m.group(1), "gradle"))
    return artifacts, deps


# --- npm ----------------------------------------------------------------------------------------------

_NPM_SCOPES = (("dependencies", ""), ("devDependencies", "dev"), ("peerDependencies", "peer"),
               ("optionalDependencies", "optional"))


def _npm(root: Path, notes: list[str]) -> tuple[list[Coordinate], list[Coordinate]]:
    doc = _json(root, "package.json", notes)
    if doc is None:
        return [], []
    found = [doc]
    ws = doc.get("workspaces")
    if isinstance(ws, dict):
        ws = ws.get("packages")
    for rel in _members(root, "package.json", ws, notes, "package.json"):
        member = _json(root, f"{rel}/package.json", notes)
        if member is not None:
            found.append(member)
    artifacts, deps = [], []
    for pj in found:
        if _str(pj.get("name")):
            artifacts.append(Coordinate("", _str(pj.get("name")), _str(pj.get("version")), "", "npm"))
        for key, scope in _NPM_SCOPES:
            table = pj.get(key)
            if isinstance(table, dict):
                deps += [Coordinate("", name.strip(), _str(v), scope, "npm") for name, v in table.items()
                         if isinstance(name, str) and name.strip()]
    return artifacts, deps


# --- Python ---------------------------------------------------------------------------------------------

_PEP508 = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)$", re.S)


def _requirement(text: str, scope: str) -> Coordinate | None:
    if not isinstance(text, str):
        return None
    m = _PEP508.match(text.split(";", 1)[0])
    if not m:
        return None
    spec = m.group(2).strip()
    if spec.startswith("@"):
        spec = ""  # a URL: no version
    spec = re.sub(r"\s+", "", spec.strip("()"))
    return Coordinate("", m.group(1), spec, scope, "python")


def _python_one(doc: dict, out_a: list, out_d: list) -> None:
    project = doc.get("project") if isinstance(doc.get("project"), dict) else {}
    poetry = doc.get("tool", {}).get("poetry") if isinstance(doc.get("tool"), dict) else None
    poetry = poetry if isinstance(poetry, dict) else {}
    name = _str(project.get("name")) or _str(poetry.get("name"))
    if name:
        out_a.append(Coordinate("", name, _str(project.get("version")) or _str(poetry.get("version")), "", "python"))
    reqs = project.get("dependencies")
    for r in reqs if isinstance(reqs, list) else []:
        c = _requirement(r, "")
        if c:
            out_d.append(c)
    optional = project.get("optional-dependencies")
    for group in (optional.values() if isinstance(optional, dict) else []):
        for r in group if isinstance(group, list) else []:
            c = _requirement(r, "optional")
            if c:
                out_d.append(c)
    groups = doc.get("dependency-groups")
    for group in (groups.values() if isinstance(groups, dict) else []):
        for r in group if isinstance(group, list) else []:
            c = _requirement(r, "group")
            if c:
                out_d.append(c)
    table = poetry.get("dependencies")
    for dep, v in (table.items() if isinstance(table, dict) else []):
        if isinstance(dep, str) and dep.lower() != "python":
            version = v if isinstance(v, str) else _str(v.get("version")) if isinstance(v, dict) else ""
            out_d.append(Coordinate("", dep, version.strip(), "", "python"))


def _python(root: Path, notes: list[str]) -> tuple[list[Coordinate], list[Coordinate]]:
    doc = _toml(root, "pyproject.toml", notes)
    if doc is None:
        return [], []
    artifacts: list[Coordinate] = []
    deps: list[Coordinate] = []
    _python_one(doc, artifacts, deps)
    tool = doc.get("tool") if isinstance(doc.get("tool"), dict) else {}
    uv = tool.get("uv") if isinstance(tool.get("uv"), dict) else {}
    workspace = uv.get("workspace") if isinstance(uv.get("workspace"), dict) else {}
    for rel in _members(root, "pyproject.toml", workspace.get("members"), notes, "pyproject.toml"):
        member = _toml(root, f"{rel}/pyproject.toml", notes)
        if member is not None:
            _python_one(member, artifacts, deps)
    return artifacts, deps


# --- Cargo ----------------------------------------------------------------------------------------------

_CARGO_TABLES = (("dependencies", ""), ("dev-dependencies", "dev"), ("build-dependencies", "build"))


def _cargo_deps(doc: dict, shared: dict, out: list) -> None:
    tables = [(doc.get(key), scope) for key, scope in _CARGO_TABLES]
    targets = doc.get("target")
    for target in (targets.values() if isinstance(targets, dict) else []):
        if isinstance(target, dict):
            tables += [(target.get(key), scope) for key, scope in _CARGO_TABLES]
    for table, scope in tables:
        for name, spec in (table.items() if isinstance(table, dict) else []):
            if isinstance(spec, dict) and spec.get("workspace") is True:
                spec = shared.get(name, "")
            version = spec if isinstance(spec, str) else _str(spec.get("version")) if isinstance(spec, dict) else ""
            crate = _str(spec.get("package")) if isinstance(spec, dict) else ""
            out.append(Coordinate("", crate or name, version.strip(), scope, "cargo"))


def _cargo(root: Path, notes: list[str]) -> tuple[list[Coordinate], list[Coordinate]]:
    doc = _toml(root, "Cargo.toml", notes)
    if doc is None:
        return [], []
    workspace = doc.get("workspace") if isinstance(doc.get("workspace"), dict) else {}
    shared_package = workspace.get("package") if isinstance(workspace.get("package"), dict) else {}
    shared = workspace.get("dependencies") if isinstance(workspace.get("dependencies"), dict) else {}
    found = [doc]
    for rel in _members(root, "Cargo.toml", workspace.get("members"), notes, "Cargo.toml"):
        member = _toml(root, f"{rel}/Cargo.toml", notes)
        if member is not None:
            found.append(member)
    artifacts: list[Coordinate] = []
    deps: list[Coordinate] = []
    for toml in found:
        package = toml.get("package") if isinstance(toml.get("package"), dict) else {}
        if _str(package.get("name")):
            version = package.get("version")
            if isinstance(version, dict) and version.get("workspace") is True:
                version = shared_package.get("version")
            artifacts.append(Coordinate("", _str(package.get("name")), _str(version), "", "cargo"))
        _cargo_deps(toml, shared, deps)
    return artifacts, deps


# --- Go ----------------------------------------------------------------------------------------------------


def _gomod(root: Path, rel: str, notes: list[str], artifacts: list, deps: list) -> None:
    data = _read(root, rel, notes)
    if data is None:
        return
    in_block = False
    for raw in _text(data).splitlines():
        indirect = "// indirect" in raw
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if in_block:
            if line == ")":
                in_block = False
                continue
            parts = line.split()
        else:
            m = re.match(r"^(module|require)\s+(.*)$", line)
            if not m:
                continue
            if m.group(1) == "module":
                path = m.group(2).strip().strip('"')
                if path and " " not in path:
                    artifacts.append(Coordinate("", path, "", "", "go"))
                continue
            if m.group(2).strip() == "(":
                in_block = True
                continue
            parts = m.group(2).split()
        if len(parts) == 2:
            deps.append(Coordinate("", parts[0].strip('"'), parts[1], "indirect" if indirect else "", "go"))


def _go(root: Path, notes: list[str]) -> tuple[list[Coordinate], list[Coordinate]]:
    artifacts: list[Coordinate] = []
    deps: list[Coordinate] = []
    _gomod(root, "go.mod", notes, artifacts, deps)
    data = _read(root, "go.work", notes)
    if data is not None:
        uses: list[str] = []
        block = False
        for raw in _text(data).splitlines():
            line = raw.split("//", 1)[0].strip()
            if block:
                if line == ")":
                    block = False
                elif line:
                    uses.append(line.strip('"'))
            elif re.match(r"^use\s*\($", line):
                block = True
            elif line.startswith("use "):
                uses.append(line[4:].strip().strip('"'))
        for rel in _members(root, "go.work", uses, notes, "go.mod"):
            _gomod(root, f"{rel}/go.mod", notes, artifacts, deps)
    return artifacts, deps


# --- one repository --------------------------------------------------------------------------------------


def build_project(root: Path) -> MavenProject | None:
    """The coordinates of the repository at `root` from all its builds (Maven first), or None when
    no build names or declares anything and nothing needed a note."""
    from .imported import is_clean

    root = Path(root)
    notes: list[str] = []
    artifacts: list[Coordinate] = []
    declared: list[Coordinate] = []
    maven = maven_project(root)
    if maven is not None:
        artifacts += maven.artifacts
        declared += maven.dependencies
        notes += maven.notes
    for reader in (_gradle, _npm, _python, _cargo, _go):
        try:
            a, d = reader(root, notes)
        except RecursionError:
            notes.append(f"a {reader.__name__.strip('_')} build file is nested too deeply; not read")
            continue
        artifacts += a
        declared += d
    if not artifacts and not declared:
        return MavenProject([], [], notes) if notes else None
    bad = 0

    def shown(value: str) -> str:
        nonlocal bad
        if is_clean(value):
            return value
        bad += 1
        return "<invalid>"

    def vetted(c: Coordinate) -> Coordinate:
        if c.kind == "maven":
            return c  # vetted by maven_project
        return Coordinate(shown(c.group), shown(c.artifact), shown(c.version), shown(c.scope), c.kind)

    seen: set[str] = set()
    produced: list[Coordinate] = []
    for a in map(vetted, artifacts):
        if a.key not in seen:
            seen.add(a.key)
            produced.append(a)
    deps: dict[str, Coordinate] = {}
    for d in map(vetted, declared):
        if d.key not in seen and d.key not in deps:
            deps[d.key] = d
    kept = sorted(deps.values(), key=lambda c: c.key)
    if len(kept) > MAX_COORDINATES:
        notes.append(f"more than {MAX_COORDINATES} declared dependencies; only the first {MAX_COORDINATES} are read")
        kept = kept[:MAX_COORDINATES]
    if bad:
        notes.append(f"{bad} build value(s) with control or invisible characters shown as <invalid>")
    return MavenProject(produced, kept, notes)


def has_coordinates(project) -> bool:
    return project is not None and bool(project.artifacts or project.dependencies)


# --- version ranges ----------------------------------------------------------------------------------------

_NUMS = re.compile(r"^v?(\d+(?:\.\d+)*)$")


def _nums(text: str) -> tuple[int, ...] | None:
    m = _NUMS.match(text.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _cmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = max(len(a), len(b))
    a, b = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
    return (a > b) - (a < b)


def _bump(parts: tuple[int, ...], at: int) -> tuple[int, ...]:
    """The smallest version above every version that starts with parts[:at+1]."""
    return parts[:at] + (parts[at] + 1,)


_PARTIAL = re.compile(r"^v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?$")


def _partial(text: str) -> tuple[int, ...] | None:
    """`1.2.x` -> (1, 2); `1` -> (1,); `*` -> (); None when it is not a plain (partial) version."""
    m = _PARTIAL.match(text)
    if not m:
        return None
    out: list[int] = []
    for g in m.groups():
        if g is None or g in "xX*":
            break
        out.append(int(g))
    return tuple(out)


def _semver_comparator(token: str, default: str) -> list[tuple[str, tuple[int, ...]]] | None:
    """One npm or Cargo comparator as [(op, version)] that must all hold; None when not understood."""
    m = re.match(r"^(\^|~>?|>=|<=|>|<|=)?\s*(.+)$", token)
    if not m:
        return None
    op, ver = m.group(1) or default, m.group(2).strip()
    p = _partial(ver)
    if p is None:
        return None
    if not p:
        return [] if op in ("=", "^", "~", ">=", "<=") else None if op in (">", "<") else []
    full = len(p) == 3
    padded = p + (0,) * (3 - len(p))
    if op == "^":
        i = next((k for k, x in enumerate(p) if x != 0), len(p) - 1)
        return [(">=", padded), ("<", _bump(p, i))]
    if op in ("~", "~>"):
        return [(">=", padded), ("<", _bump(p, min(1, len(p) - 1)))]
    if op == "=":
        return [("=", padded)] if full else [(">=", padded), ("<", _bump(p, len(p) - 1))]
    if op == ">":
        return [(">", padded)] if full else [(">=", _bump(p, len(p) - 1))]
    if op == "<=":
        return [("<=", padded)] if full else [("<", _bump(p, len(p) - 1))]
    return [(op, padded)]  # >=, <


def _holds(constraints, v: tuple[int, ...]) -> bool:
    for op, b in constraints:
        c = _cmp(v, b)
        if not {"=": c == 0, ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0}[op]:
            return False
    return True


def _npm_in(declared: str, v: tuple[int, ...]) -> bool | None:
    rng = declared.strip()
    if rng.startswith("workspace:"):
        rng = rng[len("workspace:"):]
        if rng in ("*", ""):
            return True
        if rng in ("^", "~"):
            return None
    if rng in ("", "*", "x", "X"):
        return True
    if ":" in rng or "/" in rng:
        return None  # file:, link:, git, a URL or a tarball: no version to compare
    verdict = False
    for alt in rng.split("||"):
        alt = alt.strip()
        hyphen = re.match(r"^(\S+)\s+-\s+(\S+)$", alt)
        constraints: list = []
        if hyphen:
            lo, hi = _partial(hyphen.group(1)), _partial(hyphen.group(2))
            if lo is None or hi is None:
                return None
            constraints.append((">=", lo + (0,) * (3 - len(lo))))
            if hi:
                constraints += [("<=", hi)] if len(hi) == 3 else [("<", _bump(hi, len(hi) - 1))]
        else:
            tokens = re.findall(r"(?:\^|~>?|>=|<=|>|<|=)?\s*[^\s]+", alt)
            for token in tokens:
                c = _semver_comparator(token.replace(" ", ""), "=")
                if c is None:
                    return None
                constraints += c
        if _holds(constraints, v):
            verdict = True
    return verdict


def _cargo_in(declared: str, v: tuple[int, ...]) -> bool | None:
    constraints: list = []
    for token in declared.split(","):
        token = token.strip()
        if not token:
            return None
        c = _semver_comparator(token.replace(" ", ""), "^")
        if c is None:
            return None
        constraints += c
    return _holds(constraints, v)


def _pep440_in(declared: str, v: tuple[int, ...]) -> bool | None:
    for spec in declared.split(","):
        m = re.match(r"^(~=|==|!=|<=|>=|<|>)\s*([0-9][0-9.]*?)(\.\*)?$", spec.strip())
        if not m:
            return None  # ===, a pre-, post- or dev-release, an epoch, a local version: not evaluated
        op, ver, star = m.group(1), _nums(m.group(2)), m.group(3)
        if ver is None or (star and op not in ("==", "!=")):
            return None
        if star:
            ok = v[:len(ver)] + (0,) * max(0, len(ver) - len(v)) == ver
            ok = ok if op == "==" else not ok
        elif op == "~=":
            if len(ver) < 2:
                return None
            ok = _cmp(v, ver) >= 0 and _cmp(v, _bump(ver, len(ver) - 2)) < 0
        else:
            c = _cmp(v, ver)
            ok = {"==": c == 0, "!=": c != 0, "<=": c <= 0, ">=": c >= 0, "<": c < 0, ">": c > 0}[op]
        if not ok:
            return False
    return True


def _maven_range_in(declared: str, v: tuple[int, ...]) -> bool | None:
    sets = re.findall(r"([\[(])\s*([^,\[\]()]*?)\s*(?:,\s*([^,\[\]()]*?)\s*)?([\])])", declared)
    if not sets or re.sub(r"[\[(][^\[\]()]*[\])]|,|\s", "", declared):
        return None
    for lo_b, lo, hi, hi_b in sets:
        single = hi is None
        lo_v = _nums(lo) if lo else ()
        hi_v = _nums(hi) if hi else ()
        hi = hi or ""
        if lo_v is None or hi_v is None:
            return None
        if lo_b == "[" and hi_b == "]" and lo and not hi and single:
            if _cmp(v, lo_v) == 0:
                return True
            continue
        ok = True
        if lo:
            ok &= _cmp(v, lo_v) >= 0 if lo_b == "[" else _cmp(v, lo_v) > 0
        if hi:
            ok &= _cmp(v, hi_v) <= 0 if hi_b == "]" else _cmp(v, hi_v) < 0
        if ok:
            return True
    return False


def in_range(kind: str, declared: str, actual: str):
    """Whether the version `actual` of a checkout satisfies what was `declared` for it in a build of
    kind `kind`: True or False when that can be judged exactly, None when it cannot (a range form,
    a pre-release, a URL, a tag such as `latest`), and "plain" for a Maven or Gradle version that is
    not a range (that version is the one meant; dx states the difference without judging)."""
    v = _nums(actual)
    if kind in ("maven", "gradle"):
        d = declared.strip().removesuffix("!!")
        if d.startswith(("[", "(")):
            return _maven_range_in(d, v) if v is not None else None
        if kind == "gradle" and d.endswith("+"):
            prefix = d[:-1].rstrip(".")
            if not prefix:
                return True
            p = _nums(prefix)
            return None if p is None or v is None else v[:len(p)] == p
        if d.startswith("latest.") or "$" in d:
            return None
        return "plain"
    if v is None:
        return None
    if kind == "npm":
        return _npm_in(declared, v)
    if kind == "cargo":
        return _cargo_in(declared, v)
    if kind == "python":
        return _pep440_in(declared, v)
    return None
