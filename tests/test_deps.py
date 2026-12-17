import json
import re
import shutil
from pathlib import Path

import pytest

from dxit.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "deps"
APP = "src/com/a/App.java"
HELPER = "src/com/a/Helper.java"
B_SHAPE = "src/com/b/Shape.java"
TOOL = "src/com/b/Tool.java"
METER = "src/com/b/Meter.java"
C_SHAPE = "src/com/c/Shape.java"
PALETTE = "src/com/c/Palette.java"
ERROR = "src/com/c/Error.java"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """The fixture files in a folder with an empty .git (git fails there, so the walk is used)."""
    root = tmp_path / "repo"
    shutil.copytree(FIXTURE, root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


def dx(capsys, *argv):
    """(code, out, err); a build time such as `built  1.23 s` is shown as `built  <s>`."""
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"built  \d+\.\d\d s", "built  <s>", cap.out), cap.err


def test_built_index_shows_build_seconds_like_dx_def(repo, capsys):
    main(["deps", APP])
    first = capsys.readouterr().out.splitlines()[0]
    assert re.fullmatch(r"# .+  deps  \d+ file\(s\)  import-resolved  built  \d+\.\d\d s", first)
    main(["dependents", TOOL, "--json"])
    assert json.loads(capsys.readouterr().out)["origin"] == "cached"


def test_filedeps_does_not_touch_the_private_connection():
    import dxit.filedeps

    assert "_con" not in Path(dxit.filedeps.__file__).read_text(encoding="utf-8")


# --- dx deps ----------------------------------------------------------------


def test_deps_explicit_same_package_wildcard_nested_import_only_and_java_lang(repo, capsys):
    code, out, err = dx(capsys, "deps", APP)
    assert (code, err) == (0, "")
    # com.c.Shape is reachable through the wildcard import but the explicit import of com.b.Shape
    # wins; Error matches com.c.Error but is java.lang.Error; App's use of itself is no edge.
    assert out == (
        f"# {APP}  deps  4 file(s)  import-resolved  built  <s>\n"
        f"{HELPER}  Helper\n"
        f"{B_SHAPE}  Shape, Shape.Corner\n"
        f"{TOOL}  Tool (import only)\n"
        f"{PALETTE}  Palette\n"
        "external: 3 import(s) from 2 package(s) outside this repo\n"
        "  java.util  2\n"
        "  java.io  1\n"
    )


def test_deps_static_import_and_fully_qualified_use(repo, capsys):
    dx(capsys, "deps", APP)
    _, out, _ = dx(capsys, "deps", HELPER)
    assert out == (
        f"# {HELPER}  deps  2 file(s)  import-resolved  cached\n"
        f"{METER}  Meter\n"
        f"{C_SHAPE}  Shape\n"
        "external: 0 import(s) from 0 package(s) outside this repo\n"
    )


def test_deps_self_reference_is_no_edge(repo, capsys):
    _, out, _ = dx(capsys, "deps", B_SHAPE)
    assert out.splitlines()[0] == f"# {B_SHAPE}  deps  0 file(s)  import-resolved  built  <s>"
    assert out.splitlines()[1:] == ["external: 0 import(s) from 0 package(s) outside this repo"]


def test_deps_same_package_without_import(repo, capsys):
    _, out, _ = dx(capsys, "deps", METER)
    assert out.splitlines()[1] == f"{TOOL}  Tool"


def test_deps_ambiguous_name_is_counted_unresolved(repo, capsys):
    (repo / "src/com/a/Both.java").write_text(
        "package com.a;\n\nimport com.b.*;\nimport com.c.*;\n\nclass Both {\n    Shape shape;\n    Tool tool;\n}\n",
        encoding="utf-8", newline="\n")
    _, out, _ = dx(capsys, "deps", "src/com/a/Both.java")
    assert out.splitlines() == [
        "# src/com/a/Both.java  deps  1 file(s)  import-resolved  built  <s>",
        f"{TOOL}  Tool",
        "external: 0 import(s) from 0 package(s) outside this repo",
        "unresolved: 1 name(s)",
    ]


def test_deps_caps_type_names_at_five(repo, capsys):
    many = repo / "src/com/d"
    many.mkdir()
    (many / "Many.java").write_text(
        "package com.d;\n\npublic class Many {\n"
        + "".join(f"    public static class N{i} {{}}\n" for i in range(7)) + "}\n",
        encoding="utf-8", newline="\n")
    (many / "User.java").write_text(
        "package com.d;\n\nclass User {\n"
        + "".join(f"    Many.N{i} n{i};\n" for i in range(7)) + "}\n",
        encoding="utf-8", newline="\n")
    _, out, _ = dx(capsys, "deps", "src/com/d/User.java")
    assert out.splitlines()[1] == (
        "src/com/d/Many.java  Many, Many.N0, Many.N1, Many.N2, Many.N3, +3 more")


def test_deps_nested_type_with_the_name_of_an_imported_type(repo, capsys):
    other = repo / "src/com/d"
    other.mkdir()
    (other / "Kit.java").write_text(
        "package com.d;\n\npublic class Kit {\n    public static class Tool {}\n}\n",
        encoding="utf-8", newline="\n")
    (other / "User.java").write_text(
        "package com.d;\n\nimport com.b.Tool;\n\nclass User {\n    Tool plain;\n    Kit.Tool inner;\n"
        "    Tool both = new Kit.Tool();\n}\n",
        encoding="utf-8", newline="\n")
    _, out, _ = dx(capsys, "deps", "src/com/d/User.java")
    assert out.splitlines()[1:3] == [f"{TOOL}  Tool", "src/com/d/Kit.java  Kit, Kit.Tool"]
    # Named only as Kit.Tool, the imported com.b.Tool is an import that is never used.
    user = other / "User.java"
    user.write_bytes(user.read_bytes().replace(b"    Tool plain;\n", b"")
                     .replace(b"    Tool both = new Kit.Tool();\n", b""))
    _, out, _ = dx(capsys, "deps", "src/com/d/User.java")
    assert out.splitlines()[1:3] == [f"{TOOL}  Tool (import only)", "src/com/d/Kit.java  Kit, Kit.Tool"]


def test_deps_reflects_an_edit_on_the_next_call(repo, capsys):
    dx(capsys, "deps", APP)
    app = repo / APP
    app.write_bytes(app.read_bytes().replace(b"    Palette palette;\n", b""))
    _, out, _ = dx(capsys, "deps", APP)
    assert out.splitlines()[0] == f"# {APP}  deps  3 file(s)  import-resolved  refreshed 1"
    assert f"{PALETTE}  Palette" not in out.splitlines()
    _, out, _ = dx(capsys, "dependents", PALETTE)
    assert out == f"# {PALETTE}  dependents  0 file(s)  import-resolved  cached\n"


def test_deps_json(repo, capsys):
    code, out, _ = dx(capsys, "deps", APP, "--json")
    assert code == 0
    data = json.loads(out)
    assert data["file"] == APP
    assert data["precision"] == "import-resolved"
    assert data["deps"][1] == {"path": B_SHAPE, "types": ["Shape", "Shape.Corner"], "import_only": []}
    assert data["deps"][2] == {"path": TOOL, "types": [], "import_only": ["Tool"]}
    assert data["external"] == {"imports": 3, "packages": [{"package": "java.util", "count": 2},
                                                           {"package": "java.io", "count": 1}]}
    assert data["unresolved"] == []


# --- dx dependents ----------------------------------------------------------


def test_dependents_depth_one(repo, capsys):
    code, out, err = dx(capsys, "dependents", TOOL)
    assert (code, err) == (0, "")
    assert out == (
        f"# {TOOL}  dependents  2 file(s)  import-resolved  built  <s>\n"
        f"{APP}  Tool (import only)\n"
        f"{METER}  Tool\n"
    )


def test_dependents_only_the_imported_type_of_two_with_one_name(repo, capsys):
    _, out, _ = dx(capsys, "dependents", B_SHAPE)
    assert out.splitlines()[1:] == [f"{APP}  Shape, Shape.Corner"]
    _, out, _ = dx(capsys, "dependents", C_SHAPE)
    assert out.splitlines()[1:] == [f"{HELPER}  Shape"]


def test_dependents_java_lang_name_is_no_edge(repo, capsys):
    _, out, _ = dx(capsys, "dependents", ERROR)
    assert out == f"# {ERROR}  dependents  0 file(s)  import-resolved  built  <s>\n"


def test_dependents_depth_two_with_via(repo, capsys):
    _, out, _ = dx(capsys, "dependents", TOOL, "--depth", "2")
    # App also depends on Helper, but it is listed once, at its smallest depth.
    assert out == (
        f"# {TOOL}  dependents  3 file(s)  import-resolved  built  <s>\n"
        f"{APP}  Tool (import only)\n"
        f"{METER}  Tool\n"
        "depth 2: 1 file(s)\n"
        f"{HELPER}  via {METER}\n"
    )


def test_dependents_limit(repo, capsys):
    _, out, _ = dx(capsys, "dependents", TOOL, "--depth", "2", "--limit", "1")
    assert out == (
        f"# {TOOL}  dependents  3 file(s)  import-resolved  built  <s>\n"
        f"{APP}  Tool (import only)\n"
        "2 more file(s)\n"
    )


def test_dependents_json(repo, capsys):
    _, out, _ = dx(capsys, "dependents", TOOL, "--depth", "2", "--json")
    data = json.loads(out)
    assert data["count"] == 3
    assert data["dependents"] == [
        {"path": APP, "depth": 1, "via": TOOL, "types": [], "import_only": ["Tool"]},
        {"path": METER, "depth": 1, "via": TOOL, "types": ["Tool"], "import_only": []},
        {"path": HELPER, "depth": 2, "via": METER, "types": ["Meter"], "import_only": []},
    ]
    assert data["more"] == 0


# --- errors -----------------------------------------------------------------


@pytest.mark.parametrize("argv, message", [
    (["deps", "src/com/a/Missing.java"], "dx: file not found: src/com/a/Missing.java\n"),
    (["deps", "README.md"], "dx: unsupported file type '.md' (only .java and .py): README.md\n"),
    (["dependents", TOOL, "--depth", "6"], "dx: --depth must be between 1 and 5\n"),
    (["dependents", TOOL, "--limit", "0"], "dx: --limit must be 1 or more\n"),
])
def test_errors(repo, capsys, argv, message):
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    code, out, err = dx(capsys, *argv)
    assert (code, out, err) == (1, "", message)
