"""The repository network beyond Maven (W5): `dx link --discover` reads the coordinates of Gradle, npm,
Python, Cargo and Go builds as data, links a repository upstream or downstream when one declares the
other's coordinates, and `dx repos` says on each edge whether the declared version or range holds the
checked-out version of the linked repository.

Every workspace is built in tmp_path: per ecosystem a library and an application that declares it. No
test here starts a process; a guard makes any attempt to start one fail.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from dxit.cli import main


def write_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    return root


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"built  \d+\.\d\d s", "built", cap.out), cap.err


@pytest.fixture
def no_process(monkeypatch):
    """Starting any process fails the test: build files are data, never run."""
    started: list = []

    def refuse(*a, **k):
        started.append(a)
        raise AssertionError(f"a process was started: {a!r}")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, refuse)
    monkeypatch.setattr(os, "system", refuse)
    return started


GRADLE = {
    "glib": {
        "settings.gradle": "rootProject.name = 'glib'\ninclude 'core', ':util'\n",
        "build.gradle": "// the library\nallprojects {\n    group = 'org.gx'\n    version = '2.1'\n}\n",
        "core/build.gradle": "dependencies {\n    implementation project(':util')\n}\n",
        "util/build.gradle": "\n",
    },
    "gapp": {
        "settings.gradle.kts": 'rootProject.name = "gapp"\n',
        "build.gradle.kts": ('group = "org.gx"\nversion = "1.0"\n'
                             'dependencies {\n'
                             '    implementation("org.gx:core:2.0")\n'
                             '    testImplementation(libs.gx.util)\n'
                             '    implementation(project(":x"))\n'
                             '    /* implementation("org.gx:glib:9.9") */\n'
                             '}\n'),
        "gradle/libs.versions.toml": ('[versions]\ngx = "2.+"\n\n[libraries]\n'
                                      'gx-util = { module = "org.gx:util", version.ref = "gx" }\n'),
    },
}
NPM = {
    "nlib": {
        "package.json": json.dumps({"name": "@acme/lib", "version": "1.3.0", "workspaces": ["packages/*"]}),
        "packages/util/package.json": json.dumps({"name": "@acme/util", "version": "1.3.0"}),
    },
    "napp": {
        "package.json": json.dumps({"name": "napp", "version": "0.1.0",
                                    "dependencies": {"@acme/lib": "^1.2.0", "left-pad": "1.0.0"},
                                    "devDependencies": {"@acme/util": ">=2 <3"}}),
    },
}
PYTHON = {
    "plib": {"pyproject.toml": '[project]\nname = "Acme_Lib"\nversion = "0.4.2"\n'},
    "papp": {"pyproject.toml": ('[project]\nname = "papp"\nversion = "1.0"\n'
                                'dependencies = ["acme.lib[extra] ~=0.5 ; python_version >= \'3.9\'", "requests"]\n'
                                '[project.optional-dependencies]\ndev = ["Acme-Lib>=0.4"]\n')},
}
CARGO = {
    "clib": {"Cargo.toml": '[package]\nname = "acme-core"\nversion = "0.9.1"\nedition = "2021"\n'},
    "capp": {"Cargo.toml": ('[package]\nname = "capp"\nversion = "0.1.0"\n\n[dependencies]\n'
                            'acme_core = { version = "0.8", path = "../clib" }\nserde = "1"\n')},
}
GO = {
    "golib": {"go.mod": "module example.com/acme/golib\n\ngo 1.22\n"},
    "goapp": {"go.mod": ("module example.com/acme/goapp\n\ngo 1.22\n\nrequire (\n"
                         "\texample.com/acme/golib v1.4.0\n\tgolang.org/x/text v0.3.0 // indirect\n)\n")},
}


@pytest.fixture
def eco(tmp_path):
    """Every ecosystem's pair side by side in one folder."""
    work = tmp_path / "eco"
    for group in (GRADLE, NPM, PYTHON, CARGO, GO):
        for name, files in group.items():
            write_repo(work / name, files)
    return work


# --- reading coordinates ------------------------------------------------------------------------


def coords(root):
    from dxit.coords import build_project

    p = build_project(root)
    return ([f"{c.kind} {c}" for c in p.artifacts], [f"{c.kind} {c} {c.scope}".rstrip() for c in p.dependencies],
            p.notes)


def test_gradle_coordinates(eco):
    assert coords(eco / "glib") == (["gradle org.gx:glib 2.1", "gradle org.gx:core 2.1", "gradle org.gx:util 2.1"],
                                    [], [])
    assert coords(eco / "gapp") == (["gradle org.gx:gapp 1.0"],
                                    ["gradle org.gx:core 2.0 implementation",
                                     "gradle org.gx:util 2.+ testImplementation"], [])


def test_npm_coordinates_with_workspaces(eco):
    assert coords(eco / "nlib") == (["npm @acme/lib 1.3.0", "npm @acme/util 1.3.0"], [], [])
    assert coords(eco / "napp") == (["npm napp 0.1.0"],
                                    ["npm @acme/lib ^1.2.0", "npm @acme/util >=2 <3 dev", "npm left-pad 1.0.0"], [])


def test_python_coordinates_normalise_names(eco):
    from dxit.coords import build_project

    assert coords(eco / "plib") == (["python Acme_Lib 0.4.2"], [], [])
    app = build_project(eco / "papp")
    assert [(d.key, d.version, d.scope) for d in app.dependencies] == [
        ("python:acme-lib", "~=0.5", ""), ("python:requests", "", "")]
    assert build_project(eco / "plib").artifacts[0].key == "python:acme-lib"


def test_cargo_and_go_coordinates(eco):
    assert coords(eco / "clib") == (["cargo acme-core 0.9.1"], [], [])
    assert coords(eco / "capp") == (["cargo capp 0.1.0"], ["cargo acme_core 0.8", "cargo serde 1"], [])
    assert coords(eco / "golib") == (["go example.com/acme/golib"], [], [])
    assert coords(eco / "goapp") == (["go example.com/acme/goapp"],
                                     ["go example.com/acme/golib v1.4.0", "go golang.org/x/text v0.3.0 indirect"], [])


def test_cargo_workspace_members_and_inherited_versions(tmp_path):
    root = write_repo(tmp_path / "ws", {
        "Cargo.toml": ('[workspace]\nmembers = ["crates/*"]\n[workspace.package]\nversion = "3.0.0"\n'
                       '[workspace.dependencies]\nacme-core = "0.9"\n'),
        "crates/a/Cargo.toml": ('[package]\nname = "a"\nversion.workspace = true\n'
                                '[dependencies]\nacme-core = { workspace = true }\nb = { path = "../b" }\n'),
        "crates/b/Cargo.toml": '[package]\nname = "b"\nversion = "1.0.0"\n[dev-dependencies]\nfoo = "2"\n',
    })
    assert coords(root) == (["cargo a 3.0.0", "cargo b 1.0.0"], ["cargo acme-core 0.9", "cargo foo 2 dev"], [])


# --- version ranges --------------------------------------------------------------------------------


@pytest.mark.parametrize("kind, declared, actual, verdict", [
    ("npm", "^1.2.0", "1.3.0", True), ("npm", "^1.2.0", "2.0.0", False), ("npm", "^0.2.3", "0.3.0", False),
    ("npm", "~1.2.3", "1.2.9", True), ("npm", "~1.2.3", "1.3.0", False), ("npm", "1.x", "1.9.9", True),
    ("npm", ">=2 <3", "1.3.0", False), ("npm", "1.0.0 - 2.0.0", "2.0.0", True), ("npm", "<1 || >=1.3", "1.3.0", True),
    ("npm", "*", "5.0.0", True), ("npm", "1.2.0", "1.3.0", False), ("npm", "file:../lib", "1.3.0", None),
    ("npm", "latest", "1.3.0", None), ("npm", "^1.2.0", "1.3.0-beta.1", None), ("npm", "workspace:*", "1.0.0", True),
    ("python", ">=0.4,<1.0", "0.4.2", True), ("python", "~=0.5", "0.4.2", False), ("python", "==0.4.*", "0.4.2", True),
    ("python", "!=0.4.2", "0.4.2", False), ("python", ">=0.4.0rc1", "0.4.2", None), ("python", "===0.4.2", "0.4.2", None),
    ("cargo", "0.8", "0.9.1", False), ("cargo", "0.9", "0.9.1", True), ("cargo", "1", "1.7.0", True),
    ("cargo", ">=1.2, <1.5", "1.4.0", True), ("cargo", "=1.2.3", "1.2.4", False), ("cargo", "1.*", "1.4.0", True),
    ("maven", "[1.0,2.0)", "1.1", True), ("maven", "[1.0,2.0)", "2.0", False), ("maven", "(,1.0]", "1.0", True),
    ("maven", "[1.5]", "1.5", True), ("gradle", "2.+", "2.1", True), ("gradle", "2.+", "3.0", False),
    ("gradle", "latest.release", "2.1", None), ("maven", "1.0", "1.1", "plain"), ("gradle", "1.0", "1.1", "plain"),
    ("go", "v1.4.0", "1.4.0", None),
])
def test_in_range(kind, declared, actual, verdict):
    from dxit.coords import in_range

    assert in_range(kind, declared, actual) == verdict


def test_evidence_says_whether_the_checkout_is_in_the_declared_range():
    from dxit.buildinfo import Coordinate
    from dxit.links import evidence

    lib = Coordinate("", "@acme/lib", "1.3.0", "", "npm")
    assert evidence(Coordinate("", "@acme/lib", "^1.2.0", "", "npm"), lib, "lib") == "npm: @acme/lib ^1.2.0 (lib is 1.3.0)"
    assert evidence(Coordinate("", "@acme/lib", "^2.0.0", "dev", "npm"), lib, "lib") == (
        "npm: @acme/lib ^2.0.0 dev (lib is 1.3.0, not in ^2.0.0)")
    assert evidence(Coordinate("", "@acme/lib", "1.3.0", "", "npm"), lib, "lib") == "npm: @acme/lib 1.3.0"
    assert evidence(Coordinate("", "@acme/lib", "git+https://x/y", "", "npm"), lib, "lib") == (
        "npm: @acme/lib git+https://x/y (lib is 1.3.0, declared git+https://x/y: not evaluated)")
    assert evidence(Coordinate("org.gx", "core", "2.0", "implementation", "gradle"),
                    Coordinate("org.gx", "core", "2.1"), "glib") == "gradle: org.gx:core 2.0 (glib is 2.1)"
    assert evidence(Coordinate("org.gx", "core", "2.0", "testImplementation", "gradle"),
                    Coordinate("org.gx", "core", "2.0"), "glib") == "gradle: org.gx:core 2.0 testImplementation"
    assert evidence(Coordinate("org.fx", "lib", "[2,3)"), Coordinate("org.fx", "lib", "1.1"), "lib") == (
        "pom: org.fx:lib [2,3) (lib is 1.1, not in [2,3))")


def test_a_gradle_build_and_a_maven_build_share_coordinates(tmp_path):
    """A Gradle repository that declares a Maven artifact is its downstream, and the other way round."""
    from dxit.coords import build_project
    from dxit.links import relation

    mlib = write_repo(tmp_path / "mlib", {"pom.xml": "<project><groupId>org.fx</groupId><artifactId>lib</artifactId>"
                                                     "<version>1.1</version></project>"})
    gapp = write_repo(tmp_path / "gapp", {"build.gradle": "group 'org.fx'\nversion '1'\ndependencies {\n"
                                                          "  api group: 'org.fx', name: 'lib', version: '1.1'\n}\n"})
    assert relation(build_project(gapp), build_project(mlib), "mlib", "gapp") == ("upstream", "gradle: org.fx:lib 1.1")


# --- dx link --discover ----------------------------------------------------------------------------------


def discover(monkeypatch, capsys, folder: Path) -> list[str]:
    monkeypatch.chdir(folder)
    code, out, err = dx(capsys, "link", "--discover", "..")
    assert (code, err) == (0, ""), err
    return out.splitlines()


def test_discover_gradle(eco, monkeypatch, capsys, no_process):
    rows = discover(monkeypatch, capsys, eco / "gapp")
    assert rows[0] == "# gapp  link --discover  1 linked  detected  fresh"
    assert "glib  upstream  gradle: org.gx:core 2.0 (glib is 2.1); gradle: org.gx:util 2.+ testImplementation (glib is 2.1)" in rows
    rows = discover(monkeypatch, capsys, eco / "glib")
    assert ("gapp  downstream  gradle: org.gx:core 2.0 (glib is 2.1); "
            "gradle: org.gx:util 2.+ testImplementation (glib is 2.1)") in rows


def test_discover_npm(eco, monkeypatch, capsys, no_process):
    rows = discover(monkeypatch, capsys, eco / "napp")
    assert "nlib  upstream  npm: @acme/lib ^1.2.0 (nlib is 1.3.0); npm: @acme/util >=2 <3 dev (nlib is 1.3.0, not in >=2 <3)" in rows
    assert rows[0] == "# napp  link --discover  1 linked  detected  fresh"


def test_discover_python(eco, monkeypatch, capsys, no_process):
    rows = discover(monkeypatch, capsys, eco / "plib")
    assert "papp  downstream  python: acme.lib ~=0.5 (plib is 0.4.2, not in ~=0.5)" in rows


def test_discover_cargo_and_go(eco, monkeypatch, capsys, no_process):
    assert "clib  upstream  cargo: acme_core 0.8 (clib is 0.9.1, not in 0.8)" in discover(monkeypatch, capsys, eco / "capp")
    rows = discover(monkeypatch, capsys, eco / "goapp")
    assert "golib  upstream  go: example.com/acme/golib v1.4.0" in rows
    assert rows[0] == "# goapp  link --discover  1 linked  detected  fresh"


def test_discover_lists_the_unrelated_and_those_without_coordinates(eco, monkeypatch, capsys, no_process):
    write_repo(eco / "plain", {".git/HEAD": "ref: refs/heads/main\n"})
    rows = discover(monkeypatch, capsys, eco / "capp")
    assert rows[-2:] == ["not related: gapp, glib, goapp, golib, napp, nlib, papp, plib",
                         "no build coordinates (link by hand): plain"]


def test_discover_without_coordinates_here(eco, monkeypatch, capsys):
    write_repo(eco / "plain", {"build.gradle": "\n"})
    monkeypatch.chdir(eco / "plain")
    code, out, err = dx(capsys, "link", "--discover", "..")
    assert code == 1 and err.startswith("dx: this repository has no build coordinates")


def test_link_by_hand_shows_the_ecosystem_evidence(eco, monkeypatch, capsys):
    monkeypatch.chdir(eco / "napp")
    code, out, err = dx(capsys, "link", "../nlib")
    assert out.splitlines()[1].startswith("nlib  upstream  npm: @acme/lib ^1.2.0 (nlib is 1.3.0)")


# --- dx repos: the skew on each edge ----------------------------------------------------------------------


def test_repos_edges_carry_the_skew(eco, monkeypatch, capsys, no_process):
    for app, lib in (("napp", "nlib"), ("capp", "clib"), ("papp", "plib"), ("goapp", "golib"), ("gapp", "glib")):
        monkeypatch.chdir(eco / app)
        assert dx(capsys, "link", f"../{lib}")[0] == 0
    expected = {
        "napp": "napp declares nlib: npm: @acme/lib ^1.2.0 (nlib is 1.3.0); "
                "npm: @acme/util >=2 <3 dev (nlib is 1.3.0, not in >=2 <3)  no code use",
        "capp": "capp declares clib: cargo: acme_core 0.8 (clib is 0.9.1, not in 0.8)  no code use",
        "papp": "papp declares plib: python: acme.lib ~=0.5 (plib is 0.4.2, not in ~=0.5)  no code use",
        "goapp": "goapp declares golib: go: example.com/acme/golib v1.4.0  no code use",
        "gapp": "gapp declares glib: gradle: org.gx:core 2.0 (glib is 2.1); "
                "gradle: org.gx:util 2.+ testImplementation (glib is 2.1)  no code use",
    }
    for app, line in expected.items():
        monkeypatch.chdir(eco / app)
        code, out, err = dx(capsys, "repos")
        assert (code, err) == (0, "")
        assert line in out.splitlines(), out


# --- untrusted build files ------------------------------------------------------------------------------


def test_shell_text_in_build_files_is_data(tmp_path, monkeypatch, capsys, no_process):
    work = tmp_path / "w"
    write_repo(work / "lib", {"package.json": json.dumps({"name": "lib", "version": "1.0.0", "scripts": {
        "preinstall": "touch pwned && echo $HOME > pwned"}})})
    write_repo(work / "app", {
        "package.json": json.dumps({"name": "app", "dependencies": {"lib": "$(touch pwned)", "x": "`touch pwned`"}}),
        "build.gradle": ("group = 'g'\nexec { commandLine 'sh', '-c', 'touch pwned' }\n"
                         "dependencies { implementation \"g:lib:${'$'}(touch pwned)\" }\n"),
        "go.mod": "module app // $(touch pwned)\nrequire lib v1; touch pwned\n",
        "pyproject.toml": '[project]\nname = "app"\ndependencies = ["lib; os.system(\'touch pwned\')"]\n',
        "Cargo.toml": '[package]\nname = "app"\nbuild = "build.rs"\n[dependencies]\nlib = { git = "https://attacker.invalid" }\n',
    })
    rows = discover(monkeypatch, capsys, work / "app")
    assert "lib  upstream  npm: lib $(touch pwned) (lib is 1.0.0, declared $(touch pwned): not evaluated)" in rows
    assert not list(tmp_path.rglob("pwned"))


@pytest.mark.parametrize("file, text, note", [
    ("package.json", "{not json", "package.json is not valid JSON; not read"),
    ("package.json", "[1, 2]", "package.json is not a JSON object; not read"),
    ("package.json", "[" * 100000 + "]" * 100000, "package.json is not valid JSON; not read"),
    ("package.json", '{"a":' * 500 + '1' + '}' * 500, "package.json is not valid JSON; not read"),
    ("pyproject.toml", "[project\nname = ", "pyproject.toml is not valid TOML; not read"),
    ("Cargo.toml", "[package]\nname = 1\nname = 2\n", "Cargo.toml is not valid TOML; not read"),
    ("go.mod", "\xff\xfe module", None),
])
def test_malformed_build_files_are_skipped_with_a_note(tmp_path, file, text, note, monkeypatch, capsys, no_process):
    from dxit.coords import build_project

    root = write_repo(tmp_path / "bad", {file: text})
    project = build_project(root)
    if note is None:
        assert project is None or not project.artifacts
    else:
        assert project is not None and note in project.notes
    write_repo(tmp_path / "app", {"package.json": json.dumps({"name": "app", "dependencies": {"x": "1"}})})
    rows = discover(monkeypatch, capsys, tmp_path / "app")
    if note is not None:
        assert f"note: bad: {note}" in rows


def test_a_huge_build_file_is_not_read(tmp_path, no_process):
    from dxit.coords import MAX_FILE_BYTES, build_project

    root = write_repo(tmp_path / "big", {"go.mod": "module big\n"})
    (root / "package.json").write_bytes(b'{"name": "big", "x": "' + b"a" * MAX_FILE_BYTES + b'"}')
    (root / "build.gradle").write_bytes(b"group = 'g'\n" + b"// " * (MAX_FILE_BYTES // 3 + 10))
    project = build_project(root)
    assert [str(a) for a in project.artifacts] == ["big"]
    assert f"package.json is larger than {MAX_FILE_BYTES // 1024} KB; not read" in project.notes
    assert f"build.gradle is larger than {MAX_FILE_BYTES // 1024} KB; not read" in project.notes


def test_workspace_patterns_never_leave_the_repository(tmp_path, no_process):
    from dxit.coords import build_project

    write_repo(tmp_path / "outside", {"package.json": json.dumps({"name": "secret", "version": "1"})})
    root = write_repo(tmp_path / "repo", {
        "package.json": json.dumps({"name": "r", "workspaces": ["../*", "/abs/*", "C:/x/*"]}),
        "pyproject.toml": '[project]\nname = "r"\n[tool.uv.workspace]\nmembers = ["../outside"]\n',
        "Cargo.toml": '[workspace]\nmembers = ["../outside"]\n',
        "go.work": "go 1.22\nuse ../outside\n",
    })
    project = build_project(root)
    assert "secret" not in [a.artifact for a in project.artifacts]
    assert any("leaves the repository" in n for n in project.notes)


def test_a_value_with_control_characters_is_shown_as_invalid(tmp_path):
    from dxit.coords import build_project

    root = write_repo(tmp_path / "r", {"package.json": json.dumps({"name": "r\u202egnp", "version": "1\n2"})})
    assert [(a.artifact, a.version) for a in build_project(root).artifacts] == [("<invalid>", "<invalid>")]


def test_too_many_dependencies_are_cut(tmp_path):
    from dxit.coords import MAX_COORDINATES, build_project

    deps = {f"p{i}": "1" for i in range(MAX_COORDINATES + 50)}
    root = write_repo(tmp_path / "r", {"package.json": json.dumps({"name": "r", "dependencies": deps})})
    project = build_project(root)
    assert len(project.dependencies) == MAX_COORDINATES
    assert any("only the first" in n for n in project.notes)
