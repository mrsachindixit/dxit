"""dx callers and dx implementers on a small compiled fixture (tests/fixtures/exact/fx and gx)."""

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from dxit import bytecode
from dxit.bytecode import find_javap
from dxit.cli import main
from dxit.commands.exact import CALLERS_NOTE, IMPLEMENTERS_NOTE, IMPLEMENTERS_NOTE_CLASS, OBJECT_NOTE


FIXTURES = Path(__file__).parent / "fixtures" / "exact"

JAVAC = shutil.which("javac")
if JAVAC is None or find_javap() is None:
    pytest.skip("javac and javap (from a JDK) are needed to compile and read the fixture", allow_module_level=True)


def compile_java(sources: list[Path], out: Path, classpath: Path | None = None) -> None:
    cmd = [JAVAC, "-encoding", "UTF-8", "-d", str(out)]
    if classpath is not None:
        cmd += ["-cp", str(classpath)]
    subprocess.run(cmd + [str(s) for s in sources], check=True, capture_output=True)


@pytest.fixture(scope="module")
def compiled(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("exact-classes")
    compile_java(sorted(FIXTURES.rglob("*.java")), out)
    return out


@pytest.fixture
def repo(tmp_path, compiled, monkeypatch) -> Path:
    """A git-like repo with the fixture classes in target/classes, as the working folder."""
    (tmp_path / ".git").mkdir()
    shutil.copytree(compiled, tmp_path / "target" / "classes")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def dx(capsys, *args: str) -> tuple[int, str, str]:
    code = main(list(args))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def callers(header: str, counts: tuple[int, int, int], *rows: str, abstract: str = "") -> str:
    """The expected output; `abstract` is the `Class.method` of an abstract target."""
    note = [f"note: {abstract} is abstract; it runs only through overrides"] if abstract else []
    relations = "relations: names-target {}  resolves-to-target {}  may-dispatch {}".format(*counts)
    return "\n".join([header, *note, relations, CALLERS_NOTE, *rows]) + "\n"


# --------------------------------------------------------------------------- implementers


@pytest.mark.slow
def test_implementers_through_abstract_class(repo, capsys):
    code, out, err = dx(capsys, "implementers", "Shape")
    assert (code, err) == (0, "")
    assert out == (
        "# implementers fx.Shape  5 class(es)  exact  fresh\n"
        f"{IMPLEMENTERS_NOTE}\n"
        "fx.AbstractPolygon  abstract\n"
        "fx.Circle\n"
        "fx.Client$1\n"
        "fx.Client.Tile  via fx.AbstractPolygon\n"
        "fx.Square  via fx.AbstractPolygon\n"
    )


@pytest.mark.slow
def test_implementers_direct_and_cached(repo, capsys):
    dx(capsys, "implementers", "fx.Shape")
    code, out, _ = dx(capsys, "implementers", "fx.Shape", "--direct")
    assert code == 0
    assert out == (
        "# implementers fx.Shape  3 class(es)  exact  cached\n"
        f"{IMPLEMENTERS_NOTE}\n"
        "fx.AbstractPolygon  abstract\n"
        "fx.Circle\n"
        "fx.Client$1\n"
    )


@pytest.mark.slow
def test_implementers_of_a_class(repo, capsys):
    code, out, _ = dx(capsys, "implementers", "AbstractPolygon")
    assert code == 0
    assert out == (
        "# implementers fx.AbstractPolygon  2 class(es)  exact  fresh\n"
        f"{IMPLEMENTERS_NOTE_CLASS}\nfx.Client.Tile\nfx.Square\n"
    )


@pytest.mark.slow
def test_implementers_of_a_jdk_interface_directly_and_through_scanned_classes(repo, capsys):
    code, out, _ = dx(capsys, "implementers", "Runnable")
    assert code == 0
    assert out == (
        "# implementers java.lang.Runnable  3 class(es)  exact  fresh\n"
        f"{IMPLEMENTERS_NOTE}\n"
        "gx.Base\n"
        "gx.Leaf  via gx.Mid\n"
        "gx.Mid  via gx.Base\n"
    )
    code, out, _ = dx(capsys, "implementers", "java.lang.Comparable")
    assert out == f"# implementers java.lang.Comparable  1 class(es)  exact  cached\n{IMPLEMENTERS_NOTE}\nfx.Circle\n"


@pytest.mark.slow
def test_implementers_unknown_type(repo, capsys):
    code, out, err = dx(capsys, "implementers", "Shap")
    assert (code, out) == (1, "")
    assert err == (
        "dx: unknown type 'Shap': no scanned class is it or names it as a superclass or interface (similar: fx.Shape)\n"
    )
    # Exception is a supertype of no scanned class, not even through classes outside the scan.
    assert dx(capsys, "implementers", "Exception")[2].startswith("dx: unknown type 'Exception': no scanned class")


# --------------------------------------------------------------------------- callers: the three relations


@pytest.mark.slow
def test_callers_interface_method(repo, capsys):
    code, out, err = dx(capsys, "callers", "Shape.area")
    assert (code, err) == (0, "")
    assert out == callers(
        "# callers fx.Shape.area()  2 call site(s) in 2 method(s)  exact  fresh",
        (2, 0, 0),
        "fx.Client.run(List)  1 call(s)  invokeinterface  names-target  (lambda)  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  names-target  fx/Client.java:7",
        abstract="fx.Shape.area",
    )


@pytest.mark.slow
def test_callers_concrete_target_has_no_abstract_note(repo, capsys):
    _, out, _ = dx(capsys, "callers", "Shape.describe")
    assert "is abstract" not in out
    assert out.splitlines()[1].startswith("relations: ")


@pytest.mark.slow
def test_callers_implementation_seen_through_interface(repo, capsys):
    code, out, _ = dx(capsys, "callers", "fx.Square.area")
    assert code == 0
    assert out == callers(
        "# callers fx.Square.area()  3 call site(s) in 3 method(s)  exact  fresh",
        (1, 0, 2),
        "fx.Client.side(Square)  1 call(s)  invokevirtual  names-target  fx/Client.java:12",
        "fx.Client.run(List)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  (lambda)  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  fx/Client.java:7",
    )


@pytest.mark.slow
def test_callers_subtype_resolution_stops_at_an_override(repo, capsys):
    # Circle inherits describe() from Shape; Square inherits it from AbstractPolygon, which overrides it.
    code, out, _ = dx(capsys, "callers", "Shape.describe")
    assert code == 0
    assert out == callers(
        "# callers fx.Shape.describe()  3 call site(s) in 3 method(s)  exact  fresh",
        (2, 1, 0),
        "fx.Client.run(List)  1 call(s)  invokedynamic  names-target  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  names-target  fx/Client.java:7",
        "fx.Client.round(Circle)  1 call(s)  invokevirtual  resolves-to-target via fx.Circle  fx/Client.java:17",
    )


@pytest.mark.slow
def test_callers_inherited_by_subtype_and_through_supertype(repo, capsys):
    code, out, _ = dx(capsys, "callers", "AbstractPolygon.describe")
    assert code == 0
    assert out == callers(
        "# callers fx.AbstractPolygon.describe()  3 call site(s) in 3 method(s)  exact  fresh",
        (0, 1, 2),
        "fx.Client.side(Square)  1 call(s)  invokevirtual  resolves-to-target via fx.Square  fx/Client.java:12",
        "fx.Client.run(List)  1 call(s)  invokedynamic  may-dispatch via fx.Shape  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  fx/Client.java:7",
    )


@pytest.mark.slow
def test_callers_supertype_call_past_an_intermediate_override(repo, capsys):
    # AbstractPolygon overrides describe() between Shape and Client.Tile; Shape-typed calls still reach Tile.
    code, out, _ = dx(capsys, "callers", "Client.Tile.describe")
    assert code == 0
    assert out == callers(
        "# callers fx.Client.Tile.describe()  2 call site(s) in 2 method(s)  exact  fresh",
        (0, 0, 2),
        "fx.Client.run(List)  1 call(s)  invokedynamic  may-dispatch via fx.Shape  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  fx/Client.java:7",
    )


@pytest.mark.slow
def test_callers_three_level_override(repo, capsys):
    code, out, _ = dx(capsys, "callers", "Leaf.m")
    assert code == 0
    assert out == callers(
        "# callers gx.Leaf.m()  3 call site(s) in 3 method(s)  exact  fresh",
        (1, 0, 2),
        "gx.Cases.leaf(Leaf)  1 call(s)  invokevirtual  names-target  gx/Cases.java:68",
        "gx.Cases.base(Base)  1 call(s)  invokevirtual  may-dispatch via gx.Base  gx/Cases.java:60",
        "gx.Cases.mid(Mid)  1 call(s)  invokevirtual  may-dispatch via gx.Mid  gx/Cases.java:64",
    )


@pytest.mark.slow
def test_callers_superclass_method_beats_interface_default(repo, capsys):
    # x.d() resolves to Other.d (superclass first); y.d() resolves to the default D.d.
    code, out, _ = dx(capsys, "callers", "D.d")
    assert code == 0
    assert out == callers(
        "# callers gx.D.d()  1 call site(s) in 1 method(s)  exact  fresh",
        (0, 1, 0),
        "gx.Cases.defaults(X, Y)  1 call(s)  invokevirtual  resolves-to-target via gx.Y  gx/Cases.java:72",
    )


@pytest.mark.slow
def test_callers_through_generic_interface_bridge(repo, capsys):
    expected_rows = (
        "gx.Cases.generic(H, SH)  1 call(s)  invokevirtual  names-target  gx/Cases.java:77",
        "gx.Cases.generic(H, SH)  1 call(s)  invokeinterface  may-dispatch via gx.H  (bridge)  gx/Cases.java:77",
    )
    header = "# callers gx.SH.handle(String)  2 call site(s) in 1 method(s)  exact  "
    code, out, _ = dx(capsys, "callers", "SH.handle")
    assert code == 0
    assert out == callers(header + "fresh", (1, 0, 1), *expected_rows)
    code, out, _ = dx(capsys, "callers", "SH.handle", "--desc", "(Ljava/lang/Object;)V")
    assert code == 0
    bridge = (
        "bridge: --desc (Ljava/lang/Object;)V is the compiler-made bridge gx.SH.handle(Object);"
        " answering for gx.SH.handle(String)"
    )
    assert out == callers(header + "cached", (1, 0, 1), bridge, *expected_rows)


@pytest.mark.slow
def test_callers_object_method_override_summarised(repo, capsys):
    code, out, _ = dx(capsys, "callers", "Leaf.toString")
    assert code == 0
    assert out == callers(
        "# callers gx.Leaf.toString()  2 call site(s) in 1 method(s)  exact  fresh",
        (1, 0, 1),
        "gx.Cases.text(Object, Leaf)  1 call(s)  invokevirtual  names-target  gx/Cases.java:82",
        "may-dispatch via java.lang.Object: 1 call site(s) in 1 method(s) (list with --via-object)",
    )
    code, out, _ = dx(capsys, "callers", "Leaf.toString", "--via-object")
    assert out.splitlines()[-1] == (
        "gx.Cases.text(Object, Leaf)  1 call(s)  invokevirtual  may-dispatch via java.lang.Object  gx/Cases.java:82"
    )


@pytest.mark.slow
def test_callers_bridge_method_itself_not_listed(repo, capsys):
    # javac adds compareTo(Object) to Circle, which only forwards to compareTo(Circle).
    code, out, _ = dx(capsys, "callers", "Circle.compareTo")
    assert code == 0
    assert out == callers("# callers fx.Circle.compareTo(Circle)  0 call site(s) in 0 method(s)  exact  fresh", (0, 0, 0))


@pytest.mark.slow
def test_callers_inherited_method_answered_for_declaring_class(repo, capsys):
    code, out, _ = dx(capsys, "callers", "Square.describe")
    assert code == 0
    assert out == callers(
        "# callers fx.AbstractPolygon.describe()  3 call site(s) in 3 method(s)  exact  fresh",
        (0, 1, 2),
        "inherited: fx.Square.describe() is declared in fx.AbstractPolygon",
        "fx.Client.side(Square)  1 call(s)  invokevirtual  resolves-to-target via fx.Square  fx/Client.java:12",
        "fx.Client.run(List)  1 call(s)  invokedynamic  may-dispatch via fx.Shape  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  fx/Client.java:7",
    )


@pytest.mark.slow
def test_callers_constructor_both_spellings(repo, capsys):
    for selector in ("Client$1.<init>", "Client$1.Client$1"):
        code, out, _ = dx(capsys, "callers", selector)
        assert code == 0
        lines = out.splitlines()
        assert lines[0].startswith("# callers fx.Client$1.<init>(Client)  1 call site(s) in 1 method(s)  exact  ")
        assert lines[3:] == ["fx.Client.unit()  1 call(s)  invokespecial  names-target  fx/Client.java:34"]


@pytest.mark.slow
def test_callers_private_supertype_method_is_not_overridden(repo, capsys):
    # Outer.callPm() calls the private Outer.pm(); Sub.pm() does not override it.
    code, out, _ = dx(capsys, "callers", "b.Sub.pm")
    assert code == 0
    assert out == callers("# callers b.Sub.pm()  0 call site(s) in 0 method(s)  exact  fresh", (0, 0, 0))


@pytest.mark.slow
def test_callers_package_access_method_across_packages_is_not_overridden(repo, capsys):
    code, out, _ = dx(capsys, "callers", "b.Sub.pp")
    assert code == 0
    assert out == callers("# callers b.Sub.pp()  0 call site(s) in 0 method(s)  exact  fresh", (0, 0, 0))


@pytest.mark.slow
def test_callers_package_access_method_in_same_package_is_overridden(repo, capsys):
    code, out, _ = dx(capsys, "callers", "a.Near.pp")
    assert code == 0
    assert out == callers(
        "# callers a.Near.pp()  1 call site(s) in 1 method(s)  exact  fresh",
        (0, 0, 1),
        "a.Outer.callPp()  1 call(s)  invokevirtual  may-dispatch via a.Outer  a/Outer.java:18",
    )


@pytest.mark.slow
def test_callers_protected_method_across_packages_is_overridden(repo, capsys):
    code, out, _ = dx(capsys, "callers", "b.Sub.pr")
    assert code == 0
    assert out == callers(
        "# callers b.Sub.pr()  1 call site(s) in 1 method(s)  exact  fresh",
        (0, 0, 1),
        "a.Outer.callPr()  1 call(s)  invokevirtual  may-dispatch via a.Outer  a/Outer.java:22",
    )


@pytest.mark.slow
def test_implementers_of_object_follow_superclasses_only(repo, capsys):
    code, out, _ = dx(capsys, "implementers", "Object")
    assert code == 0
    assert out == "\n".join([
        "# implementers java.lang.Object  18 class(es)  exact  fresh",
        IMPLEMENTERS_NOTE_CLASS,
        OBJECT_NOTE,
        "a.Near  via a.Outer",
        "a.Outer",
        "b.Sub  via a.Outer",
        "fx.AbstractPolygon  abstract",
        "fx.Circle",
        "fx.Client",
        "fx.Client$1",
        "fx.Client.Tile  via fx.AbstractPolygon",
        "fx.Square  via fx.AbstractPolygon",
        "fx.Util",
        "gx.Base",
        "gx.Cases",
        "gx.Leaf  via gx.Mid",
        "gx.Mid  via gx.Base",
        "gx.Other",
        "gx.SH",
        "gx.X  via gx.Other",
        "gx.Y",
    ]) + "\n"
    # The enum implements an interface; its path to Object runs through java.lang.Enum, outside the scan.
    code, out, _ = dx(capsys, "implementers", "a.Marker")
    assert out == f"# implementers a.Marker  1 class(es)  exact  cached\n{IMPLEMENTERS_NOTE}\na.Kind\n"


# --------------------------------------------------------------------------- callers: selection and output


@pytest.mark.slow
def test_callers_overloads_answered_together(repo, capsys):
    code, out, err = dx(capsys, "callers", "Util.fmt")
    assert (code, err) == (0, "")
    int_block = callers(
        "# callers fx.Util.fmt(int)  1 call site(s) in 1 method(s)  exact  fresh",
        (1, 0, 0),
        "fx.Client.number()  1 call(s)  invokestatic  names-target  fx/Client.java:26",
    )
    string_block = callers(
        "# callers fx.Util.fmt(String)  2 call site(s) in 1 method(s)  exact  fresh",
        (2, 0, 0),
        "fx.Client.text()  2 call(s)  invokestatic  names-target  fx/Client.java:30",
    )
    assert out == int_block + string_block
    # each block is exactly the --desc answer for that overload
    code, out, _ = dx(capsys, "callers", "Util.fmt", "--desc", "(I)Ljava/lang/String;")
    assert code == 0
    assert out == int_block.replace("  exact  fresh\n", "  exact  cached\n")


@pytest.mark.slow
def test_callers_bare_name_answers_every_overload_up_to_eight(repo, capsys, tmp_path):
    src = tmp_path / "Many.java"
    src.write_text(OVERLOADS_SOURCE.format(cls="O8", extra=""), encoding="utf-8")
    compile_java([src], repo / "target" / "classes")
    code, out, err = dx(capsys, "callers", "O8.m")
    assert (code, err) == (0, "")

    def block(params: str, count: int) -> str:
        # the row names Use.go's first line in the bytecode's LineNumberTable, the first statement
        rows = () if count == 0 else (f"ov.Use.go()  1 call(s)  invokestatic  names-target  ov/Many.java:16",)
        return callers(f"# callers ov.O8.m({params})  {count} call site(s) in {0 if not count else 1} method(s)"
                       "  exact  fresh", (count, 0, 0), *rows)

    assert out == (
        block("byte", 0) + block("char", 0) + block("double", 0) + block("float", 0)
        + block("int", 1) + block("long", 1) + block("short", 0) + block("boolean", 0)
    )


@pytest.mark.slow
def test_callers_bare_name_with_more_than_eight_overloads_lists_candidates(repo, capsys, tmp_path):
    src = tmp_path / "Many.java"
    src.write_text(OVERLOADS_SOURCE.format(cls="O9", extra="    static void m() {}\n"), encoding="utf-8")
    compile_java([src], repo / "target" / "classes")
    code, out, err = dx(capsys, "callers", "O9.m")
    assert (code, err) == (0, "")
    assert out == (
        "# callers O9.m  9 candidates  exact  fresh\n"
        "ov.O9.m()  void  --desc ()V\n"
        "ov.O9.m(boolean)  void  --desc (Z)V\n"
        "ov.O9.m(byte)  void  --desc (B)V\n"
        "ov.O9.m(char)  void  --desc (C)V\n"
        "ov.O9.m(double)  void  --desc (D)V\n"
        "ov.O9.m(float)  void  --desc (F)V\n"
        "ov.O9.m(int)  void  --desc (I)V\n"
        "ov.O9.m(long)  void  --desc (J)V\n"
        "ov.O9.m(short)  void  --desc (S)V\n"
    )


OVERLOADS_SOURCE = """\
package ov;

class {cls} {{
    static void m(boolean v) {{}}
    static void m(byte v) {{}}
    static void m(char v) {{}}
    static void m(double v) {{}}
    static void m(float v) {{}}
    static void m(int v) {{}}
    static void m(long v) {{}}
    static void m(short v) {{}}
{extra}}}

class Use {{
    void go() {{
        {cls}.m(1);
        {cls}.m(2L);
    }}
}}
"""


@pytest.mark.slow
def test_callers_overload_by_descriptor(repo, capsys):
    code, out, _ = dx(capsys, "callers", "Util.fmt", "--desc", "(I)Ljava/lang/String;")
    assert code == 0
    assert out == callers(
        "# callers fx.Util.fmt(int)  1 call site(s) in 1 method(s)  exact  fresh",
        (1, 0, 0),
        "fx.Client.number()  1 call(s)  invokestatic  names-target  fx/Client.java:26",
    )
    expected = callers(
        "# callers fx.Util.fmt(String)  2 call site(s) in 1 method(s)  exact  cached",
        (2, 0, 0),
        "fx.Client.text()  2 call(s)  invokestatic  names-target  fx/Client.java:30",
    )
    for desc in ("(Ljava/lang/String;)", "(String)"):
        code, out, _ = dx(capsys, "callers", "Util.fmt", "--desc", desc)
        assert (code, out) == (0, expected)


@pytest.mark.slow
def test_callers_limit_and_relation(repo, capsys):
    code, out, _ = dx(capsys, "callers", "Square.area", "--limit", "1")
    assert code == 0
    assert out == callers(
        "# callers fx.Square.area()  3 call site(s) in 3 method(s)  exact  fresh",
        (1, 0, 2),
        "fx.Client.side(Square)  1 call(s)  invokevirtual  names-target  fx/Client.java:12",
        "... 2 more row(s) (names-target 0, resolves-to-target 0, may-dispatch 2); raise --limit to see them",
    )
    code, out, _ = dx(capsys, "callers", "Square.area", "--relation", "may-dispatch")
    assert out == callers(
        "# callers fx.Square.area()  3 call site(s) in 3 method(s)  exact  cached",
        (1, 0, 2),
        "fx.Client.run(List)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  (lambda)  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  fx/Client.java:7",
    )


@pytest.mark.slow
def test_callers_errors(repo, capsys):
    assert dx(capsys, "callers", "Nope.area")[1:] == ("", "dx: unknown type 'Nope'\n")
    assert dx(capsys, "callers", "Shape.perimeter")[1:] == ("", "dx: no method 'perimeter' in fx.Shape\n")
    assert dx(capsys, "callers", "area")[1:] == ("", "dx: expected <Class>.<method>, got 'area'\n")
    code, _, err = dx(capsys, "callers", "Util.fmt", "--desc", "(J)")
    assert (code, err) == (1, "dx: no method fx.Util.fmt matches --desc (J)\n")


# --------------------------------------------------------------------------- sources, javap, cache


@pytest.mark.slow
def test_jar_gives_the_same_answer(tmp_path, compiled, monkeypatch, capsys):
    (tmp_path / ".git").mkdir()
    jar = tmp_path / "lib" / "fx.jar"
    jar.parent.mkdir()
    with zipfile.ZipFile(jar, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        for f in sorted(compiled.rglob("*.class")):
            z.write(f, f.relative_to(compiled).as_posix())
    monkeypatch.chdir(tmp_path)
    code, out, _ = dx(capsys, "implementers", "Shape", "--classes", "lib/fx.jar")
    assert code == 0
    assert out.splitlines()[0] == "# implementers fx.Shape  5 class(es)  exact  fresh"
    code, out, _ = dx(capsys, "callers", "Square.area", "--classes", str(jar))
    assert out == callers(
        "# callers fx.Square.area()  3 call site(s) in 3 method(s)  exact  cached",
        (1, 0, 2),
        "fx.Client.side(Square)  1 call(s)  invokevirtual  names-target  fx/Client.java:12",
        "fx.Client.run(List)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  (lambda)  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  may-dispatch via fx.Shape  fx/Client.java:7",
    )


@pytest.mark.slow
def test_same_size_jar_rebuild_is_not_stale(tmp_path, monkeypatch, capsys):
    """Reproducible jars give every entry the same time; a same-size change must still be seen."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    jar = tmp_path / "t.jar"
    sizes = []
    for call, expected in (("aa", "1 call site(s) in 1 method(s)  exact  fresh"), ("bb", "0 call site(s) in 0 method(s)  exact  fresh")):
        src = tmp_path / "src" / call / "T.java"
        src.parent.mkdir(parents=True)
        src.write_text(f"class T {{\n    void m() {{\n        {call}();\n    }}\n    void aa() {{}}\n    void bb() {{}}\n}}\n")
        compile_java([src], src.parent)
        data = (src.parent / "T.class").read_bytes()
        sizes.append(len(data))
        with zipfile.ZipFile(jar, "w") as z:
            z.writestr(zipfile.ZipInfo("T.class", date_time=(1980, 2, 1, 0, 0, 0)), data)
        code, out, _ = dx(capsys, "callers", "T.aa", "--classes", "t.jar")
        assert (code, out.splitlines()[0]) == (0, f"# callers T.aa()  {expected}")
    assert sizes[0] == sizes[1]


def test_no_compiled_classes(tmp_path, monkeypatch, capsys):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    code, out, err = dx(capsys, "implementers", "Shape")
    assert (code, out) == (1, "")
    assert err == f"dx: no compiled classes found under {tmp_path.name}; build the project first or pass --classes\n"


@pytest.mark.slow
def test_missing_classes_path(repo, capsys):
    code, _, err = dx(capsys, "implementers", "Shape", "--classes", "nowhere")
    assert (code, err) == (1, "dx: --classes not found: nowhere\n")


@pytest.mark.slow
def test_duplicate_classes_reported(repo, capsys, compiled):
    count = len(list(compiled.rglob("*.class")))
    code, out, _ = dx(capsys, "implementers", "Shape", "--classes", "target/classes", "--classes", str(compiled))
    assert code == 0
    assert out.splitlines()[-1] == f"duplicates: {count} class(es), first source used"


@pytest.mark.slow
def test_javap_found_without_path(repo, capsys, monkeypatch):
    # Only the folder of javac on PATH (on Windows often Oracle's javapath stubs, without javap), no JAVA_HOME.
    monkeypatch.setenv("PATH", os.path.dirname(JAVAC))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    found = find_javap(repo)
    assert found is not None and Path(found).name.lower() in ("javap", "javap.exe")
    if shutil.which("javap") is None:  # found by asking javac: remembered per user under javac's resolved path
        from dxit.common import user_cache_dir

        memory = json.loads((user_cache_dir() / "javap.json").read_text(encoding="utf-8"))
        assert memory[str(Path(JAVAC).resolve())] == found
        assert not (repo / ".dixit" / "javap.json").exists()
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct")
    assert (code, out.splitlines()[0]) == (0, "# implementers fx.Shape  3 class(es)  exact  fresh")


@pytest.mark.slow
def test_javap_missing(repo, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("JAVA_HOME", raising=False)
    code, out, err = dx(capsys, "implementers", "Shape")
    assert (code, out) == (1, "")
    assert err == f"dx: javap not found (tried {bytecode.JAVAP_TRIED}); it comes with the JDK\n"


@pytest.mark.slow
def test_cache_rereads_only_the_recompiled_class(repo, capsys, tmp_path_factory):
    dx(capsys, "implementers", "Shape")
    assert bytecode.cache_path(repo / ".dixit").is_file()
    assert (repo / ".dixit" / ".gitignore").read_text() == "*\n"

    src = tmp_path_factory.mktemp("util-src") / "Util.java"
    text = (FIXTURES / "fx" / "Util.java").read_text(encoding="utf-8")
    src.write_text(text.replace("    private Util() {\n    }\n", "    private Util() {\n        fmt(0);\n    }\n"), "utf-8")
    classes = repo / "target" / "classes"
    before = (classes / "fx" / "Util.class").stat()
    compile_java([src], classes, classpath=classes)
    after = (classes / "fx" / "Util.class").stat()
    assert (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns)

    code, out, _ = dx(capsys, "callers", "Util.fmt", "--desc", "(I)")
    assert code == 0
    assert out == callers(
        "# callers fx.Util.fmt(int)  2 call site(s) in 2 method(s)  exact  refreshed 1",
        (2, 0, 0),
        "fx.Client.number()  1 call(s)  invokestatic  names-target  fx/Client.java:26",
        "fx.Util.<init>()  1 call(s)  invokestatic  names-target  fx/Util.java:4",
    )

    (classes / "fx" / "Circle.class").unlink()
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct")
    assert out == (
        f"# implementers fx.Shape  2 class(es)  exact  cached\n{IMPLEMENTERS_NOTE}\nfx.AbstractPolygon  abstract\nfx.Client$1\n"
    )


@pytest.mark.slow
def test_corrupt_cache_heals(repo, capsys):
    (repo / ".dixit").mkdir()
    bytecode.cache_path(repo / ".dixit").write_bytes(b"not a database" * 100)
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct")
    assert code == 0
    assert out.splitlines()[0] == "# implementers fx.Shape  3 class(es)  exact  fresh"
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct")
    assert out.splitlines()[0] == "# implementers fx.Shape  3 class(es)  exact  cached"


@pytest.mark.slow
def test_unparseable_class_is_skipped(repo, capsys):
    (repo / "target" / "classes" / "fx" / "Bad.class").write_bytes(b"\xca\xfe\xba\xbe garbage")
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct")
    assert code == 0
    assert out == (
        "# implementers fx.Shape  3 class(es)  exact  fresh\n"
        f"{IMPLEMENTERS_NOTE}\n"
        "fx.AbstractPolygon  abstract\n"
        "fx.Circle\n"
        "fx.Client$1\n"
        "skipped: 1 class(es)\n"
    )
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct")
    assert out.splitlines()[0] == "# implementers fx.Shape  3 class(es)  exact  cached"
    assert out.splitlines()[-1] == "skipped: 1 class(es)"
    code, _, err = dx(capsys, "callers", "Bad.m")
    assert (code, err) == (1, "dx: unknown type 'Bad'; 1 class(es) could not be read by javap\n")


@pytest.mark.slow
def test_skipped_class_retried_with_another_javap(repo, capsys, monkeypatch):
    (repo / "target" / "classes" / "fx" / "Bad.class").write_bytes(b"\xca\xfe\xba\xbe garbage")
    dx(capsys, "implementers", "Shape")
    assert dx(capsys, "implementers", "Shape")[1].splitlines()[0].endswith("  cached")
    monkeypatch.setattr(bytecode, "javap_identity", lambda javap: "another JDK")
    code, out, _ = dx(capsys, "implementers", "Shape")
    assert out.splitlines()[0] == "# implementers fx.Shape  5 class(es)  exact  refreshed 1"


# --------------------------------------------------------------------------- dependents --classes vs jdeps

DEPS_SOURCES = {
    "p/Base.java": "package p;\n\npublic class Base {\n    public static class Nested {\n    }\n}\n",
    # an inherited nested type, named without its outer class
    "p/Child.java": "package p;\n\npublic class Child extends Base {\n    Nested n;\n}\n",
    "p/Gen.java": "package p;\n\npublic class Gen<T> {\n}\n",
    "p/Item.java": "package p;\n\npublic class Item {\n}\n",
    "p/Made.java": "package p;\n\npublic class Made {\n    public int size() {\n        return 1;\n    }\n}\n",
    "p/Factory.java": "package p;\n\npublic class Factory {\n    public static Made make() {\n"
                      "        return new Made();\n    }\n}\n",
    # fully qualified names, a type argument seen only in a generic signature, a type reached through var
    "q/User.java": "package q;\n\npublic class User {\n    java.util.List<p.Gen<p.Item>> xs;\n\n"
                   "    int m() {\n        var made = p.Factory.make();\n        return made.size();\n    }\n}\n",
    "q/Other.java": "package q;\n\nclass Other {\n    User user;\n}\n",
}


def _jdeps_edges(classes: Path) -> set[tuple[str, str]]:
    """(from file, to file) for the class-level dependencies jdeps reports between the fixture's classes."""
    from dxit.bytecode import find_javap

    jdeps = Path(find_javap()).with_name("jdeps.exe" if os.name == "nt" else "jdeps")
    if not jdeps.is_file():
        pytest.skip("jdeps not found next to javap")
    text = subprocess.run([str(jdeps), "-filter:none", "-verbose:class", str(classes)],
                          check=True, capture_output=True).stdout.decode("utf-8", errors="replace")

    def file_of(name: str) -> str:
        return name.split("$", 1)[0].replace(".", "/") + ".java"

    edges = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "->" and line.startswith(" "):
            a, b = file_of(parts[0]), file_of(parts[2])
            if a != b and b in DEPS_SOURCES:
                edges.add((a, b))
    return edges


@pytest.mark.slow
def test_dependents_classes_agrees_with_jdeps(tmp_path, monkeypatch, capsys):
    (tmp_path / ".git").mkdir()
    for rel, text in DEPS_SOURCES.items():
        (tmp_path / "src" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "src" / rel).write_text(text, encoding="utf-8", newline="\n")
    classes = tmp_path / "target" / "classes"
    compile_java(sorted((tmp_path / "src").rglob("*.java")), classes)
    monkeypatch.chdir(tmp_path)

    ours = set()
    for rel in DEPS_SOURCES:
        code, out, err = dx(capsys, "dependents", f"src/{rel}", "--classes")
        assert (code, err) == (0, ""), rel
        assert out.splitlines()[0].startswith(f"# src/{rel}  dependents  ") and "  exact  " in out.splitlines()[0]
        ours |= {(line.split("  ")[0].removeprefix("src/"), rel) for line in out.splitlines()[2:]}
    assert ours == _jdeps_edges(classes)
    # the cases a source scan misses or needs qualified names for
    assert {("p/Child.java", "p/Base.java"), ("q/User.java", "p/Item.java"), ("q/User.java", "p/Made.java"),
            ("q/User.java", "p/Gen.java"), ("q/Other.java", "q/User.java")} <= ours
    code, out, _ = dx(capsys, "dependents", "src/p/Base.java", "--classes")
    assert out.splitlines()[2:] == ["src/p/Child.java  Base, Base.Nested"]


@pytest.mark.slow
def test_no_trailing_spaces_or_cr(repo, capsysbinary):
    assert main(["callers", "Square.area"]) == 0
    out = capsysbinary.readouterr().out
    assert b"\r" not in out
    assert all(not line.endswith(b" ") for line in out.split(b"\n"))
