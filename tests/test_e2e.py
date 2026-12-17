"""End to end: run the installed `dx` once per command on a small git repository.

Each test checks the exit code, that the first line is a `#` header with the expected precision
word and origin, and one fact from the body. These tests start processes and are marked slow.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow

COMMANDS = [
    "outline", "slice", "at", "where", "def", "refs", "index", "deps", "dependents", "callers",
    "implementers", "commands", "modules", "history", "hotspots", "export", "import", "repos",
    "link", "mcp", "hooks", "setup", "digest", "affected", "changed", "stats", "map", "insights",
    "impact", "brief",
]

MODEL = "src/main/java/com/acme/model"
APP = "src/main/java/com/acme/app"

FILES = {
    "pom.xml": """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.acme</groupId>
  <artifactId>demo</artifactId>
  <version>1.0</version>
</project>
""",
    ".gitignore": "target/\n.dixit/\n",
    f"{MODEL}/Shape.java": """\
package com.acme.model;

public interface Shape {
    double area();

    default String describe() {
        return "shape";
    }
}
""",
    f"{MODEL}/Circle.java": """\
package com.acme.model;

public class Circle implements Shape {
    private final double r;

    public Circle(double r) {
        this.r = r;
    }

    @Override
    public double area() {
        return Math.PI * r * r;
    }
}
""",
    f"{MODEL}/Square.java": """\
package com.acme.model;

public class Square implements Shape {
    private final double side;

    public Square(double side) {
        this.side = side;
    }

    @Override
    public double area() {
        return side * side;
    }
}
""",
    f"{APP}/Report.java": """\
package com.acme.app;

import com.acme.model.Circle;
import com.acme.model.Shape;
import java.util.List;

public class Report {
    public double total(List<Shape> shapes) {
        double sum = 0;
        for (Shape s : shapes) {
            sum += s.area();
        }
        return sum;
    }

    public static void main(String[] args) {
        System.out.println(new Report().total(List.of(new Circle(1))));
    }
}
""",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false", *args],
        cwd=repo, check=True, capture_output=True,
    )


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    """Four Java files in two packages and a pom.xml, two commits, the classes compiled when a JDK exists."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path_factory.mktemp("e2e") / "demo"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "one")
    for name in (f"{MODEL}/Shape.java", f"{APP}/Report.java"):
        with open(root / name, "a", encoding="utf-8", newline="\n") as f:
            f.write("// touched\n")
    _git(root, "commit", "-q", "-a", "-m", "two")
    if shutil.which("javac"):
        classes = root / "target" / "classes"
        classes.mkdir(parents=True)
        sources = sorted(str(p) for p in root.rglob("*.java"))
        subprocess.run(["javac", "-d", str(classes), *sources], check=True, capture_output=True)
    return root


def _dx_command() -> list[str]:
    scripts = Path(sys.executable).parent
    for name in ("dx.exe", "dx"):
        if (scripts / name).is_file():
            return [str(scripts / name)]
    return [sys.executable, "-c", "import sys; from dxit.cli import main; sys.exit(main())"]


def run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([*_dx_command(), *args], cwd=repo, capture_output=True, text=True,
                          encoding="utf-8", env=env, timeout=300)


def header_of(out: str, precision: str) -> str:
    first = out.splitlines()[0]
    pattern = rf"^# .+  {re.escape(precision)}  (fresh|cached|built(  \d+\.\d\d s)?|refreshed \d+)$"  # `dx index` prints a bare `built`
    assert re.match(pattern, first), first
    return first


def need_jdk(result: subprocess.CompletedProcess) -> None:
    if result.returncode != 0 and ("javap" in result.stderr or "compiled classes" in result.stderr):
        pytest.skip("no JDK (javap) found")


def test_help_lists_every_command(repo):
    r = run(repo, "--help")
    assert r.returncode == 0
    listed = re.findall(r"^    ([a-z][a-z-]*)\s", r.stdout, flags=re.M)
    assert sorted(listed) == sorted(COMMANDS)
    assert len(listed) == 30


# (arguments, precision, one line or fragment that must appear in the output)
ONE_RUN = [
    (["outline", f"{MODEL}/Shape.java"], "syntax", "  double area()  L4"),
    (["slice", f"{APP}/Report.java", "total"], "syntax", "return sum;"),
    (["at", f"{APP}/Report.java:9"], "syntax", "  public double total(List<Shape> shapes)  L8-L14"),
    (["where", f"{APP}/Report.java", "main"], "syntax", "public static void main(String[] args)  L16-L18"),
    (["index"], "syntax", "14 definitions"),
    (["def", "Circle"], "syntax", f"{MODEL}/Circle.java  -  public class Circle implements Shape  L3-L14"),
    (["refs", "Shape"], "name-match", f"{APP}/Report.java:10  in total"),
    (["deps", f"{APP}/Report.java"], "import-resolved", f"{MODEL}/Circle.java  Circle"),
    (["dependents", f"{MODEL}/Shape.java", "--depth", "2"], "import-resolved", f"{APP}/Report.java  Shape"),
    (["commands"], "detected", "  test  mvn -q test"),
    (["modules"], "detected", "demo  depends on: -"),
    (["history", f"{MODEL}/Shape.java"], "git", f"  2  100%  {APP}/Report.java"),
    (["hotspots"], "git", f"2  {APP}/Report.java"),
    (["insights", "history", f"{MODEL}/Shape.java"], "git", f"  2  100%  {APP}/Report.java"),
]


@pytest.mark.parametrize("args, precision, fact", ONE_RUN, ids=[a[0] for a, _, _ in ONE_RUN])
def test_command_runs_with_header_and_one_fact(repo, args, precision, fact):
    r = run(repo, *args)
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, precision)
    assert fact in r.stdout, r.stdout
    assert "\r" not in r.stdout


def test_implementers_from_compiled_classes(repo):
    if not (repo / "target" / "classes").is_dir():
        pytest.skip("no javac found, so the fixture is not compiled")
    r = run(repo, "implementers", "Shape")
    need_jdk(r)
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, "exact")
    assert "com.acme.model.Circle" in r.stdout.splitlines()


def test_callers_from_compiled_classes(repo):
    if not (repo / "target" / "classes").is_dir():
        pytest.skip("no javac found, so the fixture is not compiled")
    r = run(repo, "callers", "Shape.area")
    need_jdk(r)
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, "exact")
    assert any(line.startswith("com.acme.app.Report.total(List)  1 call(s)") for line in r.stdout.splitlines())


def test_impact_brief_and_insights_review(repo):
    expected_precision = "exact" if (repo / "target" / "classes").is_dir() else "import-resolved"
    for argv in (["impact", "--base", "HEAD~1"], ["brief", "--base", "HEAD~1"]):
        r = run(repo, *argv)
        assert (r.returncode, r.stderr) == (0, "")
        header_of(r.stdout, expected_precision)
        assert f"{MODEL}/Shape.java" in r.stdout
        if expected_precision == "exact":
            assert "com.acme.model.Circle implements com.acme.model.Shape" in r.stdout
    r = run(repo, "insights", "review", "--base", "HEAD~1")
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, expected_precision)
    assert "touched files (2):" in r.stdout


def test_export_import_and_repos(repo):
    r = run(repo, "export")
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, "syntax")
    assert "wrote .dixit/export/dixit-metadata.json" in r.stdout
    r = run(repo, "import", ".dixit/export/dixit-metadata.json", "--as", "demo-copy")
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, "syntax")
    assert "demo-copy" in r.stdout
    r = run(repo, "repos")
    assert (r.returncode, r.stderr) == (0, "")
    header_of(r.stdout, "import-resolved")
    assert any(line.startswith("demo-copy  @") and "14 definitions" in line for line in r.stdout.splitlines())


def test_a_user_error_is_one_line_and_exit_code_1(repo):
    r = run(repo, "outline", "Missing.java")
    assert r.returncode == 1
    assert r.stdout == ""
    assert r.stderr == "dx: file not found: Missing.java\n"


# --- the same commands from a subfolder, and outside any repository ----------------------

SUB = "src/main/java/com/acme"  # the runs below start here; file and path arguments are relative to it

# (arguments, precision, a fragment of the header, one line or fragment of the body)
FROM_SUBFOLDER = [
    (["outline", "model/Shape.java"], "syntax", f"# {MODEL}/Shape.java  ", "  double area()  L4"),
    (["slice", "app/Report.java", "total"], "syntax", f"# {APP}/Report.java  ", "return sum;"),
    (["at", "app/Report.java:9"], "syntax", f"# {APP}/Report.java  line 9", "  public double total(List<Shape> shapes)  L8-L14"),
    (["where", "app/Report.java", "main"], "syntax", f"# {APP}/Report.java  main", "public static void main(String[] args)  L16-L18"),
    (["index"], "syntax", "# demo  index  ", "14 definitions"),
    (["def", "Circle", "--in", "model"], "syntax", f" under {MODEL}  ",
     f"{MODEL}/Circle.java  -  public class Circle implements Shape  L3-L14"),
    (["refs", "Shape", "--in", "app"], "name-match", f" under {APP}  ", f"{APP}/Report.java:10  in total"),
    (["deps", "app/Report.java"], "import-resolved", f"# {APP}/Report.java  deps", f"{MODEL}/Circle.java  Circle"),
    (["dependents", "model/Shape.java", "--depth", "2"], "import-resolved", f"# {MODEL}/Shape.java  dependents",
     f"{APP}/Report.java  Shape"),
    (["commands"], "detected", "# demo  commands  ", "  test  mvn -q test"),
    (["modules"], "detected", "# demo  modules  ", "demo  depends on: -"),
    (["history", "model/Shape.java"], "git", f"# {MODEL}/Shape.java  history  2 commits", f"  2  100%  {APP}/Report.java"),
    (["hotspots", "app"], "git", f"# demo  hotspots  top 1 of 1 file under {APP}  ", f"2  {APP}/Report.java"),
]


@pytest.mark.parametrize("args, precision, header, fact", FROM_SUBFOLDER, ids=[a[0] for a, *_ in FROM_SUBFOLDER])
def test_command_from_a_subfolder(repo, args, precision, header, fact):
    r = run(repo / SUB, *args)
    assert (r.returncode, r.stderr) == (0, "")
    assert header in header_of(r.stdout, precision)
    assert fact in r.stdout, r.stdout
    assert not (repo / SUB / ".dixit").exists()  # the caches stay at the root


def test_bytecode_and_sharing_commands_from_a_subfolder(repo):
    sub = repo / SUB
    if (repo / "target" / "classes").is_dir():
        r = run(sub, "implementers", "Shape")
        need_jdk(r)
        assert (r.returncode, r.stderr) == (0, "")
        header_of(r.stdout, "exact")
        assert "com.acme.model.Circle" in r.stdout.splitlines()
        r = run(sub, "callers", "Shape.area")
        assert (r.returncode, r.stderr) == (0, "")
        assert any(line.startswith("com.acme.app.Report.total(List)  1 call(s)") for line in r.stdout.splitlines())
    r = run(sub, "export")
    assert (r.returncode, r.stderr) == (0, "")
    assert header_of(r.stdout, "syntax").startswith("# demo  export  14 definitions  ")
    assert "wrote .dixit/export/dixit-metadata.json" in r.stdout
    r = run(sub, "import", "../../../../../.dixit/export/dixit-metadata.json", "--as", "demo-sub")
    assert (r.returncode, r.stderr) == (0, "")
    assert header_of(r.stdout, "syntax").startswith("# demo  import demo-sub  14 definitions  ")
    r = run(sub, "repos")
    assert (r.returncode, r.stderr) == (0, "")
    assert header_of(r.stdout, "import-resolved").startswith("# demo  repos  ")
    assert any(line.startswith("demo-sub  @") for line in r.stdout.splitlines())
    assert not (sub / ".dixit").exists()


@pytest.fixture(scope="module")
def outside(tmp_path_factory) -> Path:
    """A folder with one Java file and nothing that marks a repository, here or above."""
    folder = tmp_path_factory.mktemp("outside")
    (folder / "Report.java").write_text(FILES[f"{APP}/Report.java"], encoding="utf-8", newline="\n")
    return folder


REPOSITORY_SCOPED = [
    ["def", "Circle"], ["refs", "Shape"], ["index"], ["export"], ["import", "--list"], ["repos"],
    ["callers", "Shape.area"], ["implementers", "Shape"], ["deps", "Report.java"], ["dependents", "Report.java"],
    ["commands"], ["modules"], ["history", "Report.java"], ["hotspots"],
]


@pytest.mark.parametrize("args", REPOSITORY_SCOPED, ids=[a[0] for a in REPOSITORY_SCOPED])
def test_repository_command_outside_any_repository_is_an_error(outside, args):
    r = run(outside, *args)
    assert (r.returncode, r.stdout) == (1, "")
    advice = "run it from a project folder" + (" or pass the folder" if args[0] in ("index", "commands", "modules") else "")
    assert r.stderr == (f"dx: not inside a repository (no .git and no build file above {outside.resolve().as_posix()}); "
                        f"{advice}\n")
    assert not (outside / ".dixit").exists()


def test_file_commands_outside_any_repository_answer_without_a_cache(outside):
    r = run(outside, "outline", "Report.java")
    assert (r.returncode, r.stderr) == (0, "")
    assert header_of(r.stdout, "syntax").startswith("# Report.java  ")
    assert not (outside / ".dixit").exists()
