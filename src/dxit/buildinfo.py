"""Read build files: which commands build and test a repo, and how its modules depend on each other.

Everything here is derived from files at or just below the repo root. Heavy imports
(xml, tomllib, subprocess) happen inside the functions that need them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ACTIONS = ("build", "test", "test-one", "lint", "format", "fix", "run")

BUILD_FILES = (
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "package.json",
    "pyproject.toml",
    "Makefile",
    "Cargo.toml",
    "go.mod",
)
_SKIP_DIRS = {"node_modules", "target", "build", "dist", "venv"}


@dataclass
class Action:
    action: str
    command: str
    evidence: str  # file or file:line
    precision: str  # detected | convention
    notes: list[str] = field(default_factory=list)  # printed directly under the action line

    def as_dict(self) -> dict:
        d = {
            "action": self.action,
            "command": self.command,
            "evidence": self.evidence,
            "precision": self.precision,
        }
        if self.notes:
            d["notes"] = self.notes
        return d


@dataclass
class System:
    name: str
    files: list[str]
    actions: list[Action] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)  # executables this system needs
    ci_tokens: tuple[str, ...] = ()  # command words that mark a CI step as using this system


@dataclass
class Module:
    path: str  # relative to the root, "." for the root itself
    name: str
    depends_on: list[str] = field(default_factory=list)
    pattern: bool = False  # dependencies were found by text pattern, not by parsing


# ---------------------------------------------------------------- small helpers


def _read_lines(path: Path) -> list[str]:
    from .common import split_lines

    return split_lines(path.read_bytes())


def _find_line(lines: list[str], pattern: str) -> int | None:
    rx = re.compile(pattern)
    for i, line in enumerate(lines, 1):
        if rx.search(line):
            return i
    return None


def _ev(file: str, line: int | None) -> str:
    return f"{file}:{line}" if line else file


def _first(lines: list[str], file: str, *patterns: str) -> str | None:
    """Evidence for the first pattern that matches a line, or None."""
    for p in patterns:
        n = _find_line(lines, p)
        if n:
            return _ev(file, n)
    return None


def _safe_lines(path: Path, problems: list[str], rel: str) -> list[str] | None:
    try:
        return _read_lines(path)
    except OSError as e:
        problems.append(f"unreadable: {rel}: {e.strerror or e}")
        return None


_MUTATING = re.compile(
    r"--fix\b|--write\b|--apply\b|(?<!\S)-w(?!\S)|(?<!\w)sed\s+(?:-\S*\s+)*-i|"
    r"(?<![\w-])(?:format|fmt)(?![\w-])(?!.*(?:--check|--diff|--dry-run))|"
    r"(?<!install )(?<![\w-])(?:black|isort)(?![\w-])(?!.*(?:--check|--diff))"
)
_TEST_UPDATE = re.compile(r"(?<!\S)-u(?!\S)|--updateSnapshot\b|--update-snapshots?\b|--snapshot-update\b")
_CHANGES_FILES = "this script changes files"
_INTERPRETERS = {"bash", "sh", "zsh", "node", "python", "python3", "pwsh", "powershell", "ruby", "perl", "cmd"}
_WRAPPERS = {"mvnw", "gradlew", "mvnw.cmd", "gradlew.bat"}


def _segments(body: str) -> list[str]:
    """The simple commands of a shell line, split at &&, ||, ; and |; leading @ - + (Make) removed."""
    return [seg.lstrip("@-+ ").strip() for seg in re.split(r"&&|\|\||;|\|", body) if seg.strip()]


def _handover(segment: str) -> str | None:
    """`runs <what>` when the command is a script or program this code cannot read, else None."""
    tokens = [t for t in segment.split() if not re.fullmatch(r"[A-Za-z_]\w*=\S*", t)]
    if not tokens:
        return None
    first = tokens[0]
    base = first.rsplit("/", 1)[-1]
    if base in _WRAPPERS or "node_modules/.bin" in first:
        return None
    if first.startswith(("$(", "${")):
        return first if not first.startswith(("$(MAKE)", "${MAKE}")) else None
    if base in _INTERPRETERS:
        arg = next((t for t in tokens[1:] if not t.startswith("-")), None)
        flag_first = len(tokens) > 1 and tokens[1].startswith("-")
        if arg and not flag_first and not arg.startswith(("$(", "${")):
            return f"{base} {arg}"
        return None
    if "/" in first or re.search(r"\.(?:sh|js|mjs|cjs|ps1|py|bat|cmd)$", first):
        return first
    return None


class _Reach:
    """What a script or Make target runs, followed through the scripts and targets it calls."""

    def __init__(self, testing: bool):
        self.testing = testing
        self.mutating = False
        self.not_inspected: list[str] = []

    def line(self, segment: str) -> None:
        if _MUTATING.search(segment) or (self.testing and _TEST_UPDATE.search(segment)):
            self.mutating = True
        what = _handover(segment)
        if what:
            note = f"runs {what}; not inspected"
            if note not in self.not_inspected:
                self.not_inspected.append(note)

    def notes(self) -> list[str]:
        return ([_CHANGES_FILES] if self.mutating else []) + self.not_inspected


def _npm_names(segment: str, scripts: dict) -> list[str]:
    """Script names that one command line of a package.json script runs."""
    tokens = [t for t in segment.split() if not re.fullmatch(r"[A-Za-z_]\w*=\S*", t)]
    if not tokens:
        return []
    cmd, rest = tokens[0], [t for t in tokens[1:] if not t.startswith("-")]
    names: list[str] = []
    if cmd in ("npm", "pnpm", "yarn"):
        if rest and rest[0] in ("run", "run-script"):
            names = rest[1:2]
        elif cmd == "npm" and rest and rest[0] in ("test", "t", "tst", "start", "stop", "restart"):
            names = ["test" if rest[0] in ("t", "tst") else rest[0]]
        elif cmd != "npm" and rest and rest[0] in scripts:
            names = rest[:1]
    elif cmd in ("run-s", "run-p", "npm-run-all", "npm-run-all2"):
        names = rest
    found: list[str] = []
    for n in names:
        if "*" in n:
            rx = re.compile("^" + re.escape(n).replace(r"\*\*", ".*").replace(r"\*", "[^:]*") + "$")
            found += sorted(k for k in scripts if rx.match(k))
        elif n in scripts:
            found.append(n)
    return found


def _npm_reach(scripts: dict, name: str, testing: bool) -> _Reach:
    reach = _Reach(testing)
    seen: set[str] = set()

    def visit(n: str) -> None:
        if n in seen or n not in scripts:
            return
        seen.add(n)
        for part in (f"pre{n}", n, f"post{n}"):
            if part not in scripts:
                continue
            for seg in _segments(str(scripts[part])):
                reach.line(seg)
                for ref in _npm_names(seg, scripts):
                    visit(ref)
            seen.add(part)

    visit(name)
    return reach


def _action_from(action: str, command: str, evidence: str, reach: _Reach, *, convention: bool = False) -> Action:
    """An action for a script or recipe. A lint/format that rewrites files becomes `fix`; others keep their name."""
    notes = reach.notes()
    if reach.mutating and action in ("lint", "format"):
        action = "fix"
    return Action(action, command, evidence, "convention" if convention else "detected", notes)


# ---------------------------------------------------------------- commands


def _maven(root: Path, problems: list[str]) -> System:
    system = System("maven", ["pom.xml"], tools=["java"], ci_tokens=("mvn", "mvnw"))
    wrapper = (root / "mvnw").exists()
    mvn = "./mvnw" if wrapper else "mvn"
    if wrapper:
        system.notes.append("on Windows cmd.exe use mvnw.cmd (./mvnw works in PowerShell and POSIX shells)")
    else:
        system.tools.insert(0, "mvn")
    lines = _safe_lines(root / "pom.xml", problems, "pom.xml") or []
    plugins = _pom_build_plugins(root / "pom.xml", problems)
    lines = _pom_search_lines(lines)

    def ev(artifact: str) -> str | None:
        """Evidence for a plugin that really is in <build><plugins>; the line skips comments and managed/reporting blocks."""
        if artifact not in plugins:
            return None
        return _first(lines, "pom.xml", re.escape(artifact)) or "pom.xml"

    surefire = ev("maven-surefire-plugin") or ev("maven-failsafe-plugin")
    test_ev, test_prec = (surefire, "detected") if surefire else ("pom.xml", "convention")
    system.actions += [
        Action("build", f"{mvn} -q -DskipTests package", "pom.xml", "convention"),
        Action("test", f"{mvn} -q test", test_ev, test_prec),
        Action(
            "test-one",
            f"{mvn} -q -Dtest=<Class>#<method> test",
            test_ev,
            test_prec,
            ['in PowerShell quote the -Dtest value: "-Dtest=<Class>#<method>"'],
        ),
    ]
    for plugin, goal in (
        ("maven-checkstyle-plugin", "checkstyle:check"),
        ("spotless-maven-plugin", "spotless:check"),
        ("maven-pmd-plugin", "pmd:check"),
        ("spotbugs-maven-plugin", "spotbugs:check"),
    ):
        found = ev(plugin)
        if found:
            system.actions.append(Action("lint", f"{mvn} -q {goal}", found, "detected"))
    found = ev("spring-boot-maven-plugin")
    if found:
        system.actions.append(Action("run", f"{mvn} spring-boot:run", found, "detected"))
    return system


def _pom_build_plugins(pom: Path, problems: list[str]) -> set[str]:
    """artifactIds in <project><build><plugins> (not pluginManagement, reporting or profiles)."""
    try:
        project = _parse_pom(pom)
    except OSError:
        return set()  # already reported by the caller's read
    except Exception as e:  # ParseError
        problems.append(f"unreadable: pom.xml: {e}")
        return set()
    build = _child(project, "build")
    plugins = _child(build, "plugins") if build is not None else None
    if plugins is None:
        return set()
    return {a for p in plugins if _local(p.tag) == "plugin" for a in [_text(p, "artifactId")] if a}


def _pom_search_lines(lines: list[str]) -> list[str]:
    """Lines with XML comments and pluginManagement/reporting blocks blanked, so line numbers still match."""
    text = re.sub(r"<!--.*?-->", lambda m: re.sub(r"[^\n]", " ", m.group(0)), "\n".join(lines), flags=re.S)
    for tag in ("pluginManagement", "reporting", "profiles"):
        text = re.sub(
            rf"<{tag}\b.*?</{tag}>", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S
        )
    return text.split("\n")


def _gradle(root: Path, problems: list[str]) -> System:
    files = [f for f in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts") if (root / f).is_file()]
    system = System("gradle", files, tools=["java"], ci_tokens=("gradle", "gradlew"))
    wrapper = (root / "gradlew").exists()
    gradle = "./gradlew" if wrapper else "gradle"
    if wrapper:
        system.notes.append("on Windows cmd.exe use gradlew.bat (./gradlew works in PowerShell and POSIX shells)")
    else:
        system.tools.insert(0, "gradle")
    system.actions += [
        Action("build", f"{gradle} build -x test", files[0], "convention"),
        Action("test", f"{gradle} test", files[0], "convention"),
        Action("test-one", f"{gradle} test --tests <Class>.<method>", files[0], "convention"),
    ]
    texts = {f: _safe_lines(root / f, problems, f) or [] for f in files}
    for f in files:
        lines = texts[f]
        for rx, task in (
            (r"checkstyle", "checkstyleMain"),
            (r"spotless", "spotlessCheck"),
            (r"detekt", "detekt"),
            (r"ktlint", "ktlintCheck"),
        ):
            n = _find_line(lines, rx)
            if n and not any(a.action == "lint" and a.command.endswith(task) for a in system.actions):
                system.actions.append(Action("lint", f"{gradle} {task}", _ev(f, n), "detected"))
        n = _find_line(lines, r"""(?:id\s*\(?\s*['"]application['"]|^\s*application\s*$|\bapply plugin:\s*['"]application['"])""")
        if n and not any(a.action == "run" for a in system.actions):
            system.actions.append(Action("run", f"{gradle} run", _ev(f, n), "detected"))
    return system


def _package_json(root: Path, problems: list[str]) -> System | None:
    rel = "package.json"
    try:
        text = (root / rel).read_bytes().decode("utf-8-sig", errors="replace")
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        problems.append(f"unreadable: {rel}: {getattr(e, 'strerror', None) or e}")
        return None
    lines = text.split("\n")
    if (root / "pnpm-lock.yaml").exists():
        runner, run, exe = "pnpm", "pnpm run", "pnpm exec"
    elif (root / "yarn.lock").exists():
        runner, run, exe = "yarn", "yarn", "yarn"
    else:
        runner, run, exe = "npm", "npm run", "npx"
    test_cmd = "npm test" if runner == "npm" else f"{runner} test"
    system = System(runner, [rel], tools=["node", runner], ci_tokens=(runner, "npx", "node"))
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}

    def script_line(name: str) -> str:
        return _ev(rel, _find_line(lines, rf'"{re.escape(name)}"\s*:'))

    def from_script(action: str, command: str, name: str) -> None:
        reach = _npm_reach(scripts, name, testing=action == "test")
        system.actions.append(_action_from(action, command, script_line(name), reach))

    if "build" in scripts:
        from_script("build", f"{run} build", "build")
    if "test" in scripts:
        from_script("test", test_cmd, "test")
    deps = {}
    for key in ("dependencies", "devDependencies"):
        if isinstance(data.get(key), dict):
            deps.update(data[key])
    script_text = " ".join(str(v) for v in scripts.values())
    for tool, cmd in (("jest", f"{exe} jest <file> -t <name>"), ("vitest", f"{exe} vitest run <file> -t <name>")):
        if tool in deps:
            system.actions.append(Action("test-one", cmd, script_line(tool) if _find_line(lines, rf'"{tool}"\s*:') else rel, "convention"))
            break
        if re.search(rf"\b{tool}\b", script_text):
            system.actions.append(Action("test-one", cmd, script_line("test"), "convention"))
            break
    if "lint" in scripts:
        from_script("lint", f"{run} lint", "lint")
    for name in ("format:check", "format-check", "prettier:check"):
        if name in scripts:
            from_script("format", f"{run} {name}", name)
            break
    for name in ("start", "dev"):
        if name in scripts:
            from_script("run", f"{runner} start" if name == "start" else f"{run} dev", name)
            break
    return system


def _python(root: Path, problems: list[str]) -> System | None:
    rel = "pyproject.toml"
    import tomllib

    try:
        raw = (root / rel).read_bytes()
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError) as e:  # TOMLDecodeError is a ValueError
        problems.append(f"unreadable: {rel}: {getattr(e, 'strerror', None) or e}")
        return None
    lines = _read_lines(root / rel)
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    if (root / "uv.lock").exists():
        prefix, extra = "uv run ", "uv"
    elif "poetry" in tool:
        prefix, extra = "poetry run ", "poetry"
    else:
        prefix, extra = "", None
    system = System("python", [rel], tools=["python"] + ([extra] if extra else []), ci_tokens=("pytest", "python", "uv", "poetry", "ruff", "black"))
    py_prefix = prefix + "python -m "
    pytest_ev = _first(lines, rel, r"\[tool\.pytest", r"\bpytest\b")
    if pytest_ev or (root / "tests").is_dir():
        precision = "detected" if pytest_ev else "convention"
        evidence = pytest_ev or "tests/"
        system.actions.append(Action("test", f"{py_prefix}pytest -q", evidence, precision))
        system.actions.append(Action("test-one", f"{py_prefix}pytest -q <file>::<test>", evidence, precision))
    if "ruff" in tool or _find_line(lines, r"\bruff\b"):
        ev = _first(lines, rel, r"\[tool\.ruff", r"\bruff\b")
        system.actions.append(Action("lint", f"{prefix}ruff check .", ev or rel, "detected"))
        system.actions.append(Action("format", f"{prefix}ruff format --check .", ev or rel, "detected"))
    elif "black" in tool or _find_line(lines, r"\bblack\b"):
        ev = _first(lines, rel, r"\[tool\.black", r"\bblack\b")
        system.actions.append(Action("format", f"{prefix}black --check .", ev or rel, "detected"))
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    scripts = project.get("scripts")
    if not isinstance(scripts, dict) and isinstance(tool.get("poetry"), dict):
        scripts = tool["poetry"].get("scripts")
    if prefix and isinstance(scripts, dict) and scripts:
        name = sorted(scripts)[0]
        system.actions.append(Action("run", f"{prefix}{name}", _ev(rel, _find_line(lines, rf"^\s*{re.escape(name)}\s*=")), "detected"))
    return system


_TARGET = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_./-]*)\s*:(?![=:])")
_VARIABLE = re.compile(r"^([A-Za-z_]\w*)\s*(?:[:?+]|::)?=\s*(.*)$")


def _make_parse(lines: list[str]):
    """Targets (first line), prerequisites, recipe lines and simple variables of a Makefile."""
    first: dict[str, int] = {}
    prereqs: dict[str, list[str]] = {}
    recipes: dict[str, list[str]] = {}
    variables: dict[str, str] = {}
    current = None
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        while line.endswith("\\") and i < len(lines):  # continuation
            line = line[:-1] + " " + lines[i].strip()
            i += 1
        if line.startswith("\t") or (current and line.startswith(" ") and line.strip()):
            if current and not line.strip().startswith("#"):
                recipes[current].append(line.strip())
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _TARGET.match(line)
        if m and "%" not in m.group(1):
            current = m.group(1)
            first.setdefault(current, i if "\\" not in line else i)
            rest = line[m.end():]
            deps, _, inline = rest.partition(";")
            prereqs.setdefault(current, []).extend(
                t for t in re.split(r"[\s|]+", deps.split("#")[0]) if t and not re.search(r"[$%=]", t)
            )
            recipes.setdefault(current, [])
            if inline.strip():
                recipes[current].append(inline.strip())
            continue
        current = None
        v = _VARIABLE.match(line)
        if v:
            variables[v.group(1)] = v.group(2).split("#")[0].strip()
    return first, prereqs, recipes, variables


def _make_expand(text: str, variables: dict[str, str]) -> str:
    for _ in range(3):
        new = re.sub(
            r"\$[({](\w+)[)}]",
            lambda m: m.group(0) if m.group(1) == "MAKE" or m.group(1) not in variables else variables[m.group(1)],
            text,
        )
        if new == text:
            break
        text = new
    return text


def _make_reach(info, name: str, testing: bool) -> _Reach:
    _first_line, prereqs, recipes, variables = info
    reach = _Reach(testing)
    seen: set[str] = set()

    def visit(t: str) -> None:
        if t in seen or t not in recipes:
            return
        seen.add(t)
        for p in prereqs.get(t, []):
            visit(p)
        for raw in recipes[t]:
            for seg in _segments(_make_expand(raw, variables)):
                tokens = seg.split()
                if tokens and (tokens[0] in ("$(MAKE)", "${MAKE}", "make")):
                    args, skip = [], False
                    for tok in tokens[1:]:
                        if skip:
                            skip = False
                        elif tok in ("-C", "-f", "--directory", "--file"):
                            skip = True
                            reach.not_inspected.append(f"runs {tokens[0]} {tok} ...; not inspected")
                        elif not tok.startswith("-") and "=" not in tok:
                            args.append(tok)
                    for a in args:
                        visit(a)
                    continue
                reach.line(seg)

    visit(name)
    reach.not_inspected = list(dict.fromkeys(reach.not_inspected))
    return reach


def _make(root: Path, problems: list[str]) -> System | None:
    lines = _safe_lines(root / "Makefile", problems, "Makefile")
    if lines is None:
        return None
    info = _make_parse(lines)
    targets = {}
    for i, line in enumerate(lines, 1):
        m = _TARGET.match(line)
        if m and "%" not in m.group(1):
            targets.setdefault(m.group(1), i)
    system = System("make", ["Makefile"], tools=["make"], ci_tokens=("make",))
    wanted = (
        ("build", ("build", "all")),
        ("test", ("test", "check")),
        ("lint", ("lint",)),
        ("format", ("format-check", "fmt-check", "check-format")),
        ("run", ("run",)),
    )
    for action, names in wanted:
        for t in names:
            if t not in targets:
                continue
            reach = _make_reach(info, t, testing=action == "test")
            if t == "check" and reach.mutating:
                action = "fix"  # `check` here rewrites files, so it is not a test command
            system.actions.append(_action_from(action, f"make {t}", _ev("Makefile", targets[t]), reach))
            break
    return system


def _cargo(root: Path, problems: list[str]) -> System:
    lines = _safe_lines(root / "Cargo.toml", problems, "Cargo.toml") or []
    system = System("cargo", ["Cargo.toml"], tools=["cargo"], ci_tokens=("cargo",))
    system.actions += [
        Action("build", "cargo build", "Cargo.toml", "convention"),
        Action("test", "cargo test", "Cargo.toml", "convention"),
        Action("test-one", "cargo test <name>", "Cargo.toml", "convention"),
    ]
    clippy = _first(lines, "Cargo.toml", r"clippy")
    if clippy:
        system.actions.append(Action("lint", "cargo clippy", clippy, "detected"))
    elif (root / "clippy.toml").exists() or (root / ".clippy.toml").exists():
        system.actions.append(Action("lint", "cargo clippy", "clippy.toml", "detected"))
    for f in ("rustfmt.toml", ".rustfmt.toml"):
        if (root / f).exists():
            system.actions.append(Action("format", "cargo fmt --check", f, "detected"))
            break
    bin_ev = _first(lines, "Cargo.toml", r"^\s*\[\[bin\]\]")
    if bin_ev or (root / "src" / "main.rs").exists():
        system.actions.append(Action("run", "cargo run", bin_ev or "src/main.rs", "detected"))
    return system


def _go(root: Path, problems: list[str]) -> System:
    system = System("go", ["go.mod"], tools=["go"], ci_tokens=("go",))
    system.actions += [
        Action("build", "go build ./...", "go.mod", "convention"),
        Action("test", "go test ./...", "go.mod", "convention"),
        Action("test-one", "go test ./... -run <Name>", "go.mod", "convention"),
    ]
    for f in (".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json"):
        if (root / f).exists():
            system.actions.append(Action("lint", "golangci-lint run", f, "detected"))
            break
    if (root / "main.go").exists():
        system.actions.append(Action("run", "go run .", "main.go", "detected"))
    return system


def detect_systems(root: Path, problems: list[str]) -> list[System]:
    systems: list[System] = []
    has = lambda name: (root / name).is_file()  # noqa: E731
    if has("pom.xml"):
        systems.append(_maven(root, problems))
    if any(has(f) for f in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")):
        systems.append(_gradle(root, problems))
    if has("package.json"):
        s = _package_json(root, problems)
        if s:
            systems.append(s)
    if has("pyproject.toml"):
        s = _python(root, problems)
        if s:
            systems.append(s)
    if has("Makefile"):
        s = _make(root, problems)
        if s:
            systems.append(s)
    if has("Cargo.toml"):
        systems.append(_cargo(root, problems))
    if has("go.mod"):
        systems.append(_go(root, problems))
    return systems


def also_found(root: Path) -> list[str]:
    """Build files one folder below the root, sorted."""
    found = []
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return []
    for d in children:
        if d.name.startswith(".") or d.name in _SKIP_DIRS:
            continue
        for f in BUILD_FILES:
            if (d / f).is_file():
                found.append(f"{d.name}/{f}")
    return found


def ci_commands(root: Path, systems: list[System], limit: int = 10) -> list[tuple[str, int, str]]:
    """`run:` commands from GitHub workflows that mention a detected tool: (file, line, command)."""
    tokens = {t for s in systems for t in s.ci_tokens}
    out: list[tuple[str, int, str]] = []
    if not tokens:
        return out
    wf = root / ".github" / "workflows"
    try:
        files = sorted(p for p in wf.iterdir() if p.suffix in (".yml", ".yaml") and p.is_file())
    except OSError:
        return out
    rx = re.compile(r"^(\s*)(?:-\s+)?run:\s*(.*)$")

    def mentions(cmd: str) -> bool:
        words = {w[2:] if w.startswith("./") else w for w in re.findall(r"[\w./-]+", cmd)}
        return bool(words & tokens)

    for f in files:
        try:
            lines = _read_lines(f)
        except OSError:
            continue
        rel = f.relative_to(root).as_posix()
        i = 0
        while i < len(lines):
            m = rx.match(lines[i])
            if not m:
                i += 1
                continue
            value = m.group(2).strip()
            if value[:1] in ("|", ">"):
                base = len(lines[i]) - len(lines[i].lstrip())
                j = i + 1
                while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > base):
                    cmd = lines[j].strip()
                    if cmd and not cmd.startswith("#") and mentions(cmd):
                        out.append((rel, j + 1, cmd))
                    j += 1
                i = j
                continue
            if value and not value.startswith("#") and mentions(value):
                out.append((rel, i + 1, value.strip("\"'")))
            i += 1
    return out[:limit]


NOT_RUN = "not run: inside the repository or the current folder"


def _which(name: str, root: Path | None) -> tuple[str | None, bool]:
    """(where `name` is found on PATH, whether dx may run it). A program that dx may run is
    preferred; one inside the repository or the current folder is reported but never run."""
    from .common import find_program, path_candidates, program_names

    found = find_program(name, root)
    if found:
        return found, True
    others = path_candidates(program_names(name))
    return (str(others[0]), False) if others else (None, False)


def tool_status(names: list[str], versions: bool, root: Path | None = None) -> list[dict]:
    result = []
    for name in names:
        path, runnable = _which(name, root)
        entry = {"tool": name, "status": "found" if path else "missing", "path": path}
        if path and versions:
            entry["version"] = _version(path, name) if runnable else NOT_RUN
        result.append(entry)
    return result


_VERSION_ARG = {"java": "-version", "go": "version"}


def parse_version(name: str, stdout: str, stderr: str) -> str:
    """The version line of a tool's version output (java prints it on stderr), or `unknown`."""
    lines = [ln.strip() for ln in (stdout + "\n" + stderr).splitlines()]
    lines = [ln for ln in lines if ln and not re.fullmatch(r"[-=_ ]+", ln)]
    if name == "gradle":
        lines = [ln for ln in lines if ln.startswith("Gradle ")]
    return lines[0] if lines else "unknown"


def _version(path: str, name: str) -> str:
    import subprocess

    from .common import neutral_folder

    try:
        done = subprocess.run(
            [path, _VERSION_ARG.get(name, "--version")],
            cwd=neutral_folder(),  # no project file of the current folder is read (.mvn/jvm.config, ...)
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if done.returncode != 0:
        return "unknown"
    return parse_version(name, done.stdout, done.stderr)


# ---------------------------------------------------------------- modules


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el, name: str) -> str | None:
    c = _child(el, name)
    return c.text.strip() if c is not None and c.text and c.text.strip() else None


def _parse_pom(path: Path):
    import xml.etree.ElementTree as ET

    return ET.parse(path).getroot()


def _maven_modules(root: Path, problems: list[str]) -> list[Module]:
    import posixpath

    nodes: list[tuple[str, str, str, list[str]]] = []  # path, group, artifact, dep keys
    has_children: dict[str, bool] = {}
    seen: set[str] = set()

    def visit(pom_rel: str) -> None:
        if pom_rel in seen:
            return
        seen.add(pom_rel)
        rel = posixpath.dirname(pom_rel) or "."
        try:
            project = _parse_pom(root / pom_rel)
        except FileNotFoundError:
            problems.append(f"unreadable: {pom_rel}: not found")
            return
        except Exception as e:  # ParseError, OSError
            problems.append(f"unreadable: {pom_rel}: {getattr(e, 'strerror', None) or e}")
            return
        parent = _child(project, "parent")
        artifact = _text(project, "artifactId") or rel
        group = _text(project, "groupId") or (_text(parent, "groupId") if parent is not None else None) or ""
        deps = []
        dependencies = _child(project, "dependencies")
        if dependencies is not None:
            for d in dependencies:
                if _local(d.tag) != "dependency":
                    continue
                dg, da = _text(d, "groupId") or "", _text(d, "artifactId") or ""
                dg = dg.replace("${project.groupId}", group).replace("${pom.groupId}", group)
                deps.append(f"{dg}:{da}")
        mods = _child(project, "modules")
        children = [m.text.strip() for m in mods if _local(m.tag) == "module" and m.text and m.text.strip()] if mods is not None else []
        has_children[rel] = bool(children)
        nodes.append((rel, group, artifact, deps))
        for c in children:
            c = c.replace("\\", "/")
            target = posixpath.normpath(posixpath.join(rel, c))
            if not posixpath.basename(target).endswith(".xml"):
                target = posixpath.normpath(posixpath.join(target, "pom.xml"))
            if target.startswith("../") or target == ".." or posixpath.isabs(target):
                problems.append(f"unreadable: {pom_rel}: module '{c}' is outside the repo")
                continue
            visit(target)

    visit("pom.xml")
    nodes = [n for n in nodes if not (n[0] == "." and has_children.get(".")) ]
    keys = {f"{g}:{a}": a for _p, g, a, _d in nodes}
    return [
        Module(p, a, sorted({keys[k] for k in deps if k in keys and keys[k] != a}))
        for p, _g, a, deps in sorted(nodes)
    ]


# ---------------------------------------------------------------- Maven coordinates


@dataclass(frozen=True)
class Coordinate:
    """One artifact: what a module produces or what a build declares as a dependency. `kind` is the
    build that wrote it (see dxit.coords): Maven and Gradle share `group:artifact` names; npm, Python,
    Cargo and Go coordinates have no group and a name space of their own."""

    group: str
    artifact: str
    version: str = ""  # "" when the build gives none that dx can resolve; a range as written
    scope: str = ""  # a dependency's <scope> or configuration as written ("" when none)
    kind: str = "maven"  # maven | gradle | npm | python | cargo | go

    @property
    def key(self) -> str:
        if self.kind in ("maven", "gradle"):
            return f"{self.group}:{self.artifact}"
        name = self.artifact
        if self.kind == "python":  # PEP 503
            name = re.sub(r"[-_.]+", "-", name).lower()
        elif self.kind == "cargo":  # crates.io treats - and _ (and case) alike
            name = name.replace("-", "_").lower()
        return f"{self.kind}:{name}"

    def __str__(self) -> str:
        name = f"{self.group}:{self.artifact}" if self.kind in ("maven", "gradle") else self.artifact
        return f"{name} {self.version}" if self.version else name


@dataclass
class MavenProject:
    """The Maven coordinates of a repository: the artifacts its modules produce (root pom first) and
    the dependencies they declare (`<dependencies>` of every module, the repository's own modules left
    out, the first declaration of a key kept)."""

    artifacts: list[Coordinate]
    dependencies: list[Coordinate]
    notes: list[str] = field(default_factory=list)  # one line per problem with the poms


MAX_POM_BYTES = 4 * 1024 * 1024  # a larger pom.xml is not read (a neighbour's files are untrusted)
MAX_POMS = 500
_PROPERTY = re.compile(r"\$\{([^${}]+)\}")


MAX_PROPERTY_CHARS = 1000  # a version, group, artifact or scope longer than this is not a coordinate


class _TooLong(Exception):
    pass


def _resolve_properties(value: str, properties: dict[str, str], notes: list[str] | None = None) -> str:
    """`value` with `${name}` replaced from `properties` (a few rounds, for properties that name
    others); "" when a reference is left that cannot be resolved, or when the text would grow past
    MAX_PROPERTY_CHARS (a pom of a few hundred bytes can otherwise expand to gigabytes): then `notes`
    gets one line."""
    size = 0

    def substitute(m) -> str:
        nonlocal size
        text = properties.get(m.group(1).strip(), m.group(0))
        size += len(text)
        if size > MAX_PROPERTY_CHARS:
            raise _TooLong
        return text

    try:
        for _ in range(5):
            if "${" not in value:
                return value
            if len(value) > MAX_PROPERTY_CHARS:
                raise _TooLong
            size = 0
            value = _PROPERTY.sub(substitute, value)
    except _TooLong:
        line = f"a pom property expands past {MAX_PROPERTY_CHARS} characters and is not used"
        if notes is not None and line not in notes:
            notes.append(line)
        return ""
    return "" if "${" in value else value


def maven_artifact_id(root: Path) -> str | None:
    """The artifactId of `<root>/pom.xml` as written, or None (no readable pom, no artifactId)."""
    path = Path(root) / "pom.xml"
    try:
        if path.stat().st_size > MAX_POM_BYTES:
            return None
        return _text(_parse_pom(path), "artifactId")
    except Exception:  # missing, unreadable or not XML
        return None


def maven_project(root: Path) -> MavenProject | None:
    """The Maven coordinates of the repository at `root`, read from `pom.xml` and the module poms it
    names (never outside `root`), or None when `root` has no readable `pom.xml` with an artifactId.
    Versions written as `${property}` are resolved from the `<properties>` of the pom and of the
    repository's root pom, `${project.version}` and the parent's version; a dependency without a
    version takes the one in a `<dependencyManagement>` of the repository. Nothing else (no parent
    pom outside the repository, no profile, no settings file) is read."""
    import posixpath

    root = Path(root)
    found: list[tuple[str, object]] = []  # (pom path relative to root, parsed project)
    queue, seen = ["pom.xml"], set()
    while queue and len(seen) < MAX_POMS:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        path = root / rel
        try:
            if path.stat().st_size > MAX_POM_BYTES:
                continue
            project = _parse_pom(path)
        except Exception:  # missing, unreadable or not XML: that module gives nothing
            continue
        found.append((rel, project))
        mods = _child(project, "modules")
        folder = posixpath.dirname(rel)
        for m in (mods if mods is not None else []):
            if _local(m.tag) != "module" or not (m.text and m.text.strip()):
                continue
            target = posixpath.normpath(posixpath.join(folder, m.text.strip().replace("\\", "/")))
            if not target.endswith(".xml"):
                target = posixpath.normpath(posixpath.join(target, "pom.xml"))
            if target == ".." or target.startswith("../") or posixpath.isabs(target) or ":" in target:
                continue
            queue.append(target)
    if not found or found[0][0] != "pom.xml" or not _text(found[0][1], "artifactId"):
        return None

    def own(project) -> tuple[dict[str, str], str, str, str]:
        """(properties, group, artifact, version) of one pom, before resolution."""
        parent = _child(project, "parent")
        props: dict[str, str] = {}
        properties = _child(project, "properties")
        for p in (properties if properties is not None else []):
            if isinstance(p.tag, str) and p.text is not None:
                props[_local(p.tag)] = p.text.strip()
        group = _text(project, "groupId") or (_text(parent, "groupId") if parent is not None else None) or ""
        version = _text(project, "version") or (_text(parent, "version") if parent is not None else None) or ""
        if parent is not None:
            for key in ("version", "groupId"):
                if _text(parent, key):
                    props[f"project.parent.{key}"] = props[f"parent.{key}"] = _text(parent, key)
        return props, group, _text(project, "artifactId") or "", version

    notes: list[str] = []
    root_props = own(found[0][1])[0]
    artifacts: list[Coordinate] = []
    declared: list[tuple[str, str, str, str]] = []  # group, artifact, version, scope
    managed: dict[str, str] = {}
    for _rel, project in found:
        props, group, artifact, version = own(project)
        props = {**root_props, **props}
        for prefix in ("project.", "pom.", ""):
            props.setdefault(f"{prefix}groupId", group)
            props.setdefault(f"{prefix}artifactId", artifact)
            props.setdefault(f"{prefix}version", version)
        group = _resolve_properties(group, props, notes)
        artifacts.append(Coordinate(group, _resolve_properties(artifact, props, notes),
                                    _resolve_properties(version, props, notes)))
        management = _child(project, "dependencyManagement")
        blocks = [(_child(management, "dependencies"), True)] if management is not None else []
        blocks.append((_child(project, "dependencies"), False))
        for block, is_managed in blocks:
            for d in (block if block is not None else []):
                if not isinstance(d.tag, str) or _local(d.tag) != "dependency":
                    continue
                dg = _resolve_properties(_text(d, "groupId") or "", props, notes)
                da = _resolve_properties(_text(d, "artifactId") or "", props, notes)
                dv = _resolve_properties(_text(d, "version") or "", props, notes)
                if not dg or not da:
                    continue
                if is_managed:
                    managed.setdefault(f"{dg}:{da}", dv)
                else:
                    declared.append((dg, da, dv, _resolve_properties(_text(d, "scope") or "", props, notes)))
    own_keys = {a.key for a in artifacts}
    dependencies: dict[str, Coordinate] = {}
    for dg, da, dv, scope in declared:
        key = f"{dg}:{da}"
        if key not in own_keys and key not in dependencies:
            dependencies[key] = Coordinate(dg, da, dv or managed.get(key, ""), scope)
    from .imported import is_clean

    bad = 0

    def shown(value: str) -> str:
        nonlocal bad
        if is_clean(value):
            return value
        bad += 1
        return "<invalid>"

    def vetted(c: Coordinate) -> Coordinate:
        return Coordinate(shown(c.group), shown(c.artifact), shown(c.version), shown(c.scope))

    result = MavenProject([vetted(a) for a in artifacts],
                          [vetted(d) for d in sorted(dependencies.values(), key=lambda c: c.key)], notes)
    if bad:
        result.notes.append(f"{bad} pom value(s) with control or invisible characters shown as <invalid>")
    return result


_QUOTED = re.compile(r"""['"]([^'"]+)['"]""")


def _gradle_modules(root: Path, problems: list[str]) -> list[Module]:
    settings = next((root / f for f in ("settings.gradle", "settings.gradle.kts") if (root / f).is_file()), None)
    paths: list[str] = []
    root_name = root.name
    if settings is not None:
        slines = _safe_lines(settings, problems, settings.name) or []
        i = 0
        while i < len(slines):
            line = slines[i]
            m = re.match(r"\s*rootProject\.name\s*=\s*['\"]([^'\"]+)['\"]", line)
            if m:
                root_name = m.group(1)
            if re.match(r"\s*include\b", line):
                paths += _QUOTED.findall(line)
                # the call continues while a parenthesis is open or the line ends with a comma
                depth = line.count("(") - line.count(")")
                while i + 1 < len(slines) and (depth > 0 or line.rstrip().endswith(",")):
                    i += 1
                    line = slines[i]
                    paths += _QUOTED.findall(line)
                    depth += line.count("(") - line.count(")")
            i += 1
    if not paths:
        return [Module(".", root_name)]
    names = sorted({":" + p.strip(":") for p in paths})
    ref = re.compile(r"""project\(\s*(?:path\s*[=:]\s*)?['"](:[^'"]+)['"]""")
    modules = []
    for name in names:
        rel = name.strip(":").replace(":", "/")
        deps: set[str] = set()
        for f in ("build.gradle", "build.gradle.kts"):
            bf = root / rel / f
            if bf.is_file():
                for line in _safe_lines(bf, problems, f"{rel}/{f}") or []:
                    deps.update(ref.findall(line))
        deps.discard(name)
        modules.append(Module(rel, name, sorted(d for d in deps if d in names), pattern=True))
    return sorted(modules, key=lambda m: m.path)


def _workspace_patterns(root: Path, data: dict) -> list[str]:
    ws = data.get("workspaces")
    if isinstance(ws, dict):
        ws = ws.get("packages")
    patterns = [w for w in ws if isinstance(w, str)] if isinstance(ws, list) else []
    pnpm = root / "pnpm-workspace.yaml"
    if pnpm.is_file():
        try:
            in_packages = False
            for line in _read_lines(pnpm):
                if re.match(r"^packages\s*:", line):
                    in_packages = True
                elif in_packages:
                    m = re.match(r"^\s*-\s*['\"]?([^'\"#]+?)['\"]?\s*(?:#.*)?$", line)
                    if m:
                        patterns.append(m.group(1))
                    elif line.strip() and not line.startswith((" ", "\t")):
                        in_packages = False
        except OSError:
            pass
    return patterns


def _npm_modules(root: Path, problems: list[str]) -> list[Module]:
    try:
        data = json.loads((root / "package.json").read_bytes().decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        problems.append(f"unreadable: package.json: {getattr(e, 'strerror', None) or e}")
        return []
    patterns = _workspace_patterns(root, data)
    dirs: list[str] = []
    for pat in patterns:
        if pat.startswith("!"):
            continue
        import posixpath

        clean = posixpath.normpath(pat.replace("\\", "/")) if pat.strip() else ""
        reason = None
        if not pat.strip():
            reason = "empty pattern"
        elif posixpath.isabs(clean) or re.match(r"^[A-Za-z]:", clean):
            reason = "absolute pattern"
        elif clean == ".." or clean.startswith("../"):
            reason = "pattern leaves the repo"
        if reason:
            problems.append(f"unreadable: package.json: workspace '{pat}': {reason}")
            continue
        try:
            hits = sorted(root.glob(clean))
        except (NotImplementedError, ValueError, OSError) as e:
            problems.append(f"unreadable: package.json: workspace '{pat}': {e}")
            continue
        for hit in hits:
            if hit.is_dir() and (hit / "package.json").is_file() and "node_modules" not in hit.parts:
                rel = hit.relative_to(root).as_posix()
                if rel not in dirs:
                    dirs.append(rel)
    if not dirs:
        return [Module(".", data.get("name") or root.name)]
    found: list[tuple[str, str, dict]] = []
    for rel in sorted(dirs):
        try:
            pj = json.loads((root / rel / "package.json").read_bytes().decode("utf-8-sig"))
            if not isinstance(pj, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            problems.append(f"unreadable: {rel}/package.json: {getattr(e, 'strerror', None) or e}")
            continue
        found.append((rel, pj.get("name") or rel, pj))
    names = {n for _r, n, _p in found}
    modules = []
    for rel, name, pj in found:
        deps: set[str] = set()
        for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            if isinstance(pj.get(key), dict):
                deps.update(pj[key])
        modules.append(Module(rel, name, sorted((deps & names) - {name})))
    return modules


def detect_modules(root: Path, problems: list[str]) -> list[Module]:
    modules: list[Module] = []
    if (root / "pom.xml").is_file():
        modules += _maven_modules(root, problems)
    if any((root / f).is_file() for f in ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts")):
        modules += _gradle_modules(root, problems)
    if (root / "package.json").is_file():
        modules += _npm_modules(root, problems)
    return modules


def dependents(modules: list[Module], target: str) -> list[tuple[str, list[str]]]:
    """Modules that depend on `target`, directly or through others, with the shortest chain.

    Each result is (name, chain) where chain runs from that module to the target.
    """
    reverse: dict[str, list[str]] = {}
    for m in modules:
        for d in m.depends_on:
            reverse.setdefault(d, []).append(m.name)
    chains: dict[str, list[str]] = {target: [target]}
    queue = [target]
    while queue:
        cur = queue.pop(0)
        for user in sorted(reverse.get(cur, [])):
            if user not in chains:
                chains[user] = [user] + chains[cur]
                queue.append(user)
    return sorted(((n, c) for n, c in chains.items() if n != target), key=lambda x: (len(x[1]), x[0]))
