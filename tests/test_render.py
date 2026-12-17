from pathlib import Path

from tests.conftest import EXPECTED_OUTLINE

from dxit.java_outline import parse_java
from dxit.render import render_candidates, render_outline, render_slice
from dxit.selector import find_members

SAMPLE_BYTES = (Path(__file__).parent / "fixtures" / "Sample.java").read_bytes()
SAMPLE = parse_java(SAMPLE_BYTES)
LINES = SAMPLE_BYTES.decode("utf-8").split("\n")[:-1]


def member(selector):
    return find_members(SAMPLE, selector)[0]


def test_render_outline_exact():
    assert render_outline("P", SAMPLE, "fresh") == EXPECTED_OUTLINE


def test_render_outline_partial_flag():
    from dataclasses import replace

    out = render_outline("P", replace(SAMPLE, partial=True), "cached")
    assert out.splitlines()[0] == "# P  59 lines  syntax  cached  partial"


def test_render_slice_exact():
    out = render_slice("P", "greet:29", member("greet:29"), LINES, "fresh", False)
    assert out == (
        "# P  greet:29  L29-L31  syntax  fresh\n"
        "29\t    public String greet(String name, int times) {\n"
        "30\t        return name;\n"
        "31\t    }\n"
    )


def test_render_slice_header_shows_doc():
    out = render_slice("P", "greet:20", member("greet:20"), LINES, "fresh", False)
    first, second = out.split("\n")[:2]
    assert first.endswith("  doc:L19")
    assert second.startswith("20\t")


def test_render_slice_header_multiline_doc():
    out = render_slice("P", "Sample:8", member("Sample:8"), LINES, "fresh", False)
    assert out.split("\n")[0].endswith("  doc:L5-L7")


def test_render_slice_with_doc():
    out = render_slice("P", "greet:20", member("greet:20"), LINES, "fresh", True)
    lines = out.split("\n")
    assert lines[0].endswith("  doc:L19")
    assert lines[1] == "19\t    /** Doc for greet. */"


def test_render_candidates_exact():
    out = render_candidates("P", "greet", find_members(SAMPLE, "greet"), "fresh")
    assert out == (
        "# P  greet  2 candidates  syntax  fresh\n"
        "greet:20  @Deprecated public String greet(String name) throws IllegalStateException  L20-L27\n"
        "greet:29  public String greet(String name, int times)  L29-L31\n"
    )
