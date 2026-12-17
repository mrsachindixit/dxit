"""dx callers and dx implementers driven by canned javap output: the fast counterpart of test_exact.py.

tests/fixtures/exact_canned holds the compiled fixture classes and `javap -v -p` text for each, made by
regenerate.py from tests/fixtures/exact. The tests replace the process that runs javap with a lookup
of that text, so no JDK is needed and no process starts. The expected output is the same as in
test_exact.py, which runs the real javac and javap. The overload-boundary classes (eight and nine
overloads of one name) are not in that fixture: their javap text is generated here in the shape
dxit.bytecode parses, tied to placeholder class files by checksum.
"""

import hashlib
import shutil
from pathlib import Path

import pytest

from dxit import bytecode, mcpserver
from dxit.cli import main
from dxit.commands.exact import CALLERS_NOTE, IMPLEMENTERS_NOTE, IMPLEMENTERS_NOTE_CLASS

CANNED = Path(__file__).parent / "fixtures" / "exact_canned"
RUNS: list = []


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    shutil.copytree(CANNED / "classes", tmp_path / "target" / "classes")
    monkeypatch.chdir(tmp_path)
    RUNS.clear()  # one entry per javap call

    def fake_run_javap(javap, classpath, names):
        RUNS.append(list(names))
        return "".join((CANNED / "javap" / (n.replace("/", "__") + ".txt")).read_text(encoding="utf-8") for n in names)

    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: "canned-javap")
    monkeypatch.setattr(bytecode, "javap_identity", lambda javap: "canned")
    monkeypatch.setattr(bytecode, "_run_javap", fake_run_javap)
    return tmp_path


def dx(capsys, *args: str) -> tuple[int, str, str]:
    code = main(list(args))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def callers(header, counts, *rows, abstract=""):
    note = [f"note: {abstract} is abstract; it runs only through overrides"] if abstract else []
    relations = "relations: names-target {}  resolves-to-target {}  may-dispatch {}".format(*counts)
    return "\n".join([header, *note, relations, CALLERS_NOTE, *rows]) + "\n"


def test_implementers_through_abstract_class_then_cached(repo, capsys):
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
    assert len(RUNS) == 1 and len(RUNS[0]) == 23
    code, out, _ = dx(capsys, "implementers", "fx.Shape", "--direct")
    assert out.splitlines()[0] == "# implementers fx.Shape  3 class(es)  exact  cached"
    assert len(RUNS) == 1  # the second answer came from the cache, javap was not asked again


def test_implementers_of_a_jdk_interface_and_unknown_type(repo, capsys):
    code, out, _ = dx(capsys, "implementers", "Runnable")
    assert out == (
        "# implementers java.lang.Runnable  3 class(es)  exact  fresh\n"
        f"{IMPLEMENTERS_NOTE}\n"
        "gx.Base\n"
        "gx.Leaf  via gx.Mid\n"
        "gx.Mid  via gx.Base\n"
    )
    code, out, err = dx(capsys, "implementers", "Shap")
    assert (code, out) == (1, "")
    assert err.startswith("dx: unknown type 'Shap'") and "(similar: fx.Shape)" in err


def test_implementers_note_names_lambdas_only_for_an_interface_target(repo, capsys):
    """A class cannot be implemented by a lambda or a method reference, so its note omits that limit."""
    code, out, err = dx(capsys, "implementers", "AbstractPolygon")
    assert (code, err) == (0, "")
    assert out == (
        "# implementers fx.AbstractPolygon  2 class(es)  exact  fresh\n"
        f"{IMPLEMENTERS_NOTE_CLASS}\n"
        "fx.Client.Tile\n"
        "fx.Square\n"
    )
    # an interface target (in the scan or outside it) keeps the full note
    for target in ("Shape", "Runnable"):
        code, out, _ = dx(capsys, "implementers", target)
        assert (code, out.splitlines()[1]) == (0, IMPLEMENTERS_NOTE), target


def test_callers_abstract_target_carries_a_note(repo, capsys):
    code, out, err = dx(capsys, "callers", "Shape.area")
    assert (code, err) == (0, "")
    assert out == callers(
        "# callers fx.Shape.area()  2 call site(s) in 2 method(s)  exact  fresh",
        (2, 0, 0),
        "fx.Client.run(List)  1 call(s)  invokeinterface  names-target  (lambda)  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  names-target  fx/Client.java:7",
        abstract="fx.Shape.area",
    )


def test_callers_relations_limit_and_object_summary(repo, capsys):
    _, out, _ = dx(capsys, "callers", "Shape.describe")
    assert out == callers(
        "# callers fx.Shape.describe()  3 call site(s) in 3 method(s)  exact  fresh",
        (2, 1, 0),
        "fx.Client.run(List)  1 call(s)  invokedynamic  names-target  fx/Client.java:21",
        "fx.Client.total(Shape)  1 call(s)  invokeinterface  names-target  fx/Client.java:7",
        "fx.Client.round(Circle)  1 call(s)  invokevirtual  resolves-to-target via fx.Circle  fx/Client.java:17",
    )
    _, out, _ = dx(capsys, "callers", "Square.area", "--limit", "1")
    assert out.splitlines()[-1] == (
        "... 2 more row(s) (names-target 0, resolves-to-target 0, may-dispatch 2); raise --limit to see them"
    )
    _, out, _ = dx(capsys, "callers", "Leaf.toString")
    assert out.splitlines()[-1] == "may-dispatch via java.lang.Object: 1 call site(s) in 1 method(s) (list with --via-object)"


def test_callers_errors_and_clean_output(repo, capsysbinary):
    def run(*args):
        code = main(list(args))
        cap = capsysbinary.readouterr()
        return code, cap.out, cap.err.decode()

    assert run("callers", "Nope.area")[1:] == (b"", "dx: unknown type 'Nope'\n")
    assert run("callers", "area")[1:] == (b"", "dx: expected <Class>.<method>, got 'area'\n")
    code, out, _ = run("callers", "Square.area")
    assert code == 0
    assert b"\r" not in out and all(not line.endswith(b" ") for line in out.split(b"\n"))


def test_callers_overloads_answered_together(repo, capsys):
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
    code, out, err = dx(capsys, "callers", "Util.fmt")
    assert (code, err) == (0, "")
    assert out == int_block + string_block
    # the same answer through MCP, from the cache the first answer built
    text, is_error = mcpserver.call_tool("callers", {"target": "Util.fmt"}, mcpserver.CORE_TOOL_NAMES)
    assert is_error is False
    assert text == dx(capsys, "callers", "Util.fmt")[1]


# --------------------------------------------------------------------------- synthetic overload classes

_PRIMITIVES = ("byte", "char", "double", "float", "int", "long", "short", "boolean")  # sorted by descriptor
_DESCS = {"byte": "(B)V", "char": "(C)V", "double": "(D)V", "float": "(F)V",
          "int": "(I)V", "long": "(J)V", "short": "(S)V", "boolean": "(Z)V"}


def _javap_block(internal: str, sha: str, methods: list[tuple[str, str, list[tuple[str, str]], int]],
                 source: str) -> str:
    """A `javap -v -p` block for one synthetic class, in the shape dxit.bytecode parses (see its
    module docstring). `methods` are (declaration, descriptor, [(kind, `// Method` comment)], first line).
    The block is tied to its class file by the SHA-256 in the header."""
    pool = [f"   #{i + 1} = Utf8               {name}" for i, name in enumerate(sorted(
        {declaration.split("(")[0].split()[-1] for declaration, _desc, _calls, _line in methods}))]
    lines = [
        f"Classfile target/classes/{internal}.class",
        "  Last modified Dec 3, 2026; size 100 bytes",
        f"  SHA-256 checksum {sha}",
        f'  Compiled from "{source}"',
        f"class {internal.replace('/', '.')}",
        "  minor version: 0",
        "  major version: 66",
        "  flags: (0x0020) ACC_SUPER",
        f"  this_class: #2  // {internal}",
        "  super_class: #1  // java/lang/Object",
        f"  interfaces: 0, fields: 0, methods: {len(methods)}, attributes: 1",
        "Constant pool:",
        *pool,
        "{",
    ]
    for declaration, desc, calls, line in methods:
        lines += [f"  {declaration}", f"    descriptor: {desc}", "    flags: (0x0008) ACC_STATIC", "    Code:"]
        for pc, (kind, comment) in enumerate(calls):
            lines.append(f"      {pc * 3}: {kind} #7                  // {comment}")
        lines += ["      LineNumberTable:", f"        line {line}: 0"]
    lines += ["}", f'SourceFile: "{source}"']
    return "\n".join(lines) + "\n"


def _overload_classes() -> list[tuple[str, list[tuple[str, str, list[tuple[str, str]], int]], str]]:
    """ovs.O8 with eight overloads of `m`, ovs.O9 with nine, and a class that calls two of each."""
    eight = [(f"static void m({t});", _DESCS[t], [], i + 4) for i, t in enumerate(_PRIMITIVES)]
    nine = [("static void m();", "()V", [], 12), *[(f"static void m({t});", _DESCS[t], [], i + 13)
                                                   for i, t in enumerate(_PRIMITIVES)]]
    calls = [("invokestatic", "Method ovs/O8.m:(I)V"), ("invokestatic", "Method ovs/O8.m:(J)V"),
             ("invokestatic", "Method ovs/O9.m:(I)V"), ("invokestatic", "Method ovs/O9.m:(J)V")]
    return [("ovs/O8", eight, "O8.java"), ("ovs/O9", nine, "O9.java"),
            ("ovs/Use", [("void go();", "()V", calls, 21)], "Use.java")]


@pytest.fixture
def overloads_repo(tmp_path, monkeypatch):
    """A repository whose target/classes holds placeholder class files for synthetic classes; the
    javap that reads them is replaced by generated text that carries each file's checksum."""
    (tmp_path / ".git").mkdir()
    classes = tmp_path / "target" / "classes" / "ovs"
    classes.mkdir(parents=True)
    RUNS.clear()
    texts = {}
    for internal, methods, source in _overload_classes():
        data = f"placeholder {internal}".encode()
        (classes / (internal.rsplit("/", 1)[-1] + ".class")).write_bytes(data)
        texts[internal] = _javap_block(internal, hashlib.sha256(data).hexdigest(), methods, source)

    def fake_run_javap(javap, classpath, names):
        RUNS.append(list(names))
        return "".join(texts[n] for n in names)

    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: "canned-javap")
    monkeypatch.setattr(bytecode, "javap_identity", lambda javap: "canned")
    monkeypatch.setattr(bytecode, "_run_javap", fake_run_javap)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_callers_bare_name_answers_every_overload_up_to_eight(overloads_repo, capsys):
    code, out, err = dx(capsys, "callers", "O8.m")
    assert (code, err) == (0, "")

    def block(params: str, count: int) -> str:
        rows = () if count == 0 else ("ovs.Use.go()  1 call(s)  invokestatic  names-target  ovs/Use.java:21",)
        return callers(f"# callers ovs.O8.m({params})  {count} call site(s) in {0 if not count else 1} method(s)"
                       "  exact  fresh", (count, 0, 0), *rows)

    assert out == (
        block("byte", 0) + block("char", 0) + block("double", 0) + block("float", 0)
        + block("int", 1) + block("long", 1) + block("short", 0) + block("boolean", 0)
    )


def test_callers_bare_name_with_more_than_eight_overloads_keeps_the_candidates(overloads_repo, capsys):
    code, out, err = dx(capsys, "callers", "O9.m")
    assert (code, err) == (0, "")
    assert out == (
        "# callers O9.m  9 candidates  exact  fresh\n"
        "ovs.O9.m()  void  --desc ()V\n"
        "ovs.O9.m(boolean)  void  --desc (Z)V\n"
        "ovs.O9.m(byte)  void  --desc (B)V\n"
        "ovs.O9.m(char)  void  --desc (C)V\n"
        "ovs.O9.m(double)  void  --desc (D)V\n"
        "ovs.O9.m(float)  void  --desc (F)V\n"
        "ovs.O9.m(int)  void  --desc (I)V\n"
        "ovs.O9.m(long)  void  --desc (J)V\n"
        "ovs.O9.m(short)  void  --desc (S)V\n"
    )


def test_a_changed_class_is_read_again_and_no_javap_is_a_one_line_error(repo, capsys, monkeypatch):
    dx(capsys, "implementers", "Shape")
    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: None)
    # nothing changed: the cache answers without javap
    assert dx(capsys, "implementers", "Shape")[1].splitlines()[0].endswith("exact  cached")
    (repo / "target" / "classes" / "fx" / "Circle.class").write_bytes(b"\xca\xfe\xba\xbe changed")
    code, out, err = dx(capsys, "implementers", "Shape")
    assert (code, out) == (1, "")
    assert err == f"dx: javap not found (tried {bytecode.JAVAP_TRIED}); it comes with the JDK\n"


# --------------------------------------------------------------------------- dependents --classes

SOURCES = Path(__file__).parent / "fixtures" / "exact"


@pytest.fixture
def repo_with_sources(repo):
    """The canned repo with the fixture's Java files under src/main/java."""
    for f in SOURCES.rglob("*.java"):
        target = repo / "src" / "main" / "java" / f.relative_to(SOURCES)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(f, target)
    return repo


def test_dependents_classes_lists_files_whose_classes_refer_to_the_file(repo_with_sources, capsys):
    from dxit.commands.exact import DEPENDENTS_NOTE

    code, out, err = dx(capsys, "dependents", "src/main/java/fx/Shape.java", "--classes")
    assert (code, err) == (0, "")
    assert out == (
        "# src/main/java/fx/Shape.java  dependents  3 file(s)  exact  fresh\n"
        f"{DEPENDENTS_NOTE}\n"
        "src/main/java/fx/AbstractPolygon.java  Shape\n"
        "src/main/java/fx/Circle.java  Shape\n"
        "src/main/java/fx/Client.java  Shape\n"
    )
    # a fully qualified name in source (b/Sub.java: extends a.Outer); the class folder given explicitly
    code, out, _ = dx(capsys, "dependents", "src/main/java/a/Outer.java", "--classes", "target/classes", "--limit", "1")
    assert out.splitlines()[0] == "# src/main/java/a/Outer.java  dependents  2 file(s)  exact  cached"
    assert out.splitlines()[2:] == ["src/main/java/a/Near.java  Outer", "1 more file(s)"]
    assert len(RUNS) == 1


def test_dependents_classes_json_and_errors(repo_with_sources, capsys):
    import json

    code, out, _ = dx(capsys, "dependents", "src/main/java/fx/Util.java", "--classes", "--json")
    doc = json.loads(out)
    assert (doc["precision"], doc["count"], doc["dependents"]) == (
        "exact", 1, [{"path": "src/main/java/fx/Client.java", "types": ["Util"]}])
    code, out, err = dx(capsys, "dependents", "src/main/java/fx/Util.java", "--classes", "--depth", "2")
    assert (code, out, err) == (1, "", "dx: --classes answers depth 1 only\n")
    (repo_with_sources / "src" / "main" / "java" / "fx" / "New.java").write_text("package fx;\nclass New {}\n")
    code, out, err = dx(capsys, "dependents", "src/main/java/fx/New.java", "--classes")
    assert (code, out) == (1, "")
    assert err == ("dx: no compiled class of src/main/java/fx/New.java among the scanned classes;"
                   " build the project first or pass --classes\n")
    code, out, err = dx(capsys, "dependents", "src/main/java/fx/Util.java", "--classes", "nope")
    assert (code, err) == (1, "dx: --classes not found: nope\n")


def test_dependents_classes_without_classes_or_javap(repo_with_sources, capsys, monkeypatch):
    shutil.rmtree(repo_with_sources / "target")
    code, out, err = dx(capsys, "dependents", "src/main/java/fx/Util.java", "--classes")
    assert (code, out) == (1, "")
    assert err == (f"dx: no compiled classes found under {repo_with_sources.name};"
                   " build the project first or pass --classes\n")
    shutil.copytree(CANNED / "classes", repo_with_sources / "target" / "classes")
    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: None)
    code, out, err = dx(capsys, "dependents", "src/main/java/fx/Util.java", "--classes")
    assert err == f"dx: javap not found (tried {bytecode.JAVAP_TRIED}); it comes with the JDK\n"


def test_dependents_classes_maps_by_module_when_a_file_name_repeats(repo_with_sources, capsys):
    # the same fx/Shape.java in a second module: the class folder's module (the root) decides
    other = repo_with_sources / "other" / "src" / "main" / "java" / "fx"
    other.mkdir(parents=True)
    shutil.copy(SOURCES / "fx" / "Shape.java", other / "Shape.java")
    code, out, err = dx(capsys, "dependents", "src/main/java/fx/Shape.java", "--classes")
    assert (code, err) == (0, "")
    assert out.splitlines()[0] == "# src/main/java/fx/Shape.java  dependents  3 file(s)  exact  fresh"
    code, out, err = dx(capsys, "dependents", "other/src/main/java/fx/Shape.java", "--classes")
    assert (code, out) == (1, "")
    assert err.startswith("dx: no compiled class of other/src/main/java/fx/Shape.java")


@pytest.mark.parametrize("text, refs", [
    ("(Ljava/util/List<Lfx/Shape;>;)V", {"java/util/List", "fx/Shape"}),
    ("La/C<TT;>.D;", {"a/C", "a/C$D"}),
    ("<T:Ljava/lang/Object;U::La/I;>La/B<TT;>;La/J;", {"java/lang/Object", "a/I", "a/B", "a/J"}),
    ("<T:Ljava/lang/Object;>(TT;[[La/X;I)TT;^La/E;^TX;", {"java/lang/Object", "a/X", "a/E"}),
    ("Ljava/util/Map<+La/K;-La/V;*>;", {"java/util/Map", "a/K", "a/V"}),
    ("()V", set()),
    ("I", set()),
    ("a/B", None),
    ("LineNumberTable", None),
    ("Code", None),
    ("La/B;x", None),
    ("L/a;", None),
    ("La/B<>;", None),
])
def test_signature_refs(text, refs):
    assert bytecode.signature_refs(text) == refs
