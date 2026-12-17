import pytest

from dxit.cli import main
from dxit.common import DxError

P = "src/Sample.java"
CLASS = "public class Sample<T> implements Runnable  L8-L59"
GREET1 = "@Deprecated public String greet(String name) throws IllegalStateException  L20-L27"


def dx(capsys, tmp_repo, monkeypatch, *argv):
    monkeypatch.chdir(tmp_repo)
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def body(out):
    """The output without its header line (the origin field varies with the cache)."""
    return out.split("\n", 1)[1]


def header(out):
    return out.split("\n", 1)[0].rsplit("  ", 1)[0]  # drop the origin


def test_at_line_in_method(capsys, tmp_repo, monkeypatch):
    code, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:30")
    assert code == 0
    assert out.startswith(f"# {P}  line 30  syntax  ")
    assert body(out) == f"{CLASS}\n  public String greet(String name, int times)  L29-L31\n"


def test_at_two_argument_form(capsys, tmp_repo, monkeypatch):
    _, a, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:30")
    _, b, _ = dx(capsys, tmp_repo, monkeypatch, "at", P, "30")
    assert body(a) == body(b)


def test_at_line_in_nested_interface_method(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:41")
    assert body(out) == f"{CLASS}\n  interface Shape  L37-L43\n    default String label()  L40-L42\n"


def test_at_field_line(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:9")
    assert body(out) == f"{CLASS}\n  public static final String EMPTY  L9\n"


def test_at_inside_anonymous_class(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:23")
    assert body(out) == f"{CLASS}\n  {GREET1}\n"


def test_at_import_line_has_no_member(capsys, tmp_repo, monkeypatch):
    code, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:3")
    assert code == 0
    assert body(out) == f"no member contains line 3\nafter: {CLASS}\n"


def test_at_between_top_level_types_gives_before_and_after(capsys, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    src = "class A {\n}\n\n// note\n\nclass B {\n}\n"
    (tmp_path / "Two.java").write_text(src, encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)
    assert main(["at", "Two.java:4"]) == 0
    out = capsys.readouterr().out
    assert body(out) == "no member contains line 4\nbefore: class A  L1-L2\nafter: class B  L6-L7\n"


def test_at_line_past_the_end(capsys, tmp_repo, monkeypatch):
    code, out, err = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:60")
    assert (code, out) == (1, "")
    assert err == f"dx: line 60 is outside {P} (59 lines)\n"


def test_at_zero_is_outside(capsys, tmp_repo, monkeypatch):
    code, _, err = dx(capsys, tmp_repo, monkeypatch, "at", P, "0")
    assert code == 1
    assert err == f"dx: line 0 is outside {P} (59 lines)\n"


def test_at_not_a_number(capsys, tmp_repo, monkeypatch):
    code, _, err = dx(capsys, tmp_repo, monkeypatch, "at", P, "abc")
    assert code == 1
    assert err == "dx: 'abc' is not a line number\n"


def test_at_missing_line_is_an_error(capsys, tmp_repo, monkeypatch):
    code, _, err = dx(capsys, tmp_repo, monkeypatch, "at", P)
    assert code == 1 and err.startswith("dx: missing line number")


def test_at_windows_drive_path(capsys, tmp_repo):
    # absolute path (with a drive colon on Windows) plus :LINE splits on the last colon
    code = main(["at", f"{tmp_repo / 'src' / 'Sample.java'}:9"])
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0].startswith(f"# {P}  line 9  syntax  ")


def test_where_overloaded_name(capsys, tmp_repo, monkeypatch):
    code, out, _ = dx(capsys, tmp_repo, monkeypatch, "where", P, "greet")
    assert code == 0
    assert header(out) == f"# {P}  greet  2 matches  syntax"
    assert body(out) == (
        f"greet:20  {GREET1}  doc:L19\n"
        "greet:29  public String greet(String name, int times)  L29-L31\n"
    )


def test_where_with_line_and_javadoc_has_no_body(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "where", P, "greet:29")
    assert body(out) == "greet:29  public String greet(String name, int times)  L29-L31\n"
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "where", P, "Sample:8")
    assert header(out) == f"# {P}  Sample:8  1 match  syntax"
    assert body(out) == f"Sample:8  {CLASS}  doc:L5-L7\n"


def test_where_dotted_selector(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "where", P, "Shape.label")
    assert header(out) == f"# {P}  Shape.label  1 match  syntax"
    assert body(out) == "label:40  default String label()  L40-L42\n"


def test_where_missing_name(capsys, tmp_repo, monkeypatch):
    code, out, err = dx(capsys, tmp_repo, monkeypatch, "where", P, "nope")
    assert (code, out) == (1, "")
    assert err == f"dx: no member 'nope' in {P} (try: dx outline {P})\n"


def test_at_first_and_last_line_of_a_member(capsys, tmp_repo, monkeypatch):
    for n in (20, 21, 27):
        _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:{n}")
        assert body(out) == f"{CLASS}\n  {GREET1}\n"
    for n in (8, 59):  # first and last line of the file's type; 59 is the last valid line
        _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:{n}")
        assert body(out) == f"{CLASS}\n"


def test_at_blank_line_between_members_of_a_class(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:28")
    assert body(out) == f"{CLASS}\n"


def test_at_javadoc_line_of_a_method(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:19")
    assert body(out) == f"{CLASS}\ndoc of: {GREET1}\n"


def test_at_javadoc_line_of_the_class(capsys, tmp_repo, monkeypatch):
    _, out, _ = dx(capsys, tmp_repo, monkeypatch, "at", f"{P}:6")
    assert body(out) == f"no member contains line 6\ndoc of: {CLASS}\nafter: {CLASS}\n"


def test_at_before_names_the_top_level_type_not_its_nested_member(capsys, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    src = "class A { void f() {} }\n\n\nclass B { }\n"
    (tmp_path / "T.java").write_text(src, encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)
    assert main(["at", "T.java:3"]) == 0
    out = capsys.readouterr().out
    assert body(out) == "no member contains line 3\nbefore: class A  L1\nafter: class B  L4\n"


def test_split_target_keeps_the_drive_colon():
    from dxit.commands.lookup import _split_target

    assert _split_target("C:\\x\\Foo.java:12", None) == ("C:\\x\\Foo.java", "12")
    assert _split_target("C:\\x\\Foo.java", "12") == ("C:\\x\\Foo.java", "12")
    with pytest.raises(DxError):
        _split_target("C:\\x\\Foo.java", None)
