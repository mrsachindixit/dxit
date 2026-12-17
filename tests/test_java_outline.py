from pathlib import Path

import pytest

from dxit.java_outline import parse_java
from dxit.model import Outline
from dxit.render import render_outline

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE_BYTES = (FIXTURES / "Sample.java").read_bytes()
BROKEN_BYTES = (FIXTURES / "Broken.java").read_bytes()
SAMPLE = parse_java(SAMPLE_BYTES)


def rows(o):
    return [(m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent) for m in o.members]


def test_sample_members_in_source_order():
    assert rows(SAMPLE) == [
        ("class", "Sample", 8, 59, 0, ""),
        ("field", "EMPTY", 9, 9, 1, "Sample"),
        ("field", "a", 10, 10, 1, "Sample"),
        ("field", "b", 10, 10, 1, "Sample"),
        ("initializer", "static", 12, 14, 1, "Sample"),
        ("constructor", "Sample", 16, 17, 1, "Sample"),
        ("method", "greet", 20, 27, 1, "Sample"),
        ("method", "greet", 29, 31, 1, "Sample"),
        ("method", "run", 33, 35, 1, "Sample"),
        ("interface", "Shape", 37, 43, 1, "Sample"),
        ("method", "area", 38, 38, 2, "Sample.Shape"),
        ("method", "label", 40, 42, 2, "Sample.Shape"),
        ("enum", "Color", 45, 51, 1, "Sample"),
        ("enum_constant", "RED", 46, 46, 2, "Sample.Color"),
        ("enum_constant", "GREEN", 46, 46, 2, "Sample.Color"),
        ("method", "pick", 48, 50, 2, "Sample.Color"),
        ("record", "Point", 53, 54, 1, "Sample"),
        ("annotation", "Tag", 56, 58, 1, "Sample"),
        ("method", "value", 57, 57, 2, "Sample.Tag"),
    ]


def test_sample_signatures():
    sig = {(m.name, m.start_line): m.signature for m in SAMPLE.members}
    assert sig[("Sample", 8)] == "public class Sample<T> implements Runnable"
    assert sig[("EMPTY", 9)] == "public static final String EMPTY"
    assert sig[("a", 10)] == "private int a"
    assert sig[("b", 10)] == "private int b"
    assert sig[("static", 12)] == "static {}"
    assert sig[("Sample", 16)] == "public Sample()"
    assert sig[("greet", 20)] == "@Deprecated public String greet(String name) throws IllegalStateException"
    assert sig[("greet", 29)] == "public String greet(String name, int times)"
    assert sig[("run", 33)] == "public void run()"
    assert sig[("Shape", 37)] == "interface Shape"
    assert sig[("label", 40)] == "default String label()"
    assert sig[("RED", 46)] == "RED"
    assert sig[("Point", 53)] == "record Point(int x, int y)"
    assert sig[("Tag", 56)] == "@interface Tag"


def test_javadoc_ranges():
    doc = {(m.name, m.start_line): (m.doc_start, m.doc_end) for m in SAMPLE.members}
    assert doc[("Sample", 8)] == (5, 7)
    assert doc[("greet", 20)] == (19, 19)
    assert doc[("greet", 29)] == (None, None)


def test_line_count_and_not_partial():
    assert SAMPLE.line_count == 59 and SAMPLE.partial is False


def test_broken_file_is_partial_and_keeps_good_members():
    o = parse_java(BROKEN_BYTES)
    assert o.partial is True
    assert "ok" in [m.name for m in o.members]


def test_crlf_gives_same_rows_as_lf():
    assert rows(parse_java(SAMPLE_BYTES.replace(b"\n", b"\r\n"))) == rows(SAMPLE)


def test_bom_and_invalid_utf8_do_not_crash():
    assert rows(parse_java(b"\xef\xbb\xbf" + SAMPLE_BYTES)) == rows(SAMPLE)
    parse_java(SAMPLE_BYTES.replace(b"init", b"in\xff\xfeit"))  # must not raise


def test_json_round_trip():
    assert Outline.from_json(SAMPLE.to_json()) == SAMPLE


@pytest.mark.parametrize("annotation", [
    "@Deprecated", '@Deprecated(since="9")', "@Deprecated(forRemoval = true)",
    '@Deprecated(since = "9", forRemoval = true)', "@java.lang.Deprecated", "@java.lang.Deprecated(since=\"9\")",
])
def test_every_deprecated_form_becomes_the_prefix(annotation):
    src = f"class A {{\n    {annotation}\n    public void m(int x) {{}}\n}}\n".encode()
    m = [x for x in parse_java(src).members if x.name == "m"][0]
    assert m.signature == "@Deprecated public void m(int x)"


def test_other_annotations_are_not_deprecated():
    src = b"class A {\n    @Override @SuppressWarnings(\"x\") @my.Deprecatedish\n    public void m() {}\n}\n"
    m = [x for x in parse_java(src).members if x.name == "m"][0]
    assert m.signature == "public void m()"


# Each fixture file and the complete outline dx prints for it.
CONSTRUCT_OUTLINES = {
    "Empty.java": "# F  0 lines  syntax  fresh\n",
    "NoTrailingNewline.java": (
        "# F  3 lines  syntax  fresh\n"
        "class A  L1-L3\n"
        "  int x  L2\n"
    ),
    "MultiLineSignature.java": (
        "# F  8 lines  syntax  fresh\n"
        "class A  L1-L8\n"
        "  public String join(String a, int b) throws Exception  L2-L7\n"
    ),
    "GenericMethod.java": (
        "# F  5 lines  syntax  fresh\n"
        "class A  L1-L5\n"
        "  public static <T extends Comparable<T>> T max(List<? extends T> items)  L2-L4\n"
    ),
    "ArrayField.java": (
        "# F  4 lines  syntax  fresh\n"
        "class A  L1-L4\n"
        "  int a[]  L2\n"
        "  int[] b  L3\n"
        "  int[] c[]  L3\n"
    ),
    "CompactRecord.java": (
        "# F  5 lines  syntax  fresh\n"
        "record R(int x, int y)  L1-L5\n"
        "  R  L2-L4\n"
    ),
    "InterfaceConstant.java": (
        "# F  4 lines  syntax  fresh\n"
        "interface I  L1-L4\n"
        "  int MAX  L2\n"
        "  void run()  L3\n"
    ),
    "EnumBodies.java": (
        "# F  7 lines  syntax  fresh\n"
        "enum E  L1-L7\n"
        "  A  L2-L4\n"
        "  B  L5\n"
        "  void f()  L6\n"
    ),
    "AnnotationElement.java": (
        "# F  4 lines  syntax  fresh\n"
        "@interface T  L1-L4\n"
        "  String value() default \"x\"  L2\n"
        "  int[] nums()  L3\n"
    ),
}


@pytest.mark.parametrize("name", sorted(CONSTRUCT_OUTLINES))
def test_construct_outline_is_exact(name):
    outline = parse_java((FIXTURES / name).read_bytes())
    assert render_outline("F", outline, "fresh") == CONSTRUCT_OUTLINES[name]


def test_empty_block_comment_is_not_javadoc():
    src = b"class A {\n    /**/\n    void m() {}\n}\n"
    m = [x for x in parse_java(src).members if x.name == "m"][0]
    assert (m.doc_start, m.doc_end) == (None, None)


def test_javadoc_still_found_when_it_is_the_next_comment():
    src = b"class A {\n    /** d */\n    void m() {}\n}\n"
    m = [x for x in parse_java(src).members if x.name == "m"][0]
    assert (m.doc_start, m.doc_end) == (2, 2)
