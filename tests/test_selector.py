from pathlib import Path

import pytest

from dxit.java_outline import parse_java
from dxit.selector import find_members

SAMPLE = parse_java((Path(__file__).parent / "fixtures" / "Sample.java").read_bytes())


def starts(selector):
    return [m.start_line for m in find_members(SAMPLE, selector)]


def test_find_by_name_overloaded():
    assert starts("greet") == [20, 29]


def test_find_by_name_and_line():
    assert find_members(SAMPLE, "greet:29")[0].start_line == 29


def test_line_inside_body_selects_member():
    assert find_members(SAMPLE, "greet:30")[0].start_line == 29


def test_dotted_selector():
    assert starts("Shape.label") == [40]


def test_anonymous_run_is_not_found():
    assert starts("run") == [33]


def test_class_and_constructor_share_name():
    assert starts("Sample") == [8, 16]
    assert starts("Sample:16") == [16]
    assert starts("Sample:8") == [8]


def test_no_match_is_empty():
    assert starts("nope") == []
    assert starts("greet:3") == []


@pytest.mark.parametrize("bad", ["", "greet:x", ":5", "greet:"])
def test_malformed_selector_raises(bad):
    with pytest.raises(ValueError):
        find_members(SAMPLE, bad)
