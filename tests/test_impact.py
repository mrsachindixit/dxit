"""Tests for dx impact and dx brief (fast unit + slow real-git/bytecode integration)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dxit import githistory
from dxit.cli import main
from dxit.impact import (
    analyze_impact,
    detect_signature_changes,
    format_impact,
    public_signatures_of,
    strong_coupling_missing,
)


def _dx(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=repo, check=True, capture_output=True,
    )


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------- fast unit tests


def test_detect_signature_changes_java_and_python():
    old_java = b"""\
package p;
public class Calc {
    public int add(int a, int b) { return a + b; }
    private int secret(int x) { return x; }
    public void gone() {}
}
"""
    new_java = b"""\
package p;
public class Calc {
    public long add(int a, int b, int c) { return a + b + c; }
    private long secret(long x) { return x; }
}
"""
    changes = detect_signature_changes("src/Calc.java", old_java, new_java)
    by_name = {(c.name, c.change): c for c in changes}
    assert ("add", "modified") in by_name
    assert ("gone", "removed") in by_name
    assert all(c.name != "secret" for c in changes)  # private member ignored

    old_py = b"def run(x: int) -> int:\n    return x\n\ndef _helper(a):\n    return a\n"
    new_py = b"def run(x: int, y: int) -> int:\n    return x + y\n\ndef _helper(a, b):\n    return a + b\n"
    py_changes = detect_signature_changes("pkg/mod.py", old_py, new_py)
    assert [(c.name, c.change) for c in py_changes] == [("run", "modified")]


def test_strong_coupling_missing_filters_threshold_and_marks_hidden(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("a.py", "b.py", "c.py", "d.py"):
        _write(root, name, "x = 1\n")

    # a.py changed 5 times: 4x with b.py (80%), 2x with c.py (40% -> below 60%), 4x with d.py (80%, already in diff)
    history = [
        ("Al", "2026-01-01T00:00:00+00:00", ["a.py", "b.py", "d.py"]),
        ("Al", "2026-01-02T00:00:00+00:00", ["a.py", "b.py", "d.py"]),
        ("Al", "2026-01-03T00:00:00+00:00", ["a.py", "b.py", "c.py", "d.py"]),
        ("Al", "2026-01-04T00:00:00+00:00", ["a.py", "b.py", "c.py", "d.py"]),
        ("Al", "2026-01-05T00:00:00+00:00", ["a.py"]),
    ]
    rows = strong_coupling_missing(root, ["a.py", "d.py"], history=history, known_edges=set())
    assert len(rows) == 1
    assert rows[0]["partner"] == "b.py"
    assert rows[0]["degree"] == 1.0  # strongest link (d.py 4/4) wins per missing partner
    assert rows[0]["hidden"] is True

    rows_single = strong_coupling_missing(root, ["a.py"], history=history, known_edges=set())
    assert {r["partner"]: r["degree"] for r in rows_single} == {"b.py": 0.8, "d.py": 0.8}

    # When an import edge is known between b.py and a.py, hidden becomes False.
    rows_known = strong_coupling_missing(root, ["a.py", "d.py"], history=history, known_edges={("b.py", "a.py")})
    assert rows_known[0]["hidden"] is False


def test_impact_and_brief_cli_fast_python_repo(tmp_path, monkeypatch, capsys):
    root = tmp_path / "pyrepo"
    (root / ".git").mkdir(parents=True)
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/core.py", "def compute(a: int, b: int) -> int:\n    return a + b\n")
    _write(root, "pkg/app.py", "from pkg.core import compute\n\ndef main():\n    return compute(1, 2)\n")
    _write(root, "tests/test_core.py", "from pkg.core import compute\n\ndef test_ok():\n    assert compute(1, 2) == 3\n")
    _write(root, "pkg/docs.md", "notes\n")

    # Stub git history so coupling (>=60%) and working tree work without spawning git.
    log = "".join(
        f"\x01Al\x002026-01-0{i}T00:00:00+00:00\x02\x00\npkg/core.py\x00pkg/docs.md\x00"
        for i in range(1, 5)
    )
    monkeypatch.setattr(
        githistory,
        "git",
        lambda r, *a: (0, "true\n.git\n" + "a" * 40 + "\n") if a[0] == "rev-parse" else (0, log),
    )
    monkeypatch.chdir(root)

    code, out, err = _dx(capsys, "impact", "pkg/core.py")
    assert (code, err) == (0, "")
    assert out.startswith("# pyrepo  impact  1 file(s)  1 file(s)  import-resolved  fresh\n")
    assert "pkg/app.py" in out
    assert "pkg/docs.md  (100%, 4/4 commits with pkg/core.py, hidden)" in out
    assert "tests/test_core.py" in out

    code, out_brief, err = _dx(capsys, "brief", "pkg/core.py")
    assert (code, err) == (0, "")
    assert out_brief.startswith("# pyrepo  brief  1 file(s)  1 file(s)  import-resolved  fresh\n")
    assert "pkg/app.py" in out_brief

    code, out_json, err = _dx(capsys, "impact", "pkg/core.py", "--json")
    assert (code, err) == (0, "")
    data = json.loads(out_json)
    assert data["files"] == ["pkg/core.py"]
    assert any(d["path"] == "pkg/app.py" for d in data["dependents"])
    assert any(c["partner"] == "pkg/docs.md" for c in data["missing_coupling"])
    assert any(t["path"] == "tests/test_core.py" for t in data["affected_tests"])


def test_impact_symbol_query_and_errors(tmp_path, monkeypatch, capsys):
    root = tmp_path / "pyrepo"
    (root / ".git").mkdir(parents=True)
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/calc.py", "class Calc:\n    def area(self, x):\n        return x * x\n")
    _write(root, "pkg/use.py", "from pkg.calc import Calc\n\ndef go():\n    return Calc().area(2)\n")
    monkeypatch.setattr(githistory, "git", lambda r, *a: (1, ""))
    monkeypatch.chdir(root)

    code, out, err = _dx(capsys, "impact", "Calc.area")
    assert (code, err) == (0, "")
    assert "pkg/calc.py" in out
    assert "pkg/use.py" in out

    code, out, err = _dx(capsys, "impact", "NoSuchSymbolAnywhere")
    assert code == 1 and out == ""
    assert err.startswith("dx: no file or symbol found")

    code, out, err = _dx(capsys, "impact", "--depth", "9")
    assert code == 1 and out == ""
    assert "--depth must be between 1 and 5" in err


def test_impact_brief_trims_long_lists():
    report = {
        "repository": "demo",
        "scope": "working tree",
        "precision": "import-resolved",
        "origin": "fresh",
        "files": [f"f{i}.py" for i in range(15)],
        "signature_changes": [],
        "callers": [],
        "implementers": [],
        "dependents": [{"path": f"dep{i}.py", "depth": 1, "via": "f0.py"} for i in range(15)],
        "cross_repo_dependents": [],
        "version_skew": [],
        "missing_coupling": [],
        "affected_tests": [],
        "notes": [],
    }
    brief = format_impact(report, command="brief", brief=True)
    full = format_impact(report, command="impact", brief=False)
    assert "+5 more dependent(s)" in brief
    assert "+5 more dependent(s)" not in full


def test_public_signatures_of_ignores_unsupported_extension():
    assert public_signatures_of("README.md", b"# hello\n") == {}


def test_detect_signature_changes_reports_deleted_file_signatures():
    old_py = b"def public_api(x: int) -> int:\n    return x\n\ndef _priv():\n    pass\n"
    changes = detect_signature_changes("pkg/gone.py", old_py, None)
    assert [(c.name, c.change) for c in changes] == [("public_api", "removed")]


# --------------------------------------------------------------------------- slow real-git & bytecode tests


@pytest.mark.slow
def test_impact_real_git_working_tree_base_and_exact_bytecode(tmp_path, monkeypatch, capsys):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path / "jrepo"
    _write(root, "pom.xml", "<project><groupId>com.acme</groupId><artifactId>jrepo</artifactId><version>1.0</version></project>\n")
    _write(root, ".gitignore", "target/\n.dixit/\n")
    _write(root, "src/main/java/com/acme/Shape.java", "package com.acme;\npublic interface Shape {\n    double area();\n}\n")
    _write(root, "src/main/java/com/acme/Circle.java",
           "package com.acme;\npublic class Circle implements Shape {\n    public double area() { return 1.0; }\n}\n")
    _write(root, "src/main/java/com/acme/Report.java",
           "package com.acme;\npublic class Report {\n    public double run(Shape s) { return s.area(); }\n}\n")
    _write(root, "src/test/java/com/acme/ShapeTest.java",
           "package com.acme;\npublic class ShapeTest {\n    public void t() { new Circle().area(); }\n}\n")
    _write(root, "docs/shapes.md", "v0\n")

    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "c1")
    for i in range(2, 5):
        _write(root, "src/main/java/com/acme/Shape.java",
               f"package com.acme;\n// rev {i}\npublic interface Shape {{\n    double area();\n}}\n")
        _write(root, "docs/shapes.md", f"v{i}\n")
        _git(root, "commit", "-q", "-a", "-m", f"c{i}")

    has_javac = shutil.which("javac") is not None
    if has_javac:
        classes = root / "target" / "classes"
        classes.mkdir(parents=True)
        sources = sorted(str(p) for p in (root / "src" / "main").rglob("*.java"))
        subprocess.run(["javac", "-d", str(classes), *sources], check=True, capture_output=True)

    # Change public signature of Shape.area() in working tree without touching docs/shapes.md.
    _write(root, "src/main/java/com/acme/Shape.java",
           "package com.acme;\n// rev 5\npublic interface Shape {\n    double area(int scale);\n}\n")

    monkeypatch.chdir(root)
    code, out, err = _dx(capsys, "impact")
    assert (code, err) == (0, "")
    assert "changed public signatures (1):" in out
    assert "[modified]" in out and "Shape.area" in out
    assert "src/main/java/com/acme/Report.java" in out
    assert "docs/shapes.md" in out and "hidden" in out
    assert "src/test/java/com/acme/ShapeTest.java" in out
    if has_javac:
        assert "com.acme.Report.run(Shape) -> com.acme.Shape.area()" in out
        assert "com.acme.Circle implements com.acme.Shape" in out

    # Also test --base HEAD~1 (which changed Shape.java and docs/shapes.md without signature break).
    data = analyze_impact(root, base="HEAD~1")
    assert set(data["files"]) == {"src/main/java/com/acme/Shape.java", "docs/shapes.md"}
    assert data["signature_changes"] == []


def test_version_skew_exception_adds_note(tmp_path, monkeypatch):
    from dxit import impact as imp

    monkeypatch.setattr("dxit.links.read_links", lambda _root: [{"name": "dep", "path": str(tmp_path)}])
    monkeypatch.setattr("dxit.imported.load_imported_checked", lambda _root: ([], []))
    monkeypatch.setattr("dxit.symindex.open_index", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("net boom")))
    monkeypatch.setattr("dxit.insights.multi._discovery", lambda _root: (_ for _ in ()).throw(ValueError("skew boom")))

    deps, skew, notes = imp._cross_repo_dependents_and_skew(tmp_path, ["A.java"], 1)
    assert deps == [] and skew == []
    assert any("cross-repo dependents unavailable (RuntimeError)" in n for n in notes)
    assert any("version skew check unavailable (ValueError)" in n for n in notes)
