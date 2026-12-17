"""The Markdown outline (dxit.markdown_outline) against hand-written gold: ATX and setext headings,
fenced code blocks, front matter, and the outline/slice/at commands on a .md file."""

import shutil
from pathlib import Path

import pytest

from dxit.cli import main
from dxit.languages import language_of, syntax_tree
from dxit.markdown_outline import parse_markdown
from dxit.render import render_outline

ROOT = Path(__file__).parent.parent
FIXTURE = Path(__file__).parent / "fixtures" / "markdown" / "sample.md"

GOLD = [
    ("section", "Title", "# Title", 5, 24, 0, ""),
    ("section", "Installation", "## Installation", 9, 24, 1, "Title"),
    ("section", "Step one", "### Step one", 13, 24, 2, "Title.Installation"),
    ("section", "Usage", "Usage", 25, 33, 0, ""),
    ("section", "Details", "### Details", 30, 33, 2, "Usage"),
    ("section", "End", "# End", 34, 34, 0, ""),
]


def rows(data: bytes) -> list[tuple]:
    o = parse_markdown(data)
    assert not o.partial
    return [(m.kind, m.name, m.signature, m.start_line, m.end_line, m.depth, m.parent) for m in o.members]


def test_outline_matches_hand_written_gold():
    assert rows(FIXTURE.read_bytes()) == GOLD


def test_outline_text_of_the_fixture():
    outline = parse_markdown(FIXTURE.read_bytes())
    expected = "\n".join([
        "# sample.md  34 lines  syntax  fresh",
        "# Title  L5-L24",
        "  ## Installation  L9-L24",
        "    ### Step one  L13-L24",
        "Usage  L25-L33",
        "    ### Details  L30-L33",
        "# End  L34",
    ]) + "\n"
    assert render_outline("sample.md", outline, "fresh") == expected


def test_fenced_code_blocks_are_never_headings():
    src = b"# Real\n\n```\n# code\n```\n\n~~~\n## also code\n~~~\n\n# After\n"
    assert rows(src) == [("section", "Real", "# Real", 1, 10, 0, ""),
                         ("section", "After", "# After", 11, 11, 0, "")]


def test_setext_headings_and_levels():
    src = b"Top\n===\n\nMid\n---\n\nDeep\n"
    assert rows(src) == [("section", "Top", "Top", 1, 7, 0, ""),
                         ("section", "Mid", "Mid", 4, 7, 1, "Top")]
    # a `---` line on its own (no text above) is not a heading
    assert rows(b"a\n\n---\n\nb\n") == []


def test_front_matter_is_skipped():
    src = b"---\ntitle: x\n# not a heading\n---\n\n# Real\n"
    assert rows(src) == [("section", "Real", "# Real", 6, 6, 0, "")]


def test_atx_requires_a_space_and_strips_trailing_hashes():
    assert rows(b"#Heading\n\n# H ##\n") == [("section", "H", "# H ##", 3, 3, 0, "")]
    assert rows(b"####### seven\n") == []


def test_empty_bom_and_crlf():
    assert parse_markdown(b"").members == () and parse_markdown(b"").line_count == 0
    o = parse_markdown(b"\xef\xbb\xbf# A\r\n\r\ntext\r\n")
    assert [(m.name, m.start_line, m.end_line) for m in o.members] == [("A", 1, 3)]


def test_registration_and_no_syntax_tree():
    assert language_of("x.md") == "markdown" and language_of("x.markdown") == "markdown"
    assert syntax_tree("x.md", b"# A\n") is None  # Markdown has no syntax tree: post-edit check skips it


# --- the commands on a .md file -------------------------------------------------------------------

def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def mdrepo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    shutil.copy(FIXTURE, tmp_path / "sample.md")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_outline_command_on_markdown(mdrepo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.md")
    assert code == 0
    assert out.splitlines()[0] == "# sample.md  34 lines  syntax  fresh"
    assert out.splitlines()[1] == "# Title  L5-L24"


def test_slice_and_at_on_markdown(mdrepo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.md", "Title.Installation.Step one")
    assert code == 0
    assert out.splitlines()[0] == "# sample.md  Title.Installation.Step one  L13-L24  syntax  fresh"
    assert out.splitlines()[1] == "13\t### Step one"
    code, out, _ = dx(capsys, "at", "sample.md:28")
    assert out.splitlines() == ["# sample.md  line 28  syntax  cached", "Usage  L25-L33"]
