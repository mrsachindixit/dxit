import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from dxit.cli import main


STRINGS = """\
package org.lib;

public class Strings {
    private int hidden;

    public static boolean isBlank(String s) {
        return s == null;
    }

    static int helper() {
        return 1;
    }

    public static class Inner {
        public void run() {
        }
    }
}
"""
MATHS = """\
package org.lib.util;

public class Maths {
    public static int twice(int x) {
        return x * 2;
    }
}
"""
HIDDEN = """\
package org.lib;

class Hidden {
    public void leak() {
    }
}
"""
APP_A = "package app;\n\nimport org.lib.Strings;\nimport org.lib.Strings.Inner;\n\npublic class A {\n}\n"
APP_B = "package app;\n\nimport org.lib.util.*;\nimport java.util.List;\n\npublic class B {\n}\n"
APP_C = "package app;\n\nimport java.util.List;\nimport static java.lang.Math.max;\n\npublic class C {\n}\n"


def git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, env=env, check=True, capture_output=True)


REAL_GIT = [False]


@pytest.fixture(autouse=True)
def _real_git_only_in_slow_tests(request):
    """A test marked slow gets real `git init` and commits; the others get an empty .git folder."""
    REAL_GIT[0] = request.node.get_closest_marker("slow") is not None


def make_repo(root: Path, files: dict[str, str], commit: bool = True) -> Path:
    root.mkdir(parents=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    if not REAL_GIT[0]:
        (root / ".git").mkdir()
        return root
    git(root, "init", "-q")
    if commit:
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def lib(tmp_path):
    return make_repo(tmp_path / "lib", {
        "src/org/lib/Strings.java": STRINGS,
        "src/org/lib/Hidden.java": HIDDEN,
        "src/org/lib/util/Maths.java": MATHS,
    })


@pytest.fixture
def app(tmp_path, monkeypatch):
    root = make_repo(tmp_path / "app", {
        "src/app/A.java": APP_A, "src/app/B.java": APP_B, "src/app/C.java": APP_C,
    })
    monkeypatch.chdir(root)
    return root


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"  built  \d+\.\d\d s", "  built", cap.out), cap.err


def export(lib: Path, capsys, monkeypatch, *extra: str) -> Path:
    monkeypatch.chdir(lib)
    out = lib / "meta.json"
    code, _, err = dx(capsys, "export", "--out", str(out), *extra)
    assert (code, err) == (0, "")
    return out


def head(lib: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=lib, capture_output=True, text=True,
                          check=True).stdout.strip()


# --- dx export --------------------------------------------------------------


@pytest.mark.slow
def test_export_shape_and_output(lib, capsys, monkeypatch):
    monkeypatch.chdir(lib)
    code, out, err = dx(capsys, "export")
    assert (code, err) == (0, "")
    target = lib / ".dixit" / "export" / "dixit-metadata.json"
    rows = out.splitlines()
    assert rows[0].startswith("# lib  export  ")
    assert rows[0].endswith("  syntax  built")
    assert ".dixit/export/dixit-metadata.json" in rows[1]
    assert f"{target.stat().st_size} bytes" in out
    doc = json.loads(target.read_text(encoding="utf-8"))
    assert doc["format"] == 2
    assert doc["repo"] == "lib"
    assert doc["commit"] == head(lib)
    assert doc["generated"] and doc["tool_version"]
    d = next(x for x in doc["definitions"] if x["name"] == "isBlank")
    assert d == {
        "name": "isBlank", "kind": "method", "signature": "public static boolean isBlank(String s)",
        "container": "Strings", "path": "src/org/lib/Strings.java", "package": "org.lib",
        "start_line": 6, "end_line": 8,
    }
    t = next(x for x in doc["definitions"] if x["name"] == "Inner")
    assert t["fqn"] == "org.lib.Strings.Inner"
    assert "fqn" not in d
    text = target.read_text(encoding="utf-8")
    assert str(lib) not in text and lib.as_posix() not in text and "\\" not in text.replace("\\n", "")


def test_export_is_deterministic_apart_from_time(lib, capsys, monkeypatch):
    a = json.loads(export(lib, capsys, monkeypatch).read_text(encoding="utf-8"))
    b = json.loads(export(lib, capsys, monkeypatch).read_text(encoding="utf-8"))
    a.pop("generated"), b.pop("generated")
    assert a == b
    keys = [(d["path"], d["start_line"]) for d in a["definitions"]]
    assert keys == sorted(keys)
    raw = (lib / "meta.json").read_text(encoding="utf-8")
    from dxit.commands.share import render_metadata

    assert raw == render_metadata(json.loads(raw))
    assert list(json.loads(raw)) == sorted(json.loads(raw))


def test_export_without_git_commit(tmp_path, capsys, monkeypatch):
    root = make_repo(tmp_path / "fresh", {"A.java": "public class A {}\n"}, commit=False)
    doc = json.loads(export(root, capsys, monkeypatch).read_text(encoding="utf-8"))
    assert doc["commit"] is None


def test_export_public_only(lib, capsys, monkeypatch):
    doc = json.loads(export(lib, capsys, monkeypatch, "--public-only").read_text(encoding="utf-8"))
    names = {(d["container"], d["name"]) for d in doc["definitions"]}
    assert ("Strings", "isBlank") in names and ("Strings", "Inner") in names
    assert ("Strings.Inner", "run") in names and ("", "Maths") in names
    assert ("Strings", "hidden") not in names and ("Strings", "helper") not in names
    assert ("", "Hidden") not in names and ("Hidden", "leak") not in names


def test_export_public_only_prints_counts(lib, capsys, monkeypatch):
    monkeypatch.chdir(lib)
    _, full, _ = dx(capsys, "export", "--out", "full.json")
    _, pub, _ = dx(capsys, "export", "--out", "pub.json", "--public-only")
    n_full = int(re.search(r"export  (\d+) definitions", full).group(1))
    n_pub = int(re.search(r"export  (\d+) definitions", pub).group(1))
    assert n_pub < n_full
    assert (lib / "pub.json").stat().st_size < (lib / "full.json").stat().st_size


# --- dx import --------------------------------------------------------------


@pytest.mark.slow
def test_import_list_remove(lib, app, capsys, monkeypatch, tmp_path):
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    code, out, err = dx(capsys, "import", str(meta), "--as", "lib")
    assert (code, err) == (0, "")
    assert (app / ".dixit" / "imports" / "lib.json").read_bytes() == meta.read_bytes()
    assert (app / ".dixit" / ".gitignore").read_text() == "*\n"
    code, out, err = dx(capsys, "import", "--list")
    n = len(json.loads(meta.read_text(encoding="utf-8"))["definitions"])
    date = json.loads(meta.read_text(encoding="utf-8"))["generated"][:10]
    assert out == ("# app  imports  1 imported  syntax  fresh\n"
                   f"lib  @{head(lib)[:10]}  {n} definitions  {date}\n")
    code, out, err = dx(capsys, "import", "--remove", "lib")
    assert (code, err) == (0, "")
    assert not (app / ".dixit" / "imports" / "lib.json").exists()
    code, out, err = dx(capsys, "import", "--list")
    assert out.splitlines()[0].endswith("0 imported  syntax  fresh")
    code, out, err = dx(capsys, "import", "--remove", "lib")
    assert code == 1 and err == "dx: no imported repo named 'lib'\n"


def test_import_refuses_damaged_and_newer(app, capsys, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    code, out, err = dx(capsys, "import", str(bad), "--as", "x")
    assert code == 1 and err.endswith("is not a valid metadata file: not valid JSON\n") and out == ""
    bad.write_text(json.dumps({"format": 1, "repo": "r", "generated": "2026-01-01T00:00:00Z", "commit": None,
                               "definitions": [{"name": "A"}]}), encoding="utf-8")
    code, _, err = dx(capsys, "import", str(bad), "--as", "x")
    assert code == 1 and "definition 1 kind is not a string" in err
    bad.write_text(json.dumps({"format": 3, "definitions": []}), encoding="utf-8")
    code, _, err = dx(capsys, "import", str(bad), "--as", "x")
    assert code == 1 and "newer than this dx reads" in err
    assert not (app / ".dixit" / "imports" / "x.json").exists()


def test_import_argument_errors(lib, app, capsys, monkeypatch, tmp_path):
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    assert dx(capsys, "import", str(meta))[2] == "dx: import needs --as <name>\n"
    assert dx(capsys, "import", str(tmp_path / "none.json"), "--as", "x")[2].startswith("dx: file not found")
    assert dx(capsys, "import", "https://example.com/m.json", "--as", "x")[2].startswith(
        "dx: only local files can be imported")
    assert dx(capsys, "import", str(meta), "--as", "../x")[2].startswith("dx: not a usable name")
    assert dx(capsys, "import", str(meta), "--as", "all")[2].startswith("dx: not a usable name")
    assert dx(capsys, "import", str(meta), "--as", "a" * 65)[2].startswith("dx: not a usable name")
    assert dx(capsys, "import")[2].startswith("dx: import needs")


# --- dx def --repo ----------------------------------------------------------


@pytest.mark.slow
def test_def_without_repo_unchanged_and_repo_appends(lib, app, capsys, monkeypatch):
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "lib")
    code, out, err = dx(capsys, "def", "isBlank")
    assert code == 1 and err.startswith("dx: no definition named 'isBlank'")  # imports are not consulted
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "lib")
    assert (code, err) == (0, "")
    assert out == (
        "# def isBlank  0 definition(s) in 0 file(s)  + 1 in 1 imported repo(s)  syntax  cached\n"
        f"from lib @ {head(lib)[:10]}:\n"
        "lib:src/org/lib/Strings.java  Strings  public static boolean isBlank(String s)  L6-L8\n"
    )


def test_def_repo_all_and_qualifier_and_fqn(lib, app, capsys, monkeypatch, tmp_path):
    meta = export(lib, capsys, monkeypatch)
    other = make_repo(tmp_path / "other", {"X.java": "package o;\npublic class X {\n  public int isBlank() { return 0; }\n}\n"})
    monkeypatch.chdir(other)
    other_meta = other / "m.json"
    assert dx(capsys, "export", "--out", str(other_meta))[0] == 0
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "lib")
    dx(capsys, "import", str(other_meta), "--as", "other")
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "all", "--fqn")
    rows = out.splitlines()
    assert (code, err) == (0, "")
    assert rows[0] == "# def isBlank  0 definition(s) in 0 file(s)  + 2 in 2 imported repo(s)  syntax  built"
    assert rows[1].startswith("from lib @ ") and rows[1].endswith(":")
    assert rows[2].endswith("L6-L8  org.lib.Strings#isBlank")
    assert rows[3].startswith("from other @ ")
    assert rows[4] == "other:X.java  X  public int isBlank()  L3  o.X#isBlank"
    code, out, err = dx(capsys, "def", "Strings.isBlank", "--repo", "other")
    assert code == 1 and err.startswith("dx: no definition named 'Strings.isBlank'")
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "lib")
    assert "from other" not in out
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "nope")
    assert code == 1 and err == "dx: no imported repo named 'nope'\n"
    code, out, err = dx(capsys, "def", "Nothing", "--repo", "all")
    assert code == 1 and err.startswith("dx: no definition named 'Nothing'")


def test_def_repo_all_with_no_imports(app, capsys):
    code, out, err = dx(capsys, "def", "A", "--repo", "all")
    assert code == 0
    assert out.splitlines()[0].startswith("# def A  1 definition(s) in 1 file(s)  + 0 in 0 imported repo(s)  ")
    assert len(out.splitlines()) == 2


# --- dx repos ---------------------------------------------------------------


@pytest.mark.slow
def test_repos_and_uses(lib, app, capsys, monkeypatch):
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    n = len(json.loads(meta.read_text(encoding="utf-8"))["definitions"])
    dx(capsys, "import", str(meta), "--as", "lib")
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    assert out == (
        "# app  repos  1 imported  import-resolved  built\n"
        f"lib  @{head(lib)[:10]}  {n} definitions  used by 2 file(s) here\n"
    )
    code, out, err = dx(capsys, "repos", "--uses", "lib")
    assert out == (
        f"# app  repos --uses lib @{head(lib)[:10]}  2 file(s)  import-resolved  cached\n"
        "src/app/A.java  org.lib.Strings, org.lib.Strings.Inner\n"
        "src/app/B.java  org.lib.util.*\n"
    )


def test_repos_uses_caps_names_at_five(tmp_path, capsys, monkeypatch):
    types = "".join(f"public class T{i} {{}}\n" for i in range(7))
    lib = make_repo(tmp_path / "many", {f"p/T{i}.java": f"package p;\npublic class T{i} {{}}\n" for i in range(7)})
    app = make_repo(tmp_path / "user", {
        "U.java": "".join(f"import p.T{i};\n" for i in range(7)) + "class U {}\n"})
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "many")
    _, out, _ = dx(capsys, "repos", "--uses", "many")
    assert out.splitlines()[1] == "U.java  p.T0, p.T1, p.T2, p.T3, p.T4, +2 more"


def test_repos_no_imports(app, capsys):
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    assert out == (
        "# app  repos  0 imported  import-resolved  built\n"
        "no repos imported; add one with: dx import <metadata file> --as <name>\n"
    )
    code, out, err = dx(capsys, "repos", "--uses", "lib")
    assert code == 1 and err == "dx: no imported repo named 'lib'\n"


def test_repos_ignores_damaged_import_file(lib, app, capsys, monkeypatch):
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "lib")
    (app / ".dixit" / "imports" / "broken.json").write_text("{", encoding="utf-8")
    code, out, err = dx(capsys, "repos")
    assert code == 0 and "1 imported" in out.splitlines()[0]


# --- review round 1: untrusted files ----------------------------------------


def good_doc(**over) -> dict:
    doc = {"format": 1, "repo": "r", "commit": "abcdef1234", "dirty": False,
           "generated": "2026-11-27T10:00:00Z", "tool_version": "1",
           "definitions": [{"name": "A", "kind": "class", "signature": "public class A",
                            "container": "", "path": "src/A.java", "package": "p",
                            "start_line": 1, "end_line": 2, "fqn": "p.A"}]}
    doc.update(over)
    return doc


def put(tmp_path: Path, doc, name="m.json") -> Path:
    f = tmp_path / name
    f.write_text(json.dumps(doc), encoding="utf-8")
    return f


def with_def(**over) -> dict:
    d = good_doc()["definitions"][0]
    d.update(over)
    return good_doc(definitions=[d])


@pytest.mark.parametrize("doc, reason", [
    (with_def(signature="public \x1b[2J class A"), "definition 1 signature contains a control character"),
    (with_def(signature="public class A\nfrom fake @ 0000000000:"), "definition 1 signature contains a control character"),
    (with_def(signature="a\x9bb"), "definition 1 signature contains a control character"),
    (with_def(path="../../../etc/passwd"), "definition 1 path is not a relative path"),
    (with_def(path="/etc/passwd"), "definition 1 path is not a relative path"),
    (with_def(path="C:/x/A.java"), "definition 1 path is not a relative path"),
    (with_def(path="a\\b.java"), "definition 1 path is not a relative path"),
    (with_def(start_line=0), "definition 1 start_line is not a line number"),
    (with_def(start_line=5, end_line=2), "definition 1 ends before it starts"),
    (with_def(name="x" * 2001), "definition 1 name is longer than 2000 characters"),
    (good_doc(commit="zz\x1b[31m"), "commit contains a control character"),
    (good_doc(commit="xyz1234"), "commit is not 7 to 64 hex digits"),
    (good_doc(commit="abc"), "commit is not 7 to 64 hex digits"),
    (good_doc(repo="a\x1b[0m"), "repo contains a control character"),
    (good_doc(generated="yesterday"), "generated is not a date"),
])
def test_import_refuses_hostile_content(doc, reason, app, capsys, tmp_path):
    f = put(tmp_path, doc)
    code, out, err = dx(capsys, "import", str(f), "--as", "x")
    assert code == 1 and out == ""
    assert err.startswith(f"dx: {f} is not a valid metadata file: {reason}")
    assert "\x1b" not in err
    assert not (app / ".dixit" / "imports" / "x.json").exists()


HIDDEN_CHARS = ["\u200b", "\u200d", "\u200f", "\u202a", "\u202e", "\u2060", "\u2066", "\u2069", "\ufeff", "\u2028"]


@pytest.mark.parametrize("char", HIDDEN_CHARS, ids=lambda c: f"U+{ord(c):04X}")
def test_import_refuses_bidirectional_and_zero_width_characters(char, app, capsys, tmp_path):
    for doc, reason in [
        (with_def(signature=f"public class A{char}"), "definition 1 signature contains a control character"),
        (with_def(name=f"Na{char}me"), "definition 1 name contains a control character"),
        (good_doc(repo=f"re{char}po"), "repo contains a control character"),
    ]:
        f = put(tmp_path, doc)
        code, out, err = dx(capsys, "import", str(f), "--as", "x")
        assert code == 1 and out == ""
        assert err.startswith(f"dx: {f} is not a valid metadata file: {reason}")
        assert char not in err
    assert not (app / ".dixit" / "imports" / "x.json").exists()


def test_edge_characters_just_outside_the_ranges_are_accepted(app, capsys, tmp_path):
    for char in ["\u200a", "\u2010", "\u202f", "\u205f", "\u206a", "\u00e9"]:
        f = put(tmp_path, with_def(signature=f"public class A{char}"))
        assert dx(capsys, "import", str(f), "--as", "x")[0] == 0, hex(ord(char))


def test_a_planted_file_with_hidden_characters_is_skipped_on_load(app, capsys):
    folder = app / ".dixit" / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "evil.json").write_text(json.dumps(good_doc(repo="a\u202eb")), encoding="utf-8")
    code, out, err = dx(capsys, "repos")
    assert code == 0 and "skipped: evil: repo contains a control character" in out
    assert "\u202e" not in out


def test_import_accepts_short_and_missing_commit(app, capsys, tmp_path):
    assert dx(capsys, "import", str(put(tmp_path, good_doc(commit="abcdef1"))), "--as", "a")[0] == 0
    assert dx(capsys, "import", str(put(tmp_path, good_doc(commit=None))), "--as", "b")[0] == 0


def test_import_size_limits(app, capsys, tmp_path, monkeypatch):
    import dxit.imported as imported

    f = put(tmp_path, good_doc())
    monkeypatch.setattr(imported, "MAX_DEFINITIONS", 0)
    code, _, err = dx(capsys, "import", str(f), "--as", "x")
    assert code == 1 and "more than 0 definitions" in err
    monkeypatch.setattr(imported, "MAX_DEFINITIONS", 500_000)
    monkeypatch.setattr(imported, "MAX_FILE_BYTES", 100)
    code, _, err = dx(capsys, "import", str(f), "--as", "x")
    assert code == 1 and "file is larger than" in err


def test_deeply_nested_file_is_skipped_not_fatal(lib, app, capsys, monkeypatch):
    meta = export(lib, capsys, monkeypatch)
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "lib")
    folder = app / ".dixit" / "imports"
    (folder / "deep.json").write_text('{"format": 1, "x": ' + "[" * 200_000 + "]" * 200_000 + "}", encoding="utf-8")
    (folder / "evil.json").write_text(json.dumps(good_doc(commit="\x1b[31m")), encoding="utf-8")
    (folder / "all.json").write_text(json.dumps(good_doc()), encoding="utf-8")
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert rows[0].startswith("# app  repos  1 imported  ")
    assert rows[1:4] == ["skipped: all: not a usable name",
                         "skipped: deep: JSON is nested too deeply",
                         "skipped: evil: commit contains a control character"]
    assert rows[4].startswith("lib  @") and "\x1b" not in out
    code, out, err = dx(capsys, "import", "--list")
    assert out.splitlines()[1] == "skipped: all: not a usable name"
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "all")
    assert code == 0 and out.splitlines()[1] == "skipped: all: not a usable name"
    assert "from lib @" in out
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "deep")
    assert code == 1 and err == "dx: imported repo 'deep' is not usable: JSON is nested too deeply\n"
    code, out, err = dx(capsys, "repos", "--uses", "evil")
    assert code == 1 and "is not usable" in err


# --- review round 1: the public API -------------------------------------------

API = """\
package org.api;

import java.lang.annotation.*;

public class Api {
    @Deprecated
    public Api() {
    }

    @Deprecated(since = "3.0", forRemoval = false)
    public static int old(@Nullable(value = "(x)") int a) {
        return a;
    }

    protected int prot;

    int pkg;

    public enum Mode {
        ON,
        OFF;

        public void flip() {
        }

        void hidden() {
        }
    }

    interface Hook {
        void call();
    }

    public interface Callback {
        void done();

        int LIMIT = 3;

        class Nested {
            public void ok() {
            }
        }

        private void secret() {
        }
    }

    public @interface Marker {
        String value();
    }
}
"""
API_HIDDEN = "package org.api;\n\nclass Internal {\n    public void x() {\n    }\n}\n"


def exported_names(root: Path, capsys, monkeypatch, *extra) -> dict:
    doc = json.loads(export(root, capsys, monkeypatch, *extra).read_text(encoding="utf-8"))
    return {(d["container"], d["name"]): d for d in doc["definitions"]}


def test_public_only_public_api_rules(tmp_path, capsys, monkeypatch):
    root = make_repo(tmp_path / "api", {"src/org/api/Api.java": API, "src/org/api/Internal.java": API_HIDDEN})
    got = exported_names(root, capsys, monkeypatch, "--public-only")
    assert ("Api", "Api") in got                       # own-line @Deprecated before public
    assert got[("Api", "old")]["signature"] == "@Deprecated public static int old(int a)"
    assert ("Api", "prot") not in got and ("Api", "pkg") not in got
    assert ("Api.Mode", "ON") in got and ("Api.Mode", "OFF") in got      # enum constants
    assert ("Api.Mode", "flip") in got and ("Api.Mode", "hidden") not in got
    assert ("Api", "Hook") not in got and ("Api.Hook", "call") not in got  # package-private interface
    assert ("Api.Callback", "done") in got and ("Api.Callback", "LIMIT") in got  # implicitly public
    assert ("Api.Callback", "Nested") in got and ("Api.Callback.Nested", "ok") in got
    assert ("Api.Callback", "secret") not in got
    assert ("Api", "Marker") in got and ("Api.Marker", "value") in got
    assert ("", "Internal") not in got and ("Internal", "x") not in got
    full = exported_names(root, capsys, monkeypatch)
    assert ("Api", "pkg") in full and full[("Api", "old")]["signature"].count("(") == 1


def test_annotation_arguments_dropped_in_every_export(tmp_path, capsys, monkeypatch):
    from dxit.commands.share import strip_annotation_args

    assert strip_annotation_args('@A(x = "a)(b", y = \'(\') public void f()') == "@A public void f()"
    assert strip_annotation_args("@a.B ( 1 ) @C int x") == "@a.B @C int x"
    assert strip_annotation_args("public @interface Marker") == "public @interface Marker"
    root = make_repo(tmp_path / "api", {"src/org/api/Api.java": API})
    full = exported_names(root, capsys, monkeypatch)
    assert all("since" not in d["signature"] for d in full.values())


# --- review round 1: dirty tree, versions, names --------------------------------


@pytest.mark.slow
def test_export_dirty_tree(lib, app, capsys, monkeypatch):
    meta = export(lib, capsys, monkeypatch)
    assert json.loads(meta.read_text(encoding="utf-8"))["dirty"] is False  # untracked output is ignored
    monkeypatch.chdir(lib)
    (lib / "src/org/lib/util/Maths.java").write_text(MATHS + "// edit\n", encoding="utf-8", newline="\n")
    code, out, err = dx(capsys, "export", "--out", str(meta))
    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == f"working tree has uncommitted changes; recorded as {head(lib)[:10]}+dirty"
    assert json.loads(meta.read_text(encoding="utf-8"))["dirty"] is True
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "lib")
    assert f"lib  @{head(lib)[:10]}+dirty  " in dx(capsys, "import", "--list")[1]
    assert f"lib  @{head(lib)[:10]}+dirty  " in dx(capsys, "repos")[1]
    assert f"from lib @ {head(lib)[:10]}+dirty:" in dx(capsys, "def", "isBlank", "--repo", "lib")[1]


def test_unknown_commit_shows_date(tmp_path, app, capsys, monkeypatch):
    root = make_repo(tmp_path / "fresh", {"A.java": "package q;\npublic class A {}\n"}, commit=False)
    meta = export(root, capsys, monkeypatch)
    date = json.loads(meta.read_text(encoding="utf-8"))["generated"][:10]
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "fresh")
    assert f"fresh  @unknown ({date})  1 definition  {date}\n" in dx(capsys, "import", "--list")[1]
    assert f"fresh  @unknown ({date})  1 definition  used by 0 file(s) here\n" in dx(capsys, "repos")[1]
    assert f"repos --uses fresh @unknown ({date})  0 file(s)" in dx(capsys, "repos", "--uses", "fresh")[1]
    assert f"from fresh @ unknown ({date}):" in dx(capsys, "def", "A", "--repo", "fresh")[1]


def test_export_name_override(lib, capsys, monkeypatch):
    doc = json.loads(export(lib, capsys, monkeypatch, "--name", "commons").read_text(encoding="utf-8"))
    assert doc["repo"] == "commons"
    monkeypatch.chdir(lib)
    code, _, err = dx(capsys, "export", "--out", "x.json", "--name", "a\x1bb")
    assert code == 1 and err.startswith("dx: not a usable repo name")


# --- review round 1: crediting ------------------------------------------------------


def test_duplicate_fqn_marked_and_local_type_wins(tmp_path, capsys, monkeypatch):
    one = make_repo(tmp_path / "one", {"p/T.java": "package p;\npublic class T {\n  public void m() {}\n}\n",
                                       "p/U.java": "package p;\npublic class U {}\n"})
    two = make_repo(tmp_path / "two", {"p/T.java": "package p;\npublic class T {}\n"})
    m1, m2 = export(one, capsys, monkeypatch), export(two, capsys, monkeypatch)
    app = make_repo(tmp_path / "me", {
        "A.java": "import p.T;\nimport p.U;\nclass A {}\n",
        "p/U.java": "package p;\npublic class U {}\n"})
    monkeypatch.chdir(app)
    dx(capsys, "import", str(m1), "--as", "one")
    dx(capsys, "import", str(m2), "--as", "two")
    _, out, _ = dx(capsys, "def", "T", "--repo", "all", "--fqn")
    rows = out.splitlines()
    assert rows[2].endswith("p.T  (also in two)") and rows[4].endswith("p.T  (also in one)")
    _, out, _ = dx(capsys, "repos", "--uses", "one")
    assert out.splitlines()[1] == "A.java  p.T (also in two)"      # p.U is local, not credited
    _, out, _ = dx(capsys, "repos")
    assert out.count("used by 1 file(s) here") == 2


def test_static_import_of_nested_type_is_credited_to_it(tmp_path, capsys, monkeypatch):
    lib = make_repo(tmp_path / "l", {"p/Outer.java": "package p;\npublic class Outer {\n  public static class In {}\n}\n"})
    meta = export(lib, capsys, monkeypatch)
    app = make_repo(tmp_path / "me", {"A.java": "import static p.Outer.In;\nclass A {}\n"})
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "l")
    assert dx(capsys, "repos", "--uses", "l")[1].splitlines()[1] == "A.java  p.Outer.In"


def test_export_leaves_out_definitions_with_invisible_characters(tmp_path, app, capsys, monkeypatch):
    # U+200D is legal in a Java identifier, and dx import refuses it, so the definition is left out.
    source = "package p;\n\npublic class Clean {\n    public int a‍b;\n    public int fine;\n}\n"
    root = make_repo(tmp_path / "zw", {"p/Clean.java": source})
    monkeypatch.chdir(root)
    out_file = root / "meta.json"
    code, out, err = dx(capsys, "export", "--out", str(out_file))
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0].endswith("export  2 definitions  syntax  built")
    assert "left out: 1 definition(s) with control or invisible characters" in lines
    names = {d["name"] for d in json.loads(out_file.read_text(encoding="utf-8"))["definitions"]}
    assert names == {"Clean", "fine"}
    monkeypatch.chdir(app)
    code, _, err = dx(capsys, "import", str(out_file), "--as", "zw")
    assert (code, err) == (0, "")


# --- release tags ----------------------------------------------------------------


@pytest.mark.slow
def test_export_records_the_tag_of_the_commit_and_headers_show_it(lib, app, capsys, monkeypatch):
    git(lib, "tag", "v1.9.0")
    git(lib, "tag", "-a", "-m", "release", "v1.10.0")
    meta = export(lib, capsys, monkeypatch)
    doc = json.loads(meta.read_text(encoding="utf-8"))
    assert doc["tag"] == "v1.10.0"  # several tags: the highest version
    monkeypatch.chdir(app)
    dx(capsys, "import", str(meta), "--as", "lib")
    shown = f"v1.10.0 ({head(lib)[:10]})"
    assert f"lib  @{shown}  " in dx(capsys, "import", "--list")[1]
    assert f"lib  @{shown}  " in dx(capsys, "repos")[1]
    assert dx(capsys, "repos", "--uses", "lib")[1].startswith(f"# app  repos --uses lib @{shown}  2 file(s)  ")
    assert f"from lib @ {shown}:" in dx(capsys, "def", "isBlank", "--repo", "lib")[1]
    # a commit after the tag has none
    monkeypatch.chdir(lib)
    (lib / "src/org/lib/Extra.java").write_text("package org.lib;\npublic class Extra {}\n", encoding="utf-8")
    git(lib, "add", "-A")
    git(lib, "commit", "-q", "-m", "more")
    assert json.loads(export(lib, capsys, monkeypatch).read_text(encoding="utf-8"))["tag"] is None


def test_export_without_git_records_no_tag(lib, capsys, monkeypatch):
    assert json.loads(export(lib, capsys, monkeypatch).read_text(encoding="utf-8"))["tag"] is None


@pytest.mark.parametrize("decoration, tag", [
    ("HEAD -> main, tag: v1.9.0, tag: v1.10.0, origin/main\n", "v1.10.0"),
    ("tag: release-2026.11\n", "release-2026.11"),
    ("HEAD -> main\n", None),
    ("", None),
    ("tag: bad\x1bname\n", None),
    ("tag: " + "x" * 200 + "\n", None),
])
def test_tag_from_decoration(decoration, tag):
    from dxit.commands.share import tag_from_decoration

    assert tag_from_decoration(decoration) == tag


def test_import_reads_tag_and_files_without_it(app, capsys, tmp_path):
    from dxit.imported import parse_metadata

    plain = good_doc(format=2)
    assert parse_metadata(json.dumps(plain).encode()).label == "abcdef1234"
    tagged = good_doc(format=2, tag="v3.22.0")
    assert parse_metadata(json.dumps(tagged).encode()).label == "v3.22.0 (abcdef1234)"
    assert parse_metadata(json.dumps(good_doc(format=2, tag="v1", dirty=True)).encode()).label == "v1 (abcdef1234+dirty)"
    assert parse_metadata(json.dumps(good_doc(format=2, tag=None)).encode()).label == "abcdef1234"
    assert dx(capsys, "import", str(put(tmp_path, tagged)), "--as", "t")[0] == 0
    assert "t  @v3.22.0 (abcdef1234)  1 definition  2026-11-27" in dx(capsys, "import", "--list")[1]
    for bad in ("v1 x", "v1\x1b[2J", "-rf", "x" * 101, 3):
        code, out, err = dx(capsys, "import", str(put(tmp_path, good_doc(format=2, tag=bad))), "--as", "u")
        assert code == 1 and "is not a valid metadata file: tag is not a tag name" in err, bad
