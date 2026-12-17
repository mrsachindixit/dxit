"""dx affected: the test files to run first after a change."""

from __future__ import annotations

import argparse
import xml.etree.ElementTree as ET
from pathlib import Path

from ..common import DxError, find_root

DESCRIPTION = """The test files to run first after a change: tests named after a changed class or module
(convention) and test files that import it (import-resolved). Java and Python. With no file, the working tree's changes since HEAD. --coverage reads a
JaCoCo XML report and says which changed lines no test covered. Never runs a test or a build; not a proof that no
other test is needed."""
CAVEAT = "not a proof that no other test is needed"


def register(sub) -> None:
    p = sub.add_parser("affected", help="the test files to run first after a change", description=DESCRIPTION)
    p.add_argument("files", nargs="*", help="changed files (default: the working tree's changes since HEAD)")
    p.add_argument("--depth", type=int, default=1, help="dependents to follow (default 1)")
    p.add_argument("--coverage", metavar="JACOCO_XML", help="a JaCoCo XML report: which changed lines no test covered")
    p.set_defaults(func=run)


def _looks_like_test(rel: str) -> bool:
    name = Path(rel).name
    if name.endswith(".py"):
        return name.startswith("test_") or name.endswith("_test.py")
    return name.endswith(("Test.java", "Tests.java", "IT.java", "TestCase.java")) or (
        name.startswith("Test") and name.endswith(".java"))


def _test_files(root: Path) -> list[str]:
    out = []
    for folder in ("src/test", "test", "tests"):
        base = root / folder
        if base.is_dir():
            out.extend(p.relative_to(root).as_posix() for p in base.rglob("*.java") if _looks_like_test(p.name))
    return out


def _python_test_files(root: Path) -> list[str]:
    from ..pyindex import list_python_files

    return [p for p in list_python_files(root) if _looks_like_test(p)]


def _by_name(stem: str, tests: list[str]) -> list[str]:
    names = {f"{stem}Test.java", f"{stem}Tests.java", f"Test{stem}.java", f"{stem}IT.java", f"{stem}TestCase.java",
             f"test_{stem}.py", f"{stem}_test.py"}
    return [t for t in tests if Path(t).name in names]


def _jacoco_lines(report: Path) -> dict[str, tuple[set[int], set[int]]]:
    """{'<package>/<File>.java': (lines with instructions, lines covered)} from a JaCoCo XML report."""
    try:
        tree = ET.parse(report).getroot()
    except (ET.ParseError, OSError) as e:
        raise DxError(f"cannot read the JaCoCo report {report.name}: {type(e).__name__}") from None
    out: dict[str, tuple[set[int], set[int]]] = {}
    for package in tree.iter("package"):
        for source in package.iter("sourcefile"):
            key = f"{package.attrib.get('name', '')}/{source.attrib.get('name', '')}".lstrip("/")
            lines, covered = set(), set()
            for line in source.iter("line"):
                try:
                    nr = int(line.attrib["nr"])
                    ci, mi = int(line.attrib.get("ci", "0")), int(line.attrib.get("mi", "0"))
                except (KeyError, ValueError):
                    continue
                if ci or mi:
                    lines.add(nr)
                if ci:
                    covered.add(nr)
            out[key] = (lines, covered)
    return out


def _jacoco_key(rel: str) -> str:
    """`src/main/java/com/acme/Widget.java` -> `com/acme/Widget.java` (JaCoCo names files by package)."""
    parts = rel.split("/")
    for marker in ("java", "kotlin", "groovy"):
        if marker in parts:
            return "/".join(parts[len(parts) - parts[::-1].index(marker):])
    return rel


def _ranges_text(lines: list[int]) -> str:
    spans, start, prev = [], None, None
    for n in sorted(lines):
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            spans.append((start, prev))
            start = prev = n
    if start is not None:
        spans.append((start, prev))
    return ", ".join(f"L{a}" if a == b else f"L{a}-L{b}" for a, b in spans)


def run(args: argparse.Namespace) -> str:
    from ..worktree import changed_files, changed_ranges, head_files

    root = find_root(None)
    if args.depth < 1:
        raise DxError("--depth must be 1 or more")
    if args.files:
        head = head_files(root)
        changed = []
        for arg in args.files:
            path = Path(arg)
            path = (path if path.is_absolute() else Path.cwd() / path).resolve()
            try:
                rel = path.relative_to(root.resolve()).as_posix()
            except ValueError:
                raise DxError(f"not inside this repository: {arg}") from None
            if not path.is_file():
                raise DxError(f"file not found: {arg}")
            changed.append((rel, head.get(rel)))
    else:
        changed = changed_files(root)
    tests = _test_files(root)
    if any(rel.endswith(".py") for rel, _blob in changed):
        tests += _python_test_files(root)
    rows: dict[str, str] = {}
    notes: list[str] = []
    for rel, _blob in changed:
        if _looks_like_test(rel):
            rows.setdefault(rel, "changed")
        if rel.endswith(".py"):
            for t in _by_name(Path(rel).stem, tests):
                rows.setdefault(t, "convention")
            try:
                from ..pyindex import PyGraph, open_py_index

                with open_py_index(root) as index:
                    index.refresh()
                    graph = PyGraph(index)
                path = graph.find(rel)
                if path is not None:
                    for dep_path, _depth, _via in graph.dependents(path, args.depth):
                        if _looks_like_test(dep_path):
                            rows.setdefault(dep_path, "import-resolved")
            except DxError:
                raise
            except Exception as e:  # the convention rows still stand; say what is missing
                notes.append(f"note: dependents of {rel} unavailable ({type(e).__name__}); only names were matched")
            continue
        if not rel.endswith(".java"):
            continue
        for t in _by_name(Path(rel).stem, tests):
            rows.setdefault(t, "convention")
        try:
            from ..filedeps import DepGraph
            from ..symindex import open_index

            with open_index(root) as index:
                index.refresh()
                graph = DepGraph(index, root)
                fid = graph.find(rel)
                if fid is not None:
                    for dep in graph.dependents(fid, args.depth):
                        dep_path = graph.paths[dep.file_id]
                        if _looks_like_test(dep_path):
                            rows.setdefault(dep_path, "import-resolved")
        except DxError:
            raise
        except Exception as e:  # the convention rows still stand; say what is missing
            notes.append(f"note: dependents of {rel} unavailable ({type(e).__name__}); only names were matched")
    coverage: list[str] = []
    if args.coverage:
        report = _jacoco_lines(Path(args.coverage))
        for rel, blob in changed:
            if not rel.endswith(".java") or _looks_like_test(rel):
                continue
            entry = report.get(_jacoco_key(rel))
            if entry is None:
                coverage.append(f"coverage: {rel}: not in the report")
                continue
            lines, covered = entry
            touched = {n for start, count in changed_ranges(root, rel, blob)
                       for n in range(start, start + max(count, 1))}
            code = sorted(touched & lines)
            missed = sorted(set(code) - covered)
            if not code:
                coverage.append(f"coverage: {rel}: no changed line holds code the report measured")
            elif missed:
                coverage.append(f"coverage: {rel}: {len(code) - len(missed)} of {len(code)} changed code lines covered; "
                                f"not covered by any test: {_ranges_text(missed)}")
            else:
                coverage.append(f"coverage: {rel}: all {len(code)} changed code lines covered by some test")
    precision = "convention" if "convention" in rows.values() else "import-resolved"
    header = f"# affected  {len(changed)} changed file(s)  {len(rows)} test(s)  {precision}  fresh"
    body = [f"{path}  {how}" for path, how in sorted(rows.items())]
    return "\n".join([header, *body, *notes, *coverage, CAVEAT])
