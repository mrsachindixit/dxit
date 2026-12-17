import json

import pytest

from dxit import buildinfo
from dxit.cli import main


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    (p / ".git").mkdir()
    return p


def write(base, rel, text=""):
    f = base / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8", newline="\n")


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def section(out, name):
    """Lines of a top-level section (header line `name...`) up to the next unindented line."""
    lines = out.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(name))
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith("  ")), len(lines))
    return lines[start:end]


def test_empty_folder(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (None, False))
    code, out, err = dx(capsys, "commands", str(proj))
    assert (code, err) == (0, "")
    assert out == "# proj  commands  0 build systems  detected  fresh\ntools:\n  git  missing\n"


def test_maven_plain(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (f"/bin/{name}", True))
    write(proj, "pom.xml", "<project>\n  <build>\n    <plugins>\n      <plugin><artifactId>maven-checkstyle-plugin</artifactId></plugin>\n    </plugins>\n  </build>\n</project>\n")
    code, out, _ = dx(capsys, "commands", str(proj))
    assert code == 0
    assert out == (
        "# proj  commands  1 build system  detected  fresh\n"
        "maven  pom.xml\n"
        "  build  mvn -q -DskipTests package  [pom.xml, convention]\n"
        "  test  mvn -q test  [pom.xml, convention]\n"
        "  test-one  mvn -q -Dtest=<Class>#<method> test  [pom.xml, convention]\n"
        '    note: in PowerShell quote the -Dtest value: "-Dtest=<Class>#<method>"\n'
        "  lint  mvn -q checkstyle:check  [pom.xml:4, detected]\n"
        "tools:\n"
        "  mvn  found  /bin/mvn\n"
        "  java  found  /bin/java\n"
        "  git  found  /bin/git\n"
    )


def test_maven_wrapper_and_ci(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (None, False))
    write(proj, "pom.xml", "<project/>\n")
    write(proj, "mvnw", "#!/bin/sh\n")
    write(
        proj,
        ".github/workflows/ci.yml",
        "jobs:\n  b:\n    steps:\n      - run: ./mvnw -q verify\n      - run: echo hello\n"
        "      - run: |\n          npm ci\n          mvn test\n",
    )
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "  build  ./mvnw -q -DskipTests package  [pom.xml, convention]\n" in out
    assert "  note: on Windows cmd.exe use mvnw.cmd (./mvnw works in PowerShell and POSIX shells)\n" in out
    assert section(out, "ci:") == [
        "ci:",
        "  .github/workflows/ci.yml:4  run: ./mvnw -q verify",
        "  .github/workflows/ci.yml:8  run: mvn test",
    ]
    assert "  mvn  missing\n" not in out  # the wrapper replaces mvn
    assert "  java  missing\n" in out


def test_gradle_wrapper(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (None, False))
    write(proj, "build.gradle", "plugins {\n  id 'java'\n  id 'checkstyle'\n}\n")
    write(proj, "gradlew", "")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "gradle") == [
        "gradle  build.gradle",
        "  build  ./gradlew build -x test  [build.gradle, convention]",
        "  test  ./gradlew test  [build.gradle, convention]",
        "  test-one  ./gradlew test --tests <Class>.<method>  [build.gradle, convention]",
        "  lint  ./gradlew checkstyleMain  [build.gradle:3, detected]",
        "  note: on Windows cmd.exe use gradlew.bat (./gradlew works in PowerShell and POSIX shells)",
    ]


def test_npm_scripts_and_runner(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (None, False))
    write(
        proj,
        "package.json",
        '{\n  "scripts": {\n    "build": "tsc",\n    "test": "jest",\n    "lint": "eslint ."\n  },\n'
        '  "devDependencies": {\n    "jest": "^29"\n  }\n}\n',
    )
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "npm") == [
        "npm  package.json",
        "  build  npm run build  [package.json:3, detected]",
        "  test  npm test  [package.json:4, detected]",
        "  test-one  npx jest <file> -t <name>  [package.json:8, convention]",
        "  lint  npm run lint  [package.json:5, detected]",
    ]
    write(proj, "pnpm-lock.yaml", "")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "  build  pnpm run build  [package.json:3, detected]\n" in out
    assert "  test  pnpm test  [package.json:4, detected]\n" in out


def test_npm_without_scripts_prints_no_actions(proj, capsys):
    write(proj, "package.json", '{"name": "x"}\n')
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "npm") == ["npm  package.json"]


def test_python_uv_pytest_ruff(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (None, False))
    write(proj, "pyproject.toml", '[project]\nname = "x"\n[project.scripts]\nxx = "x:main"\n[tool.pytest.ini_options]\naddopts = "-q"\n[tool.ruff]\nline-length = 100\n')
    write(proj, "uv.lock", "")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "python") == [
        "python  pyproject.toml",
        "  test  uv run python -m pytest -q  [pyproject.toml:5, detected]",
        "  test-one  uv run python -m pytest -q <file>::<test>  [pyproject.toml:5, detected]",
        "  lint  uv run ruff check .  [pyproject.toml:7, detected]",
        "  format  uv run ruff format --check .  [pyproject.toml:7, detected]",
        "  run  uv run xx  [pyproject.toml:4, detected]",
    ]


def test_python_plain_with_tests_folder(proj, capsys):
    write(proj, "pyproject.toml", '[project]\nname = "x"\n')
    (proj / "tests").mkdir()
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "  test  python -m pytest -q  [tests/, convention]\n" in out


def test_python_poetry(proj, capsys):
    write(proj, "pyproject.toml", '[tool.poetry]\nname = "x"\n[tool.pytest.ini_options]\n')
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "  test  poetry run python -m pytest -q  [pyproject.toml:3, detected]\n" in out


def test_make_only_existing_targets(proj, capsys):
    write(proj, "Makefile", "CC := gcc\n.PHONY: all test\nall:\n\tcc x.c\ntest: all\n\t./a.out\nclean:\n\trm -f a.out\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "make") == [
        "make  Makefile",
        "  build  make all  [Makefile:3, detected]",
        "  test  make test  [Makefile:5, detected]",
        "    note: runs ./a.out; not inspected",
    ]
    assert "clean" not in out


def test_cargo_and_go(proj, capsys):
    write(proj, "Cargo.toml", '[package]\nname = "x"\n')
    write(proj, "go.mod", "module x\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "cargo")[1:] == [
        "  build  cargo build  [Cargo.toml, convention]",
        "  test  cargo test  [Cargo.toml, convention]",
        "  test-one  cargo test <name>  [Cargo.toml, convention]",
    ]
    assert section(out, "go")[1:] == [
        "  build  go build ./...  [go.mod, convention]",
        "  test  go test ./...  [go.mod, convention]",
        "  test-one  go test ./... -run <Name>  [go.mod, convention]",
    ]
    assert out.splitlines()[0] == "# proj  commands  2 build systems  detected  fresh"


def test_also_found_one_level_down(proj, capsys):
    write(proj, "go.mod", "module x\n")
    write(proj, "web/package.json", "{}\n")
    write(proj, "node_modules/p/package.json", "{}\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "also found: web/package.json\n" in out
    assert "node_modules" not in out


def test_unreadable_pom_is_reported_and_command_carries_on(proj, capsys):
    write(proj, "pom.xml", "<project><oops>")
    write(proj, "go.mod", "module x\n")
    code, out, _ = dx(capsys, "commands", str(proj))
    assert code == 0
    assert "  build  mvn -q -DskipTests package" in out  # still printed
    assert "go  go.mod" in out
    code, out, _ = dx(capsys, "modules", str(proj))
    assert code == 0
    assert out.startswith("# proj  modules  0 modules  detected  fresh\n")
    assert out.splitlines()[1].startswith("unreadable: pom.xml: ")


def test_commands_json(proj, capsys, monkeypatch):
    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (None, False))
    write(proj, "go.mod", "module x\n")
    _, out, _ = dx(capsys, "commands", str(proj), "--json")
    doc = json.loads(out)
    assert doc["root"] == "proj"
    assert doc["systems"][0]["name"] == "go"
    assert doc["systems"][0]["actions"][0] == {
        "action": "build",
        "command": "go build ./...",
        "evidence": "go.mod",
        "precision": "convention",
    }
    assert doc["tools"][-1] == {"tool": "git", "status": "missing", "path": None}


def test_versions_flag_adds_version_line(proj, capsys, monkeypatch):
    import dxit.buildinfo as b

    monkeypatch.setattr(buildinfo, "_which", lambda name, root=None: (f"/bin/{name}", True))
    monkeypatch.setattr(b, "_version", lambda path, name: f"{name} 1.2.3")
    _, out, _ = dx(capsys, "commands", str(proj), "--versions")
    assert "  git  found  /bin/git  git 1.2.3\n" in out


def test_path_not_found(capsys, tmp_path):
    code, out, err = dx(capsys, "commands", str(tmp_path / "nope"))
    assert code == 1 and out == ""
    assert err.startswith("dx: path not found: ")


# ---------------------------------------------------------------- modules

POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <groupId>g</groupId>
  <artifactId>{a}</artifactId>
  {extra}
</project>
"""


def dep(a, g="g"):
    return f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId></dependency>"


@pytest.fixture
def maven_chain(proj):
    write(proj, "pom.xml", POM.format(a="parent", extra="<modules><module>core</module><module>mid</module><module>app</module></modules>"))
    write(proj, "core/pom.xml", POM.format(a="core", extra=""))
    write(proj, "mid/pom.xml", POM.format(a="mid", extra=f"<dependencies>{dep('core')}{dep('junit', 'org.junit')}</dependencies>"))
    write(proj, "app/pom.xml", POM.format(a="app", extra=f"<dependencies>{dep('mid')}</dependencies>"))
    return proj


def test_modules_maven_chain(maven_chain, capsys):
    code, out, _ = dx(capsys, "modules", str(maven_chain))
    assert code == 0
    assert out == (
        "# proj  modules  3 modules  detected  fresh\n"
        "app  app  depends on: mid\n"
        "core  core  depends on: -\n"
        "mid  mid  depends on: core\n"
    )


def test_modules_maven_dependents_with_chain(maven_chain, capsys):
    _, out, _ = dx(capsys, "modules", str(maven_chain), "--dependents", "core")
    assert out == (
        "# proj  dependents of core  2 modules  detected  fresh\n"
        "mid  via: mid -> core\n"
        "app  via: app -> mid -> core\n"
    )


def test_modules_dependents_unknown_module_is_not_an_error(maven_chain, capsys):
    code, out, _ = dx(capsys, "modules", str(maven_chain), "--dependents", "zzz")
    assert code == 0
    assert out.splitlines()[0] == "# proj  dependents of zzz  0 modules  detected  fresh"
    assert out.splitlines()[1] == "note: no module named 'zzz' (known: app, core, mid)"


def test_modules_maven_inherits_group_from_parent(proj, capsys):
    write(proj, "pom.xml", '<project><groupId>g</groupId><artifactId>p</artifactId><modules><module>a</module><module>b</module></modules></project>')
    write(proj, "a/pom.xml", "<project><parent><groupId>g</groupId><artifactId>p</artifactId></parent><artifactId>a</artifactId></project>")
    write(proj, "b/pom.xml", f"<project><parent><groupId>g</groupId><artifactId>p</artifactId></parent><artifactId>b</artifactId><dependencies>{dep('a')}</dependencies></project>")
    _, out, _ = dx(capsys, "modules", str(proj))
    assert "b  b  depends on: a\n" in out


def test_modules_single_maven_module(proj, capsys):
    write(proj, "pom.xml", POM.format(a="solo", extra=""))
    _, out, _ = dx(capsys, "modules", str(proj))
    assert out == "# proj  modules  1 module  detected  fresh\n.  solo  depends on: -\n"


def test_modules_missing_module_pom(proj, capsys):
    write(proj, "pom.xml", POM.format(a="p", extra="<modules><module>gone</module></modules>"))
    _, out, _ = dx(capsys, "modules", str(proj))
    assert out == "# proj  modules  0 modules  detected  fresh\nunreadable: gone/pom.xml: not found\n"


def test_modules_gradle(proj, capsys):
    write(proj, "settings.gradle", "rootProject.name = 'r'\ninclude ':core', ':app'\ninclude(':lib:util')\n")
    write(proj, "core/build.gradle", "")
    write(proj, "app/build.gradle", "dependencies {\n  implementation project(':core')\n}\n")
    write(proj, "lib/util/build.gradle.kts", 'dependencies { api(project(path = ":core")) }\n')
    _, out, _ = dx(capsys, "modules", str(proj))
    assert out == (
        "# proj  modules  3 modules  detected  fresh\n"
        "app  :app  depends on: :core  (pattern)\n"
        "core  :core  depends on: -\n"
        "lib/util  :lib:util  depends on: :core  (pattern)\n"
    )


def test_modules_npm_workspaces(proj, capsys):
    write(proj, "package.json", '{"name": "root", "workspaces": ["packages/*"]}\n')
    write(proj, "packages/a/package.json", '{"name": "@s/a"}\n')
    write(proj, "packages/b/package.json", '{"name": "@s/b", "dependencies": {"@s/a": "1", "left-pad": "1"}}\n')
    _, out, _ = dx(capsys, "modules", str(proj))
    assert out == (
        "# proj  modules  2 modules  detected  fresh\n"
        "packages/a  @s/a  depends on: -\n"
        "packages/b  @s/b  depends on: @s/a\n"
    )


def test_modules_json(maven_chain, capsys):
    _, out, _ = dx(capsys, "modules", str(maven_chain), "--json", "--dependents", "core")
    doc = json.loads(out)
    assert [m["name"] for m in doc["modules"]] == ["app", "core", "mid"]
    assert doc["dependents"][1] == {"name": "app", "chain": ["app", "mid", "core"]}


def test_modules_empty_folder(proj, capsys):
    _, out, _ = dx(capsys, "modules", str(proj))
    assert out == "# proj  modules  0 modules  detected  fresh\n"


# ---------------------------------------------------------------- fix round 1


def test_npm_lint_script_that_rewrites_files_is_a_fix_not_lint(proj, capsys):
    write(proj, "package.json", '{\n  "scripts": {\n    "lint": "eslint . --fix"\n  }\n}\n')
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "npm") == [
        "npm  package.json",
        "  fix  npm run lint  [package.json:3, detected]",
        "    note: this script changes files",
    ]


@pytest.mark.parametrize("body", ["prettier -w .", "eslint . --write", "tool --apply", "sed -i s/a/b/ x", "prettier ."])
def test_npm_mutating_forms(proj, capsys, body):
    write(proj, "package.json", json.dumps({"scripts": {"lint": body}}) + "\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    expected = "  lint  npm run lint" if body == "prettier ." else "  fix  npm run lint"
    assert any(ln.startswith(expected) for ln in out.splitlines())


def test_npm_lint_with_format_option_stays_lint(proj, capsys):
    write(proj, "package.json", json.dumps({"scripts": {"lint": "eslint . --format stylish"}}) + "\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "  lint  npm run lint" in out


def test_make_recipes_are_read(proj, capsys):
    write(
        proj,
        "Makefile",
        "check:\n\tblack .\n\tprettier --write .\nlint:\n\truff check . --fix\nformat-check:\n\tblack --check .\n",
    )
    _, out, _ = dx(capsys, "commands", str(proj))
    assert section(out, "make") == [
        "make  Makefile",
        "  format  make format-check  [Makefile:6, detected]",
        "  fix  make check  [Makefile:1, detected]",
        "    note: this script changes files",
        "  fix  make lint  [Makefile:4, detected]",
        "    note: this script changes files",
    ]


def test_make_check_that_only_checks_is_a_test(proj, capsys):
    write(proj, "Makefile", "check:\n\tpytest -q\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "  test  make check  [Makefile:1, detected]" in out


VERSION_CASES = [
    ("java", "", 'openjdk version "21.0.2" 2024-01-16\nOpenJDK Runtime Environment', 'openjdk version "21.0.2" 2024-01-16'),
    ("mvn", "Apache Maven 3.9.12 (abc)\nMaven home: /x\n", "", "Apache Maven 3.9.12 (abc)"),
    ("gradle", "\n------------------------------------------------------------\nGradle 8.5\n------------------------------------------------------------\n\nBuild time: x\n", "", "Gradle 8.5"),
    ("node", "v20.11.0\n", "", "v20.11.0"),
    ("go", "go version go1.22.0 windows/amd64\n", "", "go version go1.22.0 windows/amd64"),
    ("cargo", "cargo 1.76.0 (c84b36747 2024-01-18)\n", "", "cargo 1.76.0 (c84b36747 2024-01-18)"),
    ("python", "Python 3.12.1\n", "", "Python 3.12.1"),
    ("git", "git version 2.43.0.windows.1\n", "", "git version 2.43.0.windows.1"),
    ("node", "", "", "unknown"),
    ("gradle", "------\n", "", "unknown"),
]


@pytest.mark.parametrize("name,out,err,expected", VERSION_CASES)
def test_parse_version(name, out, err, expected):
    from dxit.buildinfo import parse_version

    assert parse_version(name, out, err) == expected


def test_version_uses_the_right_argument_and_checks_exit_code(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    import dxit.buildinfo as b

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd[1])
        return SimpleNamespace(returncode=cmd[0] == "bad" and 2 or 0, stdout="go version go1\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert b._version("x", "go") == "go version go1"
    assert b._version("x", "java") == "go version go1"
    assert b._version("bad", "git") == "unknown"
    assert calls == ["version", "-version", "--version"]


def test_maven_commented_out_and_managed_plugins_are_not_detected(proj, capsys):
    write(
        proj,
        "pom.xml",
        "<project>\n<!--\n<plugin><artifactId>maven-checkstyle-plugin</artifactId></plugin>\n-->\n"
        "<build>\n<pluginManagement><plugins>\n<plugin><artifactId>maven-pmd-plugin</artifactId></plugin>\n"
        "</plugins></pluginManagement>\n<plugins>\n<plugin><artifactId>maven-surefire-plugin</artifactId></plugin>\n</plugins>\n</build>\n"
        "<reporting><plugins><plugin><artifactId>spotbugs-maven-plugin</artifactId></plugin></plugins></reporting>\n</project>\n",
    )
    _, out, _ = dx(capsys, "commands", str(proj))
    assert "lint" not in out
    assert "  test  mvn -q test  [pom.xml:10, detected]" in out


def test_commands_reports_unreadable_pom(proj, capsys):
    write(proj, "pom.xml", "<project><oops>")
    _, out, _ = dx(capsys, "commands", str(proj))
    assert any(ln.startswith("unreadable: pom.xml: ") for ln in out.splitlines())
    assert "  build  mvn -q -DskipTests package" in out


def test_npm_bad_workspace_patterns_are_reported(proj, capsys):
    write(proj, "package.json", json.dumps({"name": "r", "workspaces": ["", "/abs/*", "../out/*", "C:/x/*", "pk/*"]}) + "\n")
    write(proj, "pk/a/package.json", '{"name": "a"}\n')
    code, out, _ = dx(capsys, "modules", str(proj))
    assert code == 0
    lines = out.splitlines()
    assert "pk/a  a  depends on: -" in lines
    problems = [ln for ln in lines if ln.startswith("unreadable:")]
    assert len(problems) == 4


def test_maven_module_pointing_at_pom_file_and_dotdot_visited_once(proj, capsys):
    write(proj, "pom.xml", POM.format(a="p", extra="<modules><module>a/other.xml</module><module>b/../b</module><module>b</module></modules>"))
    write(proj, "a/other.xml", POM.format(a="a", extra=""))
    write(proj, "b/pom.xml", POM.format(a="b", extra=f"<dependencies>{dep('a')}</dependencies>"))
    _, out, _ = dx(capsys, "modules", str(proj))
    assert out == (
        "# proj  modules  2 modules  detected  fresh\n"
        "a  a  depends on: -\n"
        "b  b  depends on: a\n"
    )


def test_gradle_multiline_include_and_groovy_named_path(proj, capsys):
    write(proj, "settings.gradle", "include ':core',\n        ':app'\ninclude(\n  \":x\",\n  \":y\"\n)\n")
    write(proj, "app/build.gradle", "dependencies { implementation project(path: ':core') }\n")
    _, out, _ = dx(capsys, "modules", str(proj))
    lines = out.splitlines()
    assert lines[0] == "# proj  modules  4 modules  detected  fresh"
    assert "app  :app  depends on: :core  (pattern)" in lines
    assert "x  :x  depends on: -" in lines


# ---------------------------------------------------------------- fix round 2

CHANGES = "    note: this script changes files"


def npm_section(proj, capsys, scripts, extra=None):
    write(proj, "package.json", json.dumps({"scripts": scripts, **(extra or {})}, indent=2) + "\n")
    _, out, _ = dx(capsys, "commands", str(proj))
    return section(out, "npm")


def test_npm_indirect_lint_fix(proj, capsys):
    sec = npm_section(proj, capsys, {"lint": "npm run lint:fix", "lint:fix": "eslint . --fix"})
    assert sec[1].startswith("  fix  npm run lint  ")
    assert sec[2] == CHANGES


@pytest.mark.parametrize("runner", ["pnpm run", "pnpm", "yarn run", "yarn", "npm run-script"])
def test_npm_indirect_through_each_runner(proj, capsys, runner):
    sec = npm_section(proj, capsys, {"lint": f"{runner} fixer", "fixer": "prettier --write ."})
    assert sec[1].startswith("  fix  ")


def test_npm_run_s_glob(proj, capsys):
    sec = npm_section(proj, capsys, {"lint": "run-s lint:*", "lint:js": "eslint .", "lint:css": "stylelint --fix x.css"})
    assert sec[1].startswith("  fix  npm run lint  ")
    sec = npm_section(proj, capsys, {"lint": "npm-run-all --parallel lint:*", "lint:js": "eslint ."})
    assert sec[1].startswith("  lint  npm run lint  ") and len(sec) == 2


def test_npm_pre_and_post_scripts(proj, capsys):
    sec = npm_section(proj, capsys, {"lint": "eslint .", "prelint": "prettier --write ."})
    assert sec[1].startswith("  fix  npm run lint  ")
    sec = npm_section(proj, capsys, {"test": "jest", "posttest": "npm run snap"} | {"snap": "jest -u"})
    assert sec[1].startswith("  test  npm test  ") and sec[2] == CHANGES


def test_npm_cycle_terminates(proj, capsys):
    sec = npm_section(proj, capsys, {"lint": "npm run a", "a": "npm run b", "b": "npm run a && eslint ."})
    assert sec == ["npm  package.json", "  lint  npm run lint  [package.json:3, detected]"]


def test_npm_test_with_snapshot_update_is_still_test_with_note(proj, capsys):
    sec = npm_section(proj, capsys, {"test": "jest -u"})
    assert sec[:3] == ["npm  package.json", "  test  npm test  [package.json:3, detected]", CHANGES]
    sec = npm_section(proj, capsys, {"test": "vitest run --update-snapshots"})
    assert sec[2] == CHANGES
    sec = npm_section(proj, capsys, {"lint": "tool -u"})  # -u only matters for test
    assert len(sec) == 2


def test_npm_segments_are_judged_one_by_one(proj, capsys):
    sec = npm_section(proj, capsys, {"lint": "prettier --check . && prettier --write ."})
    assert sec[1].startswith("  fix  ")


def test_npm_not_inspected_note(proj, capsys):
    sec = npm_section(proj, capsys, {"lint": "./scripts/lint.sh", "build": "node tools/x.js", "test": "bash t.sh --fast"})
    assert sec == [
        "npm  package.json",
        "  build  npm run build  [package.json:4, detected]",
        "    note: runs node tools/x.js; not inspected",
        "  test  npm test  [package.json:5, detected]",
        "    note: runs bash t.sh; not inspected",
        "  lint  npm run lint  [package.json:3, detected]",
        "    note: runs ./scripts/lint.sh; not inspected",
    ]


def make_section(proj, capsys, text):
    write(proj, "Makefile", text)
    _, out, _ = dx(capsys, "commands", str(proj))
    return section(out, "make")


def test_make_prerequisite_fix_target(proj, capsys):
    sec = make_section(proj, capsys, "lint: fix\n\truff check .\nfix:\n\tblack .\n")
    assert sec == ["make  Makefile", "  fix  make lint  [Makefile:1, detected]", CHANGES]


def test_make_called_through_make_variable(proj, capsys):
    sec = make_section(proj, capsys, "lint:\n\t$(MAKE) tidy\n\t@make -s other\ntidy:\n\tprettier --write .\nother:\n\ttrue\n")
    assert sec[1].startswith("  fix  make lint")


def test_make_cycle_terminates(proj, capsys):
    sec = make_section(proj, capsys, "lint: other\n\truff check .\nother: lint\n\t$(MAKE) lint\n")
    assert sec == ["make  Makefile", "  lint  make lint  [Makefile:1, detected]"]


def test_make_check_on_a_later_line_does_not_excuse_an_earlier_one(proj, capsys):
    sec = make_section(proj, capsys, "format-check:\n\tblack .\n\tblack --check .\n")
    assert sec[1].startswith("  fix  make format-check")


def test_make_test_rewriting_snapshots_keeps_test_with_note(proj, capsys):
    sec = make_section(proj, capsys, "test:\n\tjest -u\n")
    assert sec == ["make  Makefile", "  test  make test  [Makefile:1, detected]", CHANGES]


def test_make_variables_resolved_and_unresolved(proj, capsys):
    sec = make_section(proj, capsys, "FMT = prettier --write\nlint:\n\t$(FMT) .\nrun:\n\t$(UNKNOWN) go\n")
    assert sec[1].startswith("  fix  make lint")
    assert "    note: runs $(UNKNOWN); not inspected" in sec


def test_make_not_inspected_for_scripts(proj, capsys):
    sec = make_section(proj, capsys, "lint:\n\t./scripts/lint.sh\n")
    assert sec[2] == "    note: runs ./scripts/lint.sh; not inspected"
