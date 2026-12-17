"""dx digest: build or test output reduced to the failing tests, their messages, the repository's stack frames
and the counts. Reads standard input, a saved log (--file) or Surefire XML reports (--reports); never runs anything."""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from ..common import DxError

DESCRIPTION = """Reduce build or test output (Maven Surefire, Gradle, JUnit console, pytest) to the failing tests, the
first message of each, the stack frames that point into this repository (with the member they are in) and the
counts. Input: standard input (mvn -q test 2>&1 | dx digest), --file <saved log>, or --reports <folder or file>
(Surefire XML, or pytest --junitxml). Never runs a build or a test."""
NO_INPUT = ("# digest  no input  syntax  fresh\n"
            "note: pipe build or test output in (mvn -q test 2>&1 | dx digest), or pass --file <log> or --reports <folder>")

_NAME = r"[A-Za-z_$][\w$]*"
_FQN = rf"{_NAME}(?:\.{_NAME})*"
_SUREFIRE3 = re.compile(rf"^(?:\[ERROR\]\s+)?({_FQN})\.({_NAME})\s+--\s+Time elapsed.*<<<\s+(?:FAILURE|ERROR)!", re.M)
_SUREFIRE2 = re.compile(rf"^(?:\[ERROR\]\s+)?({_NAME})\(({_FQN})\)\s+Time elapsed.*<<<\s+(?:FAILURE|ERROR)!", re.M)
_GRADLE = re.compile(r"^(\S[^\n>]*?)\s>\s(.+?)\sFAILED\s*$", re.M)
_JUNIT_SOURCE = re.compile(rf"MethodSource \[className = '({_FQN})', methodName = '({_NAME})'")
_SECTION = re.compile(r"^(?:\[ERROR\]\s*)?(Failed tests|Tests in error|Failures|Errors)(?: \(\d+\))?:\s*$")
_SECTION_ITEM = re.compile(rf"^(?:JUnit [\w ]+:)?({_FQN})[.:#]({_NAME})(?:\(\))?(?::\d+)?(?:\s+.*)?$")
_SECTION_ITEM2 = re.compile(rf"^({_NAME})\(({_FQN})\)(?::.*)?$")
_EXCEPTION_NAME = re.compile(rf"^{_FQN}(?:Error|Exception)(?::|\s|$)")
_FRAME = re.compile(rf"(?:\bat\s+|^\s*)({_FQN})\.({_NAME}|<init>|<clinit>)\(({_NAME})\.java:(\d+)\)", re.M)
_MESSAGE = re.compile(r"^\s*(?:=>\s*)?((?:[\w.$]+(?:Error|Exception|Failure)\b|expected\b|Expected\b|AssertionError\b).*)$", re.M)
_MAVEN_COUNTS = re.compile(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)")
_GRADLE_COUNTS = re.compile(r"(\d+)\s+tests?\s+completed,\s*(\d+)\s+failed(?:,\s*(\d+)\s+skipped)?")
_JUNIT_COUNTS = re.compile(r"\[\s*(\d+)\s+tests (successful|failed|skipped|found)\s*\]")
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+\.py::\S+)(?: - (.*))?$", re.M)
_PYTEST_E = re.compile(r"^E {2,}(\S.*)$", re.M)
_PYTEST_COUNTS = re.compile(r"^=+ ((?:\d+ \w+(?:, )?)+) in [\d.]+s\b.*=+\s*$", re.M)
_PY_FRAME = re.compile(r'^\s*File "([^"\n]+\.py)", line (\d+)|^([^\s:"][^:\n]*?\.py):(\d+):(?=\s)', re.M)


def register(sub) -> None:
    p = sub.add_parser("digest", help="reduce build or test output to failures and repository frames",
                       description=DESCRIPTION)
    p.add_argument("--file", metavar="LOG", help="read a saved build or test log instead of standard input")
    p.add_argument("--reports", metavar="FOLDER",
                   help="read Surefire XML reports in FOLDER (or its target/surefire-reports), or one JUnit XML file")
    p.set_defaults(func=run)


def _stdin_text() -> str:
    stream = sys.stdin
    if stream is None or (hasattr(stream, "isatty") and stream.isatty()):
        return ""
    data = getattr(stream, "buffer", stream).read()
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)


def _reports(folder: Path) -> tuple[list[str], list[str], str | None, str]:
    """(failing tests, messages, counts, text of the failures' stack traces) from Surefire XML reports."""
    base = folder / "target" / "surefire-reports"
    if not base.is_dir():
        base = folder
    if base.is_file():  # one JUnit XML file, e.g. from pytest --junitxml
        files = [base]
    elif base.is_dir():
        files = sorted(base.glob("TEST-*.xml")) or sorted(base.glob("*.xml"))
    else:
        raise DxError(f"not a folder: {folder}")
    tests, messages, traces = [], [], []
    run = failures = errors = skipped = 0
    found = False
    for path in files:
        try:
            tree = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            continue
        suites = [tree] if tree.tag == "testsuite" else list(tree.iter("testsuite"))
        for suite in suites:
            found = True
            run += int(suite.attrib.get("tests", 0) or 0)
            failures += int(suite.attrib.get("failures", 0) or 0)
            errors += int(suite.attrib.get("errors", 0) or 0)
            skipped += int(suite.attrib.get("skipped", 0) or 0)
            for case in suite.iter("testcase"):
                problem = case.find("failure")
                if problem is None:
                    problem = case.find("error")
                if problem is None:
                    continue
                name = f"{case.attrib.get('classname', '')}.{case.attrib.get('name', '')}".strip(".")
                tests.append(name)
                message = (problem.attrib.get("message") or (problem.text or "").strip().split("\n")[0]).strip()
                if message:
                    messages.append(f"{name}: {message}")
                traces.append(problem.text or "")
    if not found:
        raise DxError(f"no Surefire XML report in {base.name}")
    counts = f"Tests run: {run}, Failures: {failures}, Errors: {errors}, Skipped: {skipped}"
    return tests, messages, counts, "\n".join(traces)


def failing_tests(text: str) -> list[str]:
    found: list[str] = []
    for cls, method in _SUREFIRE3.findall(text):
        found.append(f"{cls}.{method}")
    for method, cls in _SUREFIRE2.findall(text):
        found.append(f"{cls}.{method}")
    for suite, test in _GRADLE.findall(text):
        found.append(f"{suite.strip()}.{test.strip().removesuffix('()')}")
    for cls, method in _JUNIT_SOURCE.findall(text):
        found.append(f"{cls}.{method}")
    for test, _message in _PYTEST_FAILED.findall(text):
        if test not in found:
            found.append(test)
    in_section = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[ERROR]"):
            stripped = stripped[len("[ERROR]"):].strip()
        if _SECTION.match(stripped):
            in_section = True
            continue
        if not in_section or not stripped:
            continue
        if stripped.startswith(("Tests run:", "Results", "[INFO]", "BUILD")):
            in_section = False
            continue
        if stripped.startswith("at ") or _EXCEPTION_NAME.match(stripped):
            continue  # a stack line or an exception's name is not a test
        item = _SECTION_ITEM.match(stripped) or _SECTION_ITEM2.match(stripped)
        if item:
            cls, method = (item.group(1), item.group(2)) if item.re is _SECTION_ITEM else (item.group(2), item.group(1))
            found.append(f"{cls}.{method}")
    out: list[str] = []
    for name in found:  # one test written with and without its package counts once, as the longer name
        same = next((o for o in out if o == name or o.endswith("." + name) or name.endswith("." + o)), None)
        if same is None:
            out.append(name)
        elif len(name) > len(same):
            out[out.index(same)] = name
    return out


def _messages(text: str) -> list[str]:
    out: list[str] = []
    for m in [*_PYTEST_E.findall(text), *_MESSAGE.findall(text)]:
        line = m.strip()[:200]
        if line not in out:
            out.append(line)
    return out[:5]


def _counts(text: str) -> str | None:
    maven = _MAVEN_COUNTS.findall(text)
    if maven:
        run, failures, errors, skipped = maven[-1]  # the last line is the summary
        return f"Tests run: {run}, Failures: {failures}, Errors: {errors}, Skipped: {skipped}"
    gradle = _GRADLE_COUNTS.findall(text)
    if gradle:
        run, failed, skipped = gradle[-1]
        return f"Tests run: {run}, Failures: {failed}" + (f", Skipped: {skipped}" if skipped else "")
    junit = dict((kind, n) for n, kind in _JUNIT_COUNTS.findall(text))
    if junit:
        return ", ".join(f"{k}: {junit[k]}" for k in ("found", "successful", "failed", "skipped") if k in junit)
    pytest = _PYTEST_COUNTS.findall(text)
    if pytest:
        return pytest[-1].strip()
    return None


def _repository_frames(text: str, root: Path | None) -> list[str]:
    if root is None:
        return []
    from ..java_outline import parse_java

    files: dict[str, list[Path]] = {}
    rows: list[str] = []
    outlines: dict[Path, object] = {}
    for cls, _method, file_stem, line in _FRAME.findall(text):
        package = cls.split("$")[0].rsplit(".", 1)[0] if "." in cls else ""
        suffix = (package.replace(".", "/") + "/" if package else "") + f"{file_stem}.java"
        if file_stem not in files:
            files[file_stem] = [p for p in root.rglob(f"{file_stem}.java")
                                if not any(part in (".git", ".dixit", "target", "build") for part in p.parts)]
        matches = [p for p in files[file_stem] if p.as_posix().endswith("/" + suffix)]
        if not matches:
            continue
        path = matches[0]
        if path not in outlines:
            try:
                outlines[path] = parse_java(path.read_bytes())
            except OSError:
                continue
        n = int(line)
        inside = [m for m in outlines[path].members if m.start_line <= n <= m.end_line]
        member = max(inside, key=lambda m: m.depth).signature if inside else "-"
        row = f"{path.relative_to(root).as_posix()}:{n}  in {member}"
        if row not in rows:
            rows.append(row)
    rows.extend(r for r in _python_frames(text, root) if r not in rows)
    return rows


def _python_frames(text: str, root: Path) -> list[str]:
    """`<rel>.py:<line>  in <member>` for traceback lines (File "x.py", line N / x.py:N:) inside the repository."""
    from ..python_outline import parse_python

    rows: list[str] = []
    outlines: dict[Path, object] = {}
    base = root.resolve()
    for quoted, quoted_line, bare, bare_line in _PY_FRAME.findall(text):
        name, line = (quoted, quoted_line) if quoted else (bare, bare_line)
        candidate = Path(name)
        try:
            path = (candidate if candidate.is_absolute() else base / candidate).resolve()
            rel = path.relative_to(base).as_posix()
        except (OSError, ValueError):
            continue  # outside the repository: the standard library, site-packages
        if any(part in (".git", ".dixit", ".venv", "venv", "site-packages") for part in Path(rel).parts):
            continue
        if path not in outlines:
            try:
                outlines[path] = parse_python(path.read_bytes())
            except OSError:
                continue
        n = int(line)
        inside = [m for m in outlines[path].members if m.start_line <= n <= m.end_line]
        member = max(inside, key=lambda m: m.depth).signature if inside else "-"
        row = f"{rel}:{n}  in {member}"
        if row not in rows:
            rows.append(row)
    return rows


def digest_text(text: str, root: Path | None = None) -> str | None:
    """The digest of build or test output `text`, as `run` prints it; None when nothing is recognized."""
    tests, counts = failing_tests(text), _counts(text)
    messages, frames = _messages(text), _repository_frames(text, root)
    if not tests and not counts and not frames:
        return None
    header = (f"# digest  {len(tests)} failing test(s)  {len(frames)} repository frame(s)  syntax  fresh")
    rows = [header, *(f"test: {t}" for t in tests), *(f"message: {m}" for m in messages),
            *(f"frame: {f}" for f in frames)]
    if counts:
        rows.append(f"counts: {counts}")
    return "\n".join(rows)


BUILD_LOG_KEEP = 20


def _prune_build_logs(folder: Path) -> None:
    """Keep the newest BUILD_LOG_KEEP ``build-*.log`` files under ``.dixit/out/``. Never raises."""
    try:
        logs = sorted(folder.glob("build-*.log"), key=lambda p: p.stat().st_mtime)
        for old in logs[:-BUILD_LOG_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _saved_log_note(file_arg: str, root: Path | None) -> str | None:
    """When reading a saved ``.dixit/out/`` build log, prune older logs and return a pointer line."""
    try:
        p = Path(file_arg).resolve()
        out_dir = (root / ".dixit" / "out").resolve() if root is not None else None
        if out_dir is not None and p.parent == out_dir:
            _prune_build_logs(out_dir)
            return f"full log: .dixit/out/{p.name}"
        if p.parent.name == "out" and p.parent.parent.name == ".dixit":
            _prune_build_logs(p.parent)
            return f"full log: .dixit/out/{p.name}"
    except OSError:
        return None
    return None


def run(args: argparse.Namespace) -> str:
    from ..common import find_root

    try:
        root = find_root(None)
    except DxError:
        root = None
    if args.reports:
        tests, messages, counts, traces = _reports(Path(args.reports))
        frames = _repository_frames(traces, root)
        header = (f"# digest  {len(tests)} failing test(s)  {len(frames)} repository frame(s)  syntax  fresh")
        rows = [header, *(f"test: {t}" for t in tests), *(f"message: {m}" for m in messages),
                *(f"frame: {f}" for f in frames)]
        if counts:
            rows.append(f"counts: {counts}")
        return "\n".join(rows)
    log_note: str | None = None
    if args.file:
        try:
            text = Path(args.file).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise DxError(f"cannot read {args.file}: {e.strerror or e}") from None
        log_note = _saved_log_note(args.file, root)
    else:
        text = _stdin_text()
    if not text.strip():
        return NO_INPUT if not log_note else f"{NO_INPUT}\n{log_note}"
    out = digest_text(text, root)
    if out is None:
        tail = text.replace("\r", "").rstrip("\n").split("\n")[-40:]
        lines = ["# digest  unrecognized output  syntax  fresh", *tail,
                 "note: no Maven, Gradle, JUnit or pytest test output recognized; the last 40 lines are shown"]
        if log_note:
            lines.append(log_note)
        return "\n".join(lines)
    return f"{out}\n{log_note}" if log_note else out
