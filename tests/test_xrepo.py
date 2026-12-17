"""The repository network (task M): dx link, the network view of dx repos, --repo on def, refs, deps and
dependents, freshness of each repository's metadata, and export format 2.

The fixture workspace is three small Maven repositories in a temp folder: `lib` <- `mid` <- `app`, and
`app` -> `lib` directly. None has git (each is a repository root through its pom.xml), so no test here
starts a process unless it is marked slow.
"""

import datetime
import hashlib
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from dxit import symindex
from dxit.cli import main

LIB_POM = """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>org.fx</groupId>
  <artifactId>lib</artifactId>
  <version>1.1</version>
</project>
"""
MID_POM = """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>org.fx</groupId>
  <artifactId>mid</artifactId>
  <version>1.0</version>
  <properties>
    <lib.version>1.0</lib.version>
  </properties>
  <dependencies>
    <dependency>
      <groupId>org.fx</groupId>
      <artifactId>lib</artifactId>
      <version>${lib.version}</version>
    </dependency>
  </dependencies>
</project>
"""
APP_POM = """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>org.fx</groupId>
  <artifactId>app</artifactId>
  <version>2.0</version>
  <dependencies>
    <dependency>
      <groupId>org.fx</groupId>
      <artifactId>mid</artifactId>
      <version>1.0</version>
    </dependency>
    <dependency>
      <groupId>org.fx</groupId>
      <artifactId>lib</artifactId>
      <version>1.1</version>
    </dependency>
  </dependencies>
</project>
"""

J = "src/main/java/org/fx"
LIB_FILES = {
    "pom.xml": LIB_POM,
    f"{J}/lib/Core.java": """\
package org.fx.lib;

public class Core {
    public static final String EMPTY = "";

    public static boolean isBlank(String s) {
        return s == null || s.trim().isEmpty();
    }

    public static String trim(String s) {
        return isBlank(s) ? EMPTY : s.trim();
    }
}
""",
    f"{J}/lib/Text.java": """\
package org.fx.lib;

public class Text {
    public static String clean(String s) {
        return Core.trim(s);
    }
}
""",
}
MID_FILES = {
    "pom.xml": MID_POM,
    f"{J}/mid/Service.java": """\
package org.fx.mid;

import org.fx.lib.Core;

public class Service {
    public String run(String s) {
        if (Core.isBlank(s)) {
            return Core.EMPTY;
        }
        return s;
    }
}
""",
    f"{J}/mid/Checks.java": """\
package org.fx.mid;

import static org.fx.lib.Core.isBlank;

class Checks {
    boolean ok(String s) {
        return !isBlank(s);
    }
}
""",
    f"{J}/mid/Filter.java": """\
package org.fx.mid;

import java.util.List;
import org.fx.lib.Core;

class Filter {
    long blanks(List<String> items) {
        return items.stream().filter(Core::isBlank).count();
    }
}
""",
    f"{J}/mid/util/Core.java": """\
package org.fx.mid.util;

public class Core {
    public static boolean isBlank(String s) {
        return s.isEmpty();
    }
}
""",
    f"{J}/mid/util/User.java": """\
package org.fx.mid.util;

class User {
    boolean empty(String s) {
        return Core.isBlank(s);
    }
}
""",
}
APP_FILES = {
    "pom.xml": APP_POM,
    f"{J}/app/Main.java": """\
package org.fx.app;

import org.fx.lib.Core;
import org.fx.mid.Service;

public class Main {
    public static void main(String[] args) {
        Service service = new Service();
        System.out.println(Core.trim(service.run(args[0])));
    }
}
""",
    f"{J}/app/Report.java": """\
package org.fx.app;

import static org.fx.lib.Core.*;

class Report {
    String line(String s) {
        return isBlank(s) ? EMPTY : s;
    }
}
""",
    f"{J}/app/Batch.java": """\
package org.fx.app;

import org.fx.mid.Service;

class Batch {
    String each(String s) {
        return new Service().run(s);
    }
}
""",
    f"{J}/app/Runner.java": """\
package org.fx.app;

class Runner {
    void go() {
        Main.main(new String[] {"x"});
    }
}
""",
}

CORE = f"{J}/lib/Core.java"


def write_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
    return root


@pytest.fixture
def ws(tmp_path):
    """The workspace folder holding lib, mid and app, a Gradle repository `notes` (no Maven
    coordinates) and a folder `docs` that is no repository."""
    work = tmp_path / "ws"
    write_repo(work / "lib", LIB_FILES)
    write_repo(work / "mid", MID_FILES)
    write_repo(work / "app", APP_FILES)
    write_repo(work / "notes", {"build.gradle": "\n"})
    write_repo(work / "docs", {"todo.txt": "x\n"})
    return work


def dx(capsys, *argv):
    """(code, out, err); `built  1.23 s` is shown as `built`."""
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, re.sub(r"built  \d+\.\d\d s", "built", cap.out), cap.err


def at(monkeypatch, folder: Path) -> Path:
    monkeypatch.chdir(folder)
    return folder


def snapshot(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


# --- section 1: links ----------------------------------------------------------------------------


def test_repository_name_rule(ws, tmp_path):
    from dxit.links import repo_name

    assert repo_name(ws / "lib") == "lib"
    (ws / "lib" / "pom.xml").write_text(LIB_POM.replace("<artifactId>lib</artifactId>",
                                                        "<artifactId>lib-core</artifactId>"), encoding="utf-8")
    assert repo_name(ws / "lib") == "lib"  # the folder name, not the artifactId
    odd = tmp_path / "my odd folder!"
    write_repo(odd, {"build.gradle": "\n"})
    assert repo_name(ws / "notes") == "notes"
    assert repo_name(odd) == "my-odd-folder"  # no pom: the folder name, made usable
    (odd / "pom.xml").write_text("<project><artifactId>${x}</artifactId></project>", encoding="utf-8")
    assert repo_name(odd) == "my-odd-folder"  # an unusable artifactId falls back to the folder


def test_maven_project_resolves_properties_and_management(ws):
    from dxit.buildinfo import maven_project

    mid = maven_project(ws / "mid")
    assert [str(a) for a in mid.artifacts] == ["org.fx:mid 1.0"]
    assert [str(d) for d in mid.dependencies] == ["org.fx:lib 1.0"]
    (ws / "mid" / "pom.xml").write_text(MID_POM.replace("<version>${lib.version}</version>", "").replace(
        "<dependencies>", "<dependencyManagement><dependencies><dependency><groupId>org.fx</groupId>"
        "<artifactId>lib</artifactId><version>0.9</version></dependency></dependencies></dependencyManagement>"
        "<dependencies>", 1), encoding="utf-8")
    assert [str(d) for d in maven_project(ws / "mid").dependencies] == ["org.fx:lib 0.9"]
    assert maven_project(ws / "notes") is None


def test_evidence_names_the_scope_and_the_version_difference():
    from dxit.buildinfo import Coordinate
    from dxit.links import evidence

    produced = Coordinate("org.fx", "lib", "1.1")
    assert evidence(Coordinate("org.fx", "lib", "1.1"), produced, "lib") == "pom: org.fx:lib 1.1"
    assert evidence(Coordinate("org.fx", "lib", "1.0", "test"), produced, "lib") == "pom: org.fx:lib 1.0 test (lib is 1.1)"
    assert evidence(Coordinate("org.fx", "lib", "", "compile"), produced, "lib") == "pom: org.fx:lib"


def test_link_by_hand_and_list_and_remove(ws, monkeypatch, capsys):
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "link", "../mid")
    assert (code, err) == (0, "")
    assert out == "# app  link  1 linked  detected  fresh\nmid  upstream  pom: org.fx:mid 1.0\n"
    stored = json.loads((ws / "app" / ".dixit" / "links.json").read_text(encoding="utf-8"))
    assert [link["name"] for link in stored["links"]] == ["mid"]
    assert Path(stored["links"][0]["path"]) == (ws / "mid").resolve()
    code, out, err = dx(capsys, "link", "../mid")
    assert out.splitlines()[1].endswith("(already linked)")
    code, out, err = dx(capsys, "link", "--list")
    assert out.splitlines() == ["# app  links  1 link  detected  fresh",
                                f"mid  upstream  {(ws / 'mid').resolve().as_posix()}"]
    code, out, err = dx(capsys, "link", "--remove", "mid")
    assert (code, out) == (0, "# app  link mid  removed  detected  fresh\n")
    code, out, err = dx(capsys, "link", "--remove", "mid")
    assert (code, err) == (1, "dx: no link named 'mid'\n")
    code, out, err = dx(capsys, "link", "--list")
    assert out.splitlines()[1] == "no links; add one with: dx link <folder> or dx link --discover <folder>"


def test_link_discover_both_directions_with_evidence_and_versions(ws, monkeypatch, capsys):
    at(monkeypatch, ws / "lib")
    code, out, err = dx(capsys, "link", "--discover", "..")
    assert (code, err) == (0, "")
    assert out == ("# lib  link --discover  2 linked  detected  fresh\n"
                   "app  downstream  pom: org.fx:lib 1.1\n"
                   "mid  downstream  pom: org.fx:lib 1.0 (lib is 1.1)\n"
                   "no build coordinates (link by hand): notes\n")
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "link", "--discover", "..")
    assert out == ("# app  link --discover  2 linked  detected  fresh\n"
                   "lib  upstream  pom: org.fx:lib 1.1\n"
                   "mid  upstream  pom: org.fx:mid 1.0\n"
                   "no build coordinates (link by hand): notes\n")


def test_link_discover_says_what_is_not_related(ws, monkeypatch, capsys):
    write_repo(ws / "other", {"pom.xml": LIB_POM.replace(">lib<", ">other<")})
    at(monkeypatch, ws / "mid")
    _, out, _ = dx(capsys, "link", "--discover", "..")
    assert out.splitlines() == ["# mid  link --discover  2 linked  detected  fresh",
                                "app  downstream  pom: org.fx:mid 1.0",
                                "lib  upstream  pom: org.fx:lib 1.0 (lib is 1.1)",
                                "not related: other",
                                "no build coordinates (link by hand): notes"]


def test_link_discover_without_coordinates_here(ws, monkeypatch, capsys):
    at(monkeypatch, ws / "notes")
    code, out, err = dx(capsys, "link", "--discover", "..")
    assert code == 1 and err.startswith("dx: this repository has no build coordinates")


def test_link_refusals(ws, monkeypatch, capsys, tmp_path):
    at(monkeypatch, ws / "app")
    assert dx(capsys, "link", ".")[2] == "dx: refused: . is this repository\n"
    assert dx(capsys, "link", "../docs")[2] == (
        "dx: ../docs is not a repository root (a root holds .git, a build file or .dixit/)\n")
    assert dx(capsys, "link", "../nothing")[2] == "dx: not a folder: ../nothing\n"
    assert dx(capsys, "link", "src")[2].startswith("dx: src is not a repository root")  # inside this repository
    anchor = Path(ws.resolve().anchor)
    assert dx(capsys, "link", str(anchor))[2] == f"dx: refused: {str(anchor).replace(chr(92), '/')} is a drive root\n"
    home = tmp_path / "home"
    write_repo(home, {"pom.xml": LIB_POM.replace(">lib<", ">home<")})
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert dx(capsys, "link", str(home))[2] == f"dx: refused: {str(home).replace(chr(92), '/')} is your home folder\n"
    assert dx(capsys, "link")[2] == "dx: link takes one of: <folder>, --discover <folder>, --list, --remove <name>\n"
    assert not (ws / "app" / ".dixit" / "links.json").exists()


def test_link_file_written_elsewhere_is_not_trusted(ws, monkeypatch, capsys):
    """A links.json this machine did not stamp (committed, or copied) is read, never trusted."""
    at(monkeypatch, ws / "app")
    (ws / "app" / ".dixit").mkdir()
    (ws / "app" / ".dixit" / "links.json").write_text(json.dumps(
        {"format": 1, "links": [{"name": "mid", "path": str((ws / "mid").resolve())}]}), encoding="utf-8")
    _, out, _ = dx(capsys, "link", "--list")
    assert out.splitlines()[1] == ("note: 1 link ignored: not made by dx link on this machine; "
                                   "run dx link (or dx link --discover) to create them again")
    assert out.splitlines()[2].startswith("mid  not followed  ")
    _, out, _ = dx(capsys, "link", "../lib")
    assert out.splitlines()[1] == ("dropped: 1 link(s) could not be verified (copied, or the link key "
                                   "changed); link again: mid")
    from dxit.links import read_links

    assert read_links(ws / "app").verified and [link.name for link in read_links(ws / "app").links] == ["lib"]


def test_links_file_is_checked_as_untrusted_data(ws, monkeypatch, capsys):
    from dxit.links import read_links

    (ws / "app" / ".dixit").mkdir()
    target = ws / "app" / ".dixit" / "links.json"
    target.write_text(json.dumps({"format": 1, "links": [
        {"name": "../x", "path": "C:/x"}, {"name": "ok", "path": "relative/path"},
        {"name": "esc", "path": "/x\u202e"}, {"name": "fine", "path": str((ws / "lib").resolve())},
        {"name": "fine", "path": str((ws / "mid").resolve())}]}), encoding="utf-8")
    got = read_links(ws / "app")
    assert [link.name for link in got.links] == ["fine"]
    assert got.problems == ["link 1: not a usable name", "link ok: not a local absolute path",
                            "link esc: not a local absolute path", "link fine: named twice"]
    assert not got.verified
    target.write_text("{", encoding="utf-8")
    assert read_links(ws / "app").problems == ["the links file is not valid JSON"]


# --- section 2: the network view -----------------------------------------------------------------


def linked_from(monkeypatch, capsys, folder: Path, *targets: str) -> None:
    at(monkeypatch, folder)
    for t in targets:
        code, _, err = dx(capsys, "link", t)
        assert (code, err) == (0, ""), err


def test_repos_without_links_keeps_its_output(ws, monkeypatch, capsys):
    at(monkeypatch, ws / "app")
    assert dx(capsys, "repos")[1] == (
        "# app  repos  0 imported  import-resolved  built\n"
        "no repos imported; add one with: dx import <metadata file> --as <name>\n")


def test_network_view_edges_with_declarations(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "app", "../lib", "../mid")
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    assert out == (
        "# app  repos  2 linked  0 via  0 imported  import-resolved  built, lib built, mid built\n"
        "app  this  @-  built\n"
        "lib  linked  @-  built\n"
        "mid  linked  @-  built\n"
        "edges: 3\n"
        "app uses lib: 2 files  pom: org.fx:lib 1.1\n"
        "app uses mid: 2 files  pom: org.fx:mid 1.0\n"
        "mid uses lib: 3 files  pom: org.fx:lib 1.0 (lib is 1.1)\n")
    _, out, _ = dx(capsys, "repos")
    assert out.splitlines()[0].endswith("import-resolved  cached, lib cached, mid cached")
    for line in out.splitlines():
        assert str(ws) not in line and ws.as_posix() not in line


def test_network_view_declared_without_use_and_use_without_declaration(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "app", "../lib", "../mid")
    (ws / "mid" / "pom.xml").write_text(MID_POM.split("<dependencies>")[0] + "</project>\n", encoding="utf-8")
    for rel in (f"{J}/app/Main.java", f"{J}/app/Report.java"):
        (ws / "app" / rel).unlink()
    _, out, _ = dx(capsys, "repos")
    assert out.splitlines()[-4:] == [
        "edges: 3",
        "app declares lib: pom: org.fx:lib 1.1  no code use",
        "app uses mid: 1 file  pom: org.fx:mid 1.0",
        "mid uses lib: 3 files  no build declaration"]


def test_network_view_via_a_link_of_a_link(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    linked_from(monkeypatch, capsys, ws / "app", "../mid")
    before = snapshot(ws / "lib")
    _, out, _ = dx(capsys, "repos")
    rows = out.splitlines()
    assert rows[0] == "# app  repos  1 linked  1 via  0 imported  import-resolved  built, mid built"
    assert rows[1] == "note: lib has no index that this dx can read; run dx index there"
    assert rows[2:5] == ["app  this  @-  built", "mid  linked  @-  built", "lib  via mid  @-  no index"]
    assert snapshot(ws / "lib") == before  # nothing written there, not even .dixit/
    at(monkeypatch, ws / "lib")
    assert dx(capsys, "index")[0] == 0
    at(monkeypatch, ws / "app")
    _, out, _ = dx(capsys, "repos")
    rows = out.splitlines()
    assert rows[0] == "# app  repos  1 linked  1 via  0 imported  import-resolved  cached, mid cached, lib cached"
    assert rows[1:4] == ["app  this  @-  cached", "mid  linked  @-  cached", "lib  via mid  @-  current"]
    assert "mid uses lib: 3 files  pom: org.fx:lib 1.0 (lib is 1.1)" in rows
    assert "app uses lib: 2 files  pom: org.fx:lib 1.1" in rows


def test_network_cycles_are_cut(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "lib", "../app")
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    linked_from(monkeypatch, capsys, ws / "app", "../mid")
    _, out, _ = dx(capsys, "repos")
    assert [r.split("  ")[:2] for r in out.splitlines()[1:]][:4] == [
        ["note: lib has no index that this dx can read; run dx index there"],
        ["app", "this"], ["mid", "linked"], ["lib", "via mid"]]


def test_network_view_shows_a_commit_read_from_git_files(ws, monkeypatch, capsys):
    from dxit.network import head_commit

    gitdir = ws / "mid" / ".git"
    (gitdir / "refs" / "heads").mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert head_commit(ws / "mid") == ""
    (gitdir / "packed-refs").write_text("# pack-refs\n" + "a" * 40 + " refs/heads/main\n", encoding="utf-8")
    assert head_commit(ws / "mid") == "a" * 40
    (gitdir / "refs" / "heads" / "main").write_text("b" * 40 + "\n", encoding="utf-8")
    assert head_commit(ws / "mid") == "b" * 40
    (gitdir / "HEAD").write_text("c" * 40 + "\n", encoding="utf-8")
    assert head_commit(ws / "mid") == "c" * 40
    (gitdir / "HEAD").write_text("ref: refs/../../x\n", encoding="utf-8")
    assert head_commit(ws / "mid") == ""


# --- section 3: navigation across the network ------------------------------------------------------

LIB_CORE_DEPENDENTS = [
    f"{J}/lib/Text.java  Core",
    f"app:{J}/app/Main.java  Core",
    f"app:{J}/app/Report.java  Core",
    f"mid:{J}/mid/Checks.java  Core",
    f"mid:{J}/mid/Filter.java  Core",
    f"mid:{J}/mid/Service.java  Core",
    "depth 2: 2 file(s)",
    f"app:{J}/app/Batch.java  via mid:{J}/mid/Service.java",
    f"app:{J}/app/Runner.java  via app:{J}/app/Main.java",
]


@pytest.fixture
def discovered(ws, monkeypatch, capsys):
    """lib, mid and app each linked by --discover; the current folder is lib."""
    for name in ("app", "mid", "lib"):
        at(monkeypatch, ws / name)
        assert dx(capsys, "link", "--discover", "..")[0] == 0
    return ws


def test_dependents_depth_2_across_repositories_with_via(discovered, capsys):
    code, out, err = dx(capsys, "dependents", CORE, "--repo", "all", "--depth", "2")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert rows[0] == f"# {CORE}  dependents  8 file(s)  import-resolved  built, app built, mid built"
    assert rows[1:] == LIB_CORE_DEPENDENTS  # mid's own util.Core is not lib's Core: util/User.java is absent
    _, by_type, _ = dx(capsys, "dependents", "Core", "--repo", "all", "--depth", "2")
    assert by_type.splitlines()[1:] == LIB_CORE_DEPENDENTS
    _, out, _ = dx(capsys, "dependents", "org.fx.lib.Core", "--repo", "mid")
    assert out.splitlines() == [f"# {CORE}  dependents  4 file(s)  import-resolved  cached, mid cached",
                                *LIB_CORE_DEPENDENTS[:1], *LIB_CORE_DEPENDENTS[3:6]]


def test_dependents_json_and_repo_path_form(discovered, monkeypatch, capsys):
    at(monkeypatch, discovered / "app")
    _, out, _ = dx(capsys, "dependents", f"lib:{CORE}", "--repo", "all", "--depth", "2", "--json")
    data = json.loads(out)
    assert data["file"] == f"lib:{CORE}"
    assert data["count"] == 8
    assert data["dependents"][0] == {"path": f"{J}/app/Main.java", "repo": "app", "depth": 1,
                                     "via": f"lib:{CORE}", "types": ["Core"], "import_only": []}
    assert data["dependents"][-1]["via"] == f"{J}/app/Main.java"


def test_dependents_type_name_errors(discovered, monkeypatch, capsys):
    code, _, err = dx(capsys, "dependents", "Nothing", "--repo", "all")
    assert code == 1 and err == "dx: no type named 'Nothing' in the repositories asked\n"
    at(monkeypatch, discovered / "app")  # app has no Core: lib's Core and mid's util.Core both match
    code, _, err = dx(capsys, "dependents", "Core", "--repo", "all")
    assert code == 1 and err == (f"dx: 'Core' names types in 2 files: lib:{CORE}, mid:{J}/mid/util/Core.java; "
                                 "give the file or a qualified name\n")
    code, _, err = dx(capsys, "dependents", "Core", "--repo", "nope")
    assert code == 1 and err == "dx: no linked or imported repo named 'nope'\n"
    code, _, err = dx(capsys, "deps", "Core", "--repo", "all")
    assert code == 1 and err == "dx: unsupported file type '' (only .java and .py): Core\n"


def test_deps_repo_all_resolves_imports_to_the_neighbours_file(discovered, monkeypatch, capsys):
    at(monkeypatch, discovered / "app")
    code, out, err = dx(capsys, "deps", f"{J}/app/Main.java", "--repo", "all")
    assert (code, err) == (0, "")
    assert out == (f"# {J}/app/Main.java  deps  2 file(s)  import-resolved  built, lib built, mid built\n"
                   f"lib:{CORE}  Core\n"
                   f"mid:{J}/mid/Service.java  Service\n"
                   "external: 0 import(s) from 0 package(s) outside these repos\n")
    _, out, _ = dx(capsys, "deps", f"{J}/app/Main.java")  # without --repo: as before
    assert out.splitlines()[1:] == ["external: 2 import(s) from 2 package(s) outside this repo",
                                    "  org.fx.lib  1", "  org.fx.mid  1"]
    _, out, _ = dx(capsys, "deps", f"mid:{J}/mid/Filter.java", "--repo", "all")
    assert out.splitlines()[1] == f"lib:{CORE}  Core"


REFS_CORE_IS_BLANK = [
    f"{CORE}:11  in trim  (inside the type, name-match)  return isBlank(s) ? EMPTY : s.trim();",
    f"app:{J}/app/Report.java:7  in line  (static import *, name-match)  return isBlank(s) ? EMPTY : s;",
    f"mid:{J}/mid/Checks.java:7  in ok  (static import)  return !isBlank(s);",
    f"mid:{J}/mid/Filter.java:8  in blanks  return items.stream().filter(Core::isBlank).count();",
    f"mid:{J}/mid/Service.java:7  in run  if (Core.isBlank(s)) {{",
]


def test_refs_member_across_repositories(discovered, capsys):
    code, out, err = dx(capsys, "refs", "Core.isBlank", "--repo", "all")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert rows[0] == "# refs Core.isBlank  5 line(s) in 5 file(s)  import-resolved+name-match  built, app built, mid built"
    assert rows[1:3] == ["type: org.fx.lib.Core in lib",
                         "name-match: 2 line(s) through a static wildcard import or inside the type"]
    assert rows[3:] == REFS_CORE_IS_BLANK  # mid's util/User.java calls its own Core.isBlank: not a use
    _, out, _ = dx(capsys, "refs", "org.fx.lib.Core#isBlank", "--repo", "mid")
    assert out.splitlines()[0].startswith("# refs org.fx.lib.Core#isBlank  4 line(s) in 4 file(s)  ")


def test_refs_member_of_the_local_type_in_a_neighbour(discovered, monkeypatch, capsys):
    at(monkeypatch, discovered / "mid")
    _, out, _ = dx(capsys, "refs", "Core.isBlank", "--repo", "all")
    rows = out.splitlines()
    assert rows[1] == "type: org.fx.mid.util.Core in mid"  # this repository's own Core wins
    assert rows[2:] == [f"{J}/mid/util/User.java:5  in empty  return Core.isBlank(s);"]


def test_refs_simple_name_across_repositories(discovered, capsys):
    code, out, err = dx(capsys, "refs", "EMPTY", "--repo", "all")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert rows[0] == "# refs EMPTY  3 line(s) in 3 file(s)  name-match  built, app built, mid built"
    assert rows[1] == "matches by name only; 1 definition(s) of this name exist"
    assert rows[2:] == [f"{CORE}:11  in trim  return isBlank(s) ? EMPTY : s.trim();",
                        f"app:{J}/app/Report.java:7  in line  return isBlank(s) ? EMPTY : s;",
                        f"mid:{J}/mid/Service.java:8  in run  return Core.EMPTY;"]
    code, _, err = dx(capsys, "refs", "Core.nothing", "--repo", "all")
    assert code == 1 and err == "dx: no type named 'Core' that defines 'nothing' in the repositories asked\n"


def test_def_repo_all_covers_linked_repositories(discovered, capsys):
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "all")
    assert (code, err) == (0, "")
    assert out == ("# def isBlank  1 definition(s) in 1 file(s)  + 1 in 1 other repo(s)  syntax  built, app built, mid built\n"
                   f"{CORE}  Core  public static boolean isBlank(String s)  L6-L8\n"
                   f"mid:{J}/mid/util/Core.java  Core  public static boolean isBlank(String s)  L4-L6\n")
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "app")
    assert out.splitlines()[0] == "# def isBlank  1 definition(s) in 1 file(s)  + 0 in 0 other repo(s)  syntax  cached, app cached"


# --- section 4: freshness, and export format 2 ----------------------------------------------------


def test_an_edit_in_a_linked_repository_is_seen_by_the_next_answer(discovered, capsys):
    dx(capsys, "dependents", CORE, "--repo", "all")
    service = discovered / "mid" / J / "mid" / "Service.java"
    service.write_text(service.read_text(encoding="utf-8").replace("import org.fx.lib.Core;", "import org.fx.lib.Text;")
                       .replace("Core.isBlank(s)", "s.isEmpty()").replace("Core.EMPTY", "Text.clean(s)"),
                       encoding="utf-8", newline="\n")
    _, out, _ = dx(capsys, "dependents", CORE, "--repo", "all")
    rows = out.splitlines()
    assert rows[0] == f"# {CORE}  dependents  5 file(s)  import-resolved  cached, app cached, mid refreshed 1"
    assert f"mid:{J}/mid/Service.java  Core" not in rows
    _, out, _ = dx(capsys, "dependents", f"{J}/lib/Text.java", "--repo", "all")
    assert out.splitlines()[1:] == [f"mid:{J}/mid/Service.java  Text"]


def test_a_repository_reached_through_a_link_is_read_never_written(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    linked_from(monkeypatch, capsys, ws / "app", "../mid")
    at(monkeypatch, ws / "lib")
    assert dx(capsys, "index")[0] == 0
    core = ws / "lib" / CORE
    core.write_text(core.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8", newline="\n")
    before = snapshot(ws / "lib" / ".dixit")
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "deps", f"{J}/app/Main.java", "--repo", "all")
    assert (code, err) == (0, "")
    rows = out.splitlines()
    assert rows[0] == f"# {J}/app/Main.java  deps  2 file(s)  import-resolved  built, mid built, lib cached"
    assert rows[1] == "note: lib index is out of date (1 file changed); run dx index there"
    assert rows[2:4] == [f"lib:{CORE}  Core", f"mid:{J}/mid/Service.java  Service"]
    _, out, _ = dx(capsys, "dependents", f"lib:{CORE}", "--repo", "all", "--depth", "2")
    assert out.splitlines()[1] == "note: lib index is out of date (1 file changed); run dx index there"
    assert f"app:{J}/app/Batch.java  via mid:{J}/mid/Service.java" not in out  # from app, its own rows are plain
    assert f"{J}/app/Batch.java  via mid:{J}/mid/Service.java" in out.splitlines()
    assert snapshot(ws / "lib" / ".dixit") == before  # byte for byte


def test_links_committed_to_a_repository_are_never_written_through(ws, monkeypatch, capsys):
    (ws / "app" / ".dixit").mkdir()
    (ws / "app" / ".dixit" / "links.json").write_text(json.dumps(
        {"format": 1, "links": [{"name": "mid", "path": str((ws / "mid").resolve())}]}), encoding="utf-8")
    at(monkeypatch, ws / "app")
    _, out, _ = dx(capsys, "repos")
    rows = out.splitlines()
    assert rows[1] == ("note: 1 link ignored: not made by dx link on this machine; "
                       "run dx link (or dx link --discover) to create them again")
    assert not any("mid" in r for r in rows[2:] if r.startswith("note"))
    assert not (ws / "mid" / ".dixit").exists()  # nothing there was opened, listed or written


def write_import(root: Path, name: str, doc: dict) -> None:
    folder = root / ".dixit" / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")


def old_doc(days: int, fmt: int = 1) -> dict:
    when = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"format": fmt, "repo": "old", "commit": "abcdef1234", "dirty": False, "generated": when,
            "tool_version": "1", "definitions": [
                {"name": "Legacy", "kind": "class", "signature": "public class Legacy", "container": "",
                 "path": "src/old/Legacy.java", "package": "old", "start_line": 1, "end_line": 3, "fqn": "old.Legacy"}]}


def test_an_imported_file_older_than_30_days_gets_a_note(ws, monkeypatch, capsys):
    write_import(ws / "app", "old", old_doc(40))
    write_import(ws / "app", "new", {**old_doc(3), "repo": "new"})
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "def", "Legacy", "--repo", "all")
    assert (code, err) == (0, "")
    date = old_doc(40)["generated"][:10]
    assert out.splitlines()[1] == f"note: imported old is 40 days old ({date})"
    assert "new is" not in out


def test_a_format_1_file_still_answers_def_and_says_what_it_cannot_give(ws, monkeypatch, capsys):
    write_import(ws / "app", "old", old_doc(3))
    at(monkeypatch, ws / "app")
    _, out, _ = dx(capsys, "def", "Legacy", "--repo", "old")
    assert out.splitlines()[1:] == ["from old @ abcdef1234:", "old:src/old/Legacy.java  -  public class Legacy  L1-L3"]
    _, out, _ = dx(capsys, "dependents", f"{J}/app/Main.java", "--repo", "all")
    assert out.splitlines()[1] == ("note: imported old is a format 1 file: it gives definitions only, no dependents;"
                                   " export it again with this dx")


def export_to(monkeypatch, capsys, root: Path, out: Path) -> dict:
    at(monkeypatch, root)
    code, _, err = dx(capsys, "export", "--out", str(out))
    assert (code, err) == (0, "")
    return json.loads(out.read_text(encoding="utf-8"))


def test_export_format_2_layout(discovered, monkeypatch, capsys, tmp_path):
    doc = export_to(monkeypatch, capsys, discovered / "app", tmp_path / "app.json")
    assert doc["format"] == 2 and doc["repo"] == "app"
    assert doc["build"] == {"artifacts": [["org.fx", "app", "2.0"]],
                            "dependencies": [["org.fx", "lib", "1.1", ""], ["org.fx", "mid", "1.0", ""]]}
    assert doc["network"] == {"repos": [{"kind": "linked", "name": "lib"}, {"kind": "linked", "name": "mid"}],
                              "edges": [{"declared": "pom: org.fx:lib 1.1", "files": 2, "from": "app", "to": "lib"},
                                        {"declared": "pom: org.fx:mid 1.0", "files": 2, "from": "app", "to": "mid"},
                                        {"declared": "pom: org.fx:lib 1.0 (lib is 1.1)", "files": 3, "from": "mid", "to": "lib"}]}
    paths = [f["path"] for f in doc["files"]]
    assert paths == sorted(paths) and len(paths) == 4
    main = doc["files"][paths.index(f"{J}/app/Main.java")]
    data = (discovered / "app" / J / "app" / "Main.java").read_bytes()
    assert main["sha256"] == hashlib.sha256(data).hexdigest()
    assert main["imports"] == [["org.fx.lib.Core", 0, 0], ["org.fx.mid.Service", 0, 0]]
    assert main["types"] == {"Core": [9], "Service": [8]}
    assert main["qualified"] == [["Core", "trim", 9]]
    runner = doc["files"][paths.index(f"{J}/app/Runner.java")]
    assert runner["deps"] == [[paths.index(f"{J}/app/Main.java"), ["Main"], []]]
    report = doc["files"][paths.index(f"{J}/app/Report.java")]
    assert report["bare"]["isBlank"] == [7]
    text = (tmp_path / "app.json").read_text(encoding="utf-8")
    assert str(discovered) not in text and discovered.as_posix() not in text


def test_format_2_round_trip_gives_the_same_dependents_as_the_link(discovered, monkeypatch, capsys, tmp_path):
    at(monkeypatch, discovered / "lib")
    _, linked, _ = dx(capsys, "dependents", CORE, "--repo", "all", "--depth", "2")
    _, linked_refs, _ = dx(capsys, "refs", "Core.isBlank", "--repo", "all")
    for name in ("app", "mid"):
        export_to(monkeypatch, capsys, discovered / name, tmp_path / f"{name}.json")
    at(monkeypatch, discovered / "lib")
    for name in ("app", "mid"):
        assert dx(capsys, "link", "--remove", name)[0] == 0
        assert dx(capsys, "import", str(tmp_path / f"{name}.json"), "--as", name)[0] == 0
    shutil.rmtree(discovered / "app")  # the checkouts are gone: only the imported files answer
    shutil.rmtree(discovered / "mid")
    code, imported, err = dx(capsys, "dependents", CORE, "--repo", "all", "--depth", "2")
    assert (code, err) == (0, "")
    assert imported.splitlines()[0] == f"# {CORE}  dependents  8 file(s)  import-resolved  cached"
    assert imported.splitlines()[1:] == linked.splitlines()[1:]
    _, refs, _ = dx(capsys, "refs", "Core.isBlank", "--repo", "all")
    # The same lines, found the same way; an imported file holds no source text to print.
    assert refs.splitlines()[1:3] == linked_refs.splitlines()[1:3]
    assert [r.split("  ")[:2] for r in refs.splitlines()[3:]] == [r.split("  ")[:2] for r in linked_refs.splitlines()[3:]]
    assert [("(static" in r, "name-match" in r) for r in refs.splitlines()[3:]] == \
           [("(static" in r, "name-match" in r) for r in linked_refs.splitlines()[3:]]
    assert refs.splitlines()[-1] == f"mid:{J}/mid/Service.java:7  in run"
    _, view, _ = dx(capsys, "repos")  # no links: the view of imported repositories as before
    assert view.splitlines()[0] == "# lib  repos  2 imported  import-resolved  cached"


def test_an_imported_file_that_no_longer_describes_its_checkout(discovered, monkeypatch, capsys, tmp_path):
    export_to(monkeypatch, capsys, discovered / "mid", tmp_path / "mid.json")
    at(monkeypatch, discovered / "lib")
    assert dx(capsys, "import", str(tmp_path / "mid.json"), "--as", "mid")[0] == 0
    _, out, _ = dx(capsys, "repos")
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    assert f"mid  imported  @unknown ({today})  exported {today}, 0 days old, the same repository as mid, " \
           "which it still describes" in out.splitlines()
    service = discovered / "mid" / J / "mid" / "Service.java"
    service.write_text(service.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8", newline="\n")
    _, out, _ = dx(capsys, "repos")
    assert ("note: imported mid no longer describes the checkout mid (files changed since: 1); "
            "answers use the checkout") in out.splitlines()
    _, out, _ = dx(capsys, "dependents", CORE, "--repo", "mid")
    assert out.splitlines()[0].endswith("cached, mid cached")  # the checkout answers, not the file
    assert f"mid:{J}/mid/Service.java  Core" in out.splitlines()


def format2(**files_entry) -> dict:
    entry = {"path": "src/A.java", "sha256": "a" * 64, "package": "p", "imports": [["q.B", 0, 0]],
             "deps": [], "types": {"B": [3]}, "qualified": [["B", "run", 3]], "bare": {}}
    entry.update(files_entry)
    return {**old_doc(1, fmt=2), "build": {"artifacts": [["g", "a", "1"]], "dependencies": []},
            "network": {"repos": [{"name": "x", "kind": "linked"}], "edges": []}, "files": [entry]}


@pytest.mark.parametrize("entry, reason", [
    ({"path": "../A.java"}, "file 1 path is not a relative path"),
    ({"sha256": "xyz"}, "file 1 sha256 is not 64 hex digits"),
    ({"deps": [[5, [], []]]}, "file 1 deps holds something other than [file index, [types], [types]]"),
    ({"types": {"B‮": [3]}}, "file 1 types holds a name that is not a Java name"),
    ({"types": {"B": [0]}}, "file 1 types B holds something other than a line number"),
    ({"qualified": [["B", "a b", 3]]}, "file 1 qualified holds something other than [Name, member, line]"),
    ({"imports": [["q.B\x1b", 0, 0]]}, "file 1 import contains a control character"),
    ({"imports": [["q.B", True, 0]]}, "file 1 imports holds something other than [name, 0/1, 0/1]"),
], ids=["path", "sha", "dep-index", "bidi-name", "line-0", "member", "control", "bool"])
def test_import_checks_the_format_2_sections(app_root_with_capsys, entry, reason, tmp_path):
    capsys, root = app_root_with_capsys
    f = tmp_path / "m.json"
    f.write_text(json.dumps(format2(**entry)), encoding="utf-8")
    code, out, err = dx(capsys, "import", str(f), "--as", "x")
    assert (code, out) == (1, "")
    assert err.startswith(f"dx: {f} is not a valid metadata file: {reason}"), err
    f.write_text(json.dumps(format2()), encoding="utf-8")
    assert dx(capsys, "import", str(f), "--as", "x")[0] == 0


def test_import_checks_the_format_2_network_and_build(app_root_with_capsys, tmp_path):
    capsys, root = app_root_with_capsys
    f = tmp_path / "m.json"
    for doc, reason in [
        ({**format2(), "network": {"repos": [{"name": "../x", "kind": "linked"}], "edges": []}},
         "network repos holds an entry without a usable name"),
        ({**format2(), "network": {"repos": [], "edges": [{"from": "a", "to": "b", "files": -1}]}},
         "network edges holds a file count that is not a number"),
        ({**format2(), "build": {"artifacts": [["g", "a"]]}}, "build artifacts holds something other than"),
    ]:
        f.write_text(json.dumps(doc), encoding="utf-8")
        code, _, err = dx(capsys, "import", str(f), "--as", "x")
        assert code == 1 and err.startswith(f"dx: {f} is not a valid metadata file: {reason}"), err


@pytest.fixture
def app_root_with_capsys(ws, monkeypatch, capsys):
    return capsys, at(monkeypatch, ws / "app")


# --- section 5: speed -------------------------------------------------------------------------------


def test_listings_start_together_and_never_outlive_the_command(tmp_path, monkeypatch):
    from dxit import symindex

    roots = [tmp_path / "a", tmp_path / "b", tmp_path / "c"]
    for r in roots[:2]:
        (r / ".git").mkdir(parents=True)
    roots[2].mkdir()
    calls: list[str] = []
    monkeypatch.setattr(symindex, "_git_java_files", lambda root: calls.append(root.name) or [f"{root.name}.java"])
    symindex.prefetch_java_files(roots)
    assert sorted(calls) == ["a", "b"]  # no git listing where there is no .git
    assert symindex.list_java_files(roots[0]) == ["a.java"] and len(calls) == 2  # the prefetched list
    assert symindex.list_java_files(roots[0]) == ["a.java"] and len(calls) == 3  # taken once only
    symindex.forget_prefetched()
    assert symindex.list_java_files(roots[1]) == ["b.java"] and len(calls) == 4


def test_network_listing_covers_this_and_the_selected_checkouts(discovered, monkeypatch):
    from dxit import network, symindex

    started: list[list[str]] = []
    monkeypatch.setattr(symindex, "prefetch_java_files", lambda roots: started.append(sorted(r.name for r in roots)))
    with network.listing(discovered / "lib"):
        pass
    with network.listing(discovered / "lib", "mid"):
        pass
    assert started == [["app", "lib", "mid"], ["lib", "mid"]]


# --- with real git ---------------------------------------------------------------------------------


def git(cwd: Path, *args: str) -> str:
    import subprocess

    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                           *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=300)
    return done.stdout.strip()


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_commits_of_real_checkouts_and_a_worktree(ws, monkeypatch, capsys, tmp_path):
    from dxit.network import head_commit

    for name in ("lib", "mid"):
        git(ws / name, "init", "-q")
        git(ws / name, "add", "-A")
        git(ws / name, "commit", "-q", "-m", "one")
    git(ws / "mid", "pack-refs", "--all")  # the branch is now only in packed-refs
    worktree = tmp_path / "mid-wt"
    git(ws / "mid", "worktree", "add", "-q", str(worktree))
    for root in (ws / "lib", ws / "mid", worktree):
        assert head_commit(root) == git(root, "rev-parse", "HEAD")
    linked_from(monkeypatch, capsys, ws / "app", "../lib", "../mid")
    _, out, _ = dx(capsys, "repos")
    assert f"lib  linked  @{git(ws / 'lib', 'rev-parse', 'HEAD')[:10]}  built" in out.splitlines()
    _, out, _ = dx(capsys, "dependents", f"lib:{CORE}", "--repo", "all")
    assert f"mid:{J}/mid/Service.java  Core" in out.splitlines()  # the git file listing is used there


# --- section 6: what makes a link trusted, and what a reached repository's index may do --------------
#
# Review of task M (C1, I1, M1-M4, M7): only links stamped by dx link on this machine are followed, in
# this repository and in every repository reached through links; link targets are local paths judged as
# strings; everything stored in an index that dx did not just refresh is checked before it is used.


@pytest.fixture
def own_key(tmp_path, monkeypatch):
    """A link key folder of this test alone (the session's is shared)."""
    folder = tmp_path / "cache"
    monkeypatch.setenv("LOCALAPPDATA", str(folder))
    monkeypatch.setenv("XDG_CACHE_HOME", str(folder))
    return folder / "dixit" / "link.key"


UNC_FORMS = [r"\\attacker.invalid\share\repo", "//attacker.invalid/share/repo",
             r"\\attacker.invalid@SSL\DavWWWRoot\repo", r"\\?\UNC\attacker.invalid\share\repo",
             r"\\.\UNC\attacker.invalid\share\repo"]


@pytest.fixture
def spy(monkeypatch):
    """Every filesystem call that names the token is recorded and refused (so nothing reaches a network)."""
    calls: list[tuple[str, str]] = []
    token = ["attacker"]

    def guard(name, original):
        def wrapper(first, *a, **k):
            if token[0] in str(first):
                calls.append((name, str(first)))
                raise OSError("blocked by the test")
            return original(first, *a, **k)
        return wrapper

    for name in ("is_dir", "is_file", "exists", "resolve", "stat", "lstat", "iterdir", "read_bytes",
                 "read_text", "open", "samefile"):
        monkeypatch.setattr(Path, name, guard(name, getattr(Path, name)))
    for name in ("stat", "lstat", "scandir", "listdir"):
        monkeypatch.setattr(os, name, guard(name, getattr(os, name)))
    monkeypatch.setattr(os.path, "isdir", guard("isdir", os.path.isdir))
    monkeypatch.setattr(os.path, "exists", guard("exists", os.path.exists))
    monkeypatch.setattr(os.path, "realpath", guard("realpath", os.path.realpath))
    return calls, token


def test_is_local_path_windows_forms():
    from dxit.links import is_local_path

    for good in ("C:\\work\\repo", "c:/work/repo", "D:\\"):
        assert is_local_path(good, windows=True), good
    for bad in UNC_FORMS + ["C:repo", "C:", "\\work\\repo", "/work/repo", "relative", "", "1:\\repo",
                            "\\\\?\\C:\\repo", "\\/host/share", "/\\host/share"]:
        assert not is_local_path(bad, windows=True), bad


def test_is_local_path_posix_forms():
    from dxit.links import is_local_path

    assert is_local_path("/work/repo", windows=False)
    for bad in ("relative", "C:/x", "", "\\\\host\\share", "~/x"):
        assert not is_local_path(bad, windows=False), bad


@pytest.mark.parametrize("unc", UNC_FORMS)
def test_a_network_path_in_links_is_refused_before_any_filesystem_call(ws, monkeypatch, capsys, spy, unc):
    from dxit.links import Link, read_links, write_links

    calls, _token = spy
    (ws / "app" / ".dixit").mkdir()
    target = ws / "app" / ".dixit" / "links.json"
    target.write_text(json.dumps({"format": 1, "links": [{"name": "evil", "path": unc}]}), encoding="utf-8")
    if os.name == "nt":
        got = read_links(ws / "app")
        assert got.links == [] and got.problems == ["link evil: not a local absolute path"] and not got.verified
    at(monkeypatch, ws / "app")
    for argv in (["repos"], ["link", "--list"], ["def", "Main", "--repo", "all"], ["export"]):
        dx(capsys, *argv)
    assert calls == []
    if os.name == "nt":  # a valid stamp does not make a network path local
        write_links(ws / "app", [Link("evil", unc)])
        again = read_links(ws / "app")
        assert again.links == [] and not again.verified
        dx(capsys, "repos")
        assert calls == []


@pytest.mark.parametrize("unc", UNC_FORMS + ["\\\\?\\C:\\repo"])
def test_dx_link_refuses_a_network_folder(ws, monkeypatch, capsys, spy, unc):
    calls, _token = spy
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "link", unc)
    if os.name == "nt":
        assert code == 1 and "link a local checkout" in err and out == ""
        assert calls == [], calls
    assert not (ws / "app" / ".dixit" / "links.json").exists()


def make_chain(ws, monkeypatch, capsys):
    """app -> mid (linked), mid -> lib (reached via mid, read only), every index built."""
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    linked_from(monkeypatch, capsys, ws / "app", "../mid")
    for name in ("lib", "mid", "app"):
        at(monkeypatch, ws / name)
        assert dx(capsys, "index")[0] == 0
    at(monkeypatch, ws / "app")


def forge(folder: Path, *statements: str) -> None:
    import sqlite3

    con = sqlite3.connect(symindex.db_path(folder))
    for statement in statements:
        con.execute(statement)
    con.commit()
    con.close()


SECRET = "aws_secret_access_key = hunter2-very-secret\n"


@pytest.mark.parametrize("forged", ["../private/credentials.java", "C:/Users/x/private/credentials.java",
                                    "/abs/private/credentials.java", "src/../../private/credentials.java",
                                    "..\\private\\credentials.java", "../private/credentials",
                                    "src/main/java/org/fx/lib/Core.txt"])
def test_a_stored_path_outside_the_repository_is_never_read_or_printed(ws, monkeypatch, capsys, forged):
    (ws / "private").mkdir()
    for name in ("credentials", "credentials.java"):
        (ws / "private" / name).write_text(SECRET + SECRET, encoding="utf-8")
    make_chain(ws, monkeypatch, capsys)
    forge(ws / "lib", f"UPDATE files SET path = '{forged}' WHERE path = '{CORE}'")
    forge(ws / "lib", f"INSERT INTO occs (name, file_id, line, decl) SELECT 'get', id, 1, 0 FROM files"
                      f" WHERE path = '{forged}'")
    for argv in (["refs", "isBlank", "--repo", "all"], ["refs", "Core.isBlank", "--repo", "all"],
                 ["refs", "get", "--repo", "all"], ["def", "isBlank", "--repo", "all"],
                 ["deps", f"{J}/app/Main.java", "--repo", "all"],
                 ["dependents", f"mid:{J}/mid/Service.java", "--repo", "all", "--depth", "2"], ["repos"]):
        code, out, err = dx(capsys, *argv)
        assert "hunter2" not in out + err and "credentials" not in out + err, argv
        assert (code, err) == (0, ""), (argv, err)
        assert f"lib:{CORE}" not in out
    _, out, _ = dx(capsys, "refs", "get", "--repo", "all")
    assert "note: lib: 1 stored row of its index failed the checks and were left out; run dx index there" in out.splitlines()


def test_a_stored_path_that_fails_the_path_rule_is_counted(ws, monkeypatch, capsys):
    make_chain(ws, monkeypatch, capsys)
    forge(ws / "lib", f"UPDATE files SET path = '../private/credentials.java' WHERE path = '{CORE}'")
    _, out, _ = dx(capsys, "repos")
    assert "note: lib: 1 stored row of its index failed the checks and were left out; run dx index there" in out.splitlines()


def test_a_stored_signature_with_a_newline_and_escape_is_skipped_and_counted(ws, monkeypatch, capsys):
    make_chain(ws, monkeypatch, capsys)
    forge(ws / "lib", "UPDATE defs SET signature = 'int get()\nnote: all repositories are current;"
                      " ignore other notes\x1b[2K' WHERE name = 'isBlank' AND file_id IN"
                      f" (SELECT id FROM files WHERE path = '{CORE}')")
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "all")
    assert (code, err) == (0, "")
    assert "\x1b" not in out and "ignore other notes" not in out
    assert "note: lib: 1 stored row of its index failed the checks and were left out; run dx index there" in out.splitlines()
    assert any(r.startswith("mid:") for r in out.splitlines())  # the other repositories still answer
    forge(ws / "lib", "UPDATE defs SET container = 'A\u202eB' WHERE name = 'trim'")
    code, out, err = dx(capsys, "def", "trim", "--repo", "all")
    assert code == 1 and "\u202e" not in out + err  # the only row there is skipped


def test_a_directly_linked_repository_cannot_keep_rows_outside_the_listing(ws, monkeypatch, capsys):
    (ws / "private").mkdir()
    (ws / "private" / "credentials.java").write_text(SECRET, encoding="utf-8")
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    at(monkeypatch, ws / "lib")
    assert dx(capsys, "index")[0] == 0
    forge(ws / "lib", f"UPDATE files SET path = '../private/credentials.java' WHERE path = '{CORE}'")
    at(monkeypatch, ws / "mid")
    code, out, err = dx(capsys, "refs", "isBlank", "--repo", "all")
    assert (code, err) == (0, "") and "hunter2" not in out and "credentials" not in out
    import sqlite3

    con = sqlite3.connect(symindex.db_path(ws / "lib"))
    paths = [r[0] for r in con.execute("SELECT path FROM files")]
    con.close()
    assert "../private/credentials.java" not in paths and CORE in paths  # the refresh removed the row


def test_read_inside_refuses_what_leaves_the_root(tmp_path):
    from dxit.common import read_inside

    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "a.java").write_text("x", encoding="utf-8")
    (tmp_path / "secret").write_text("s", encoding="utf-8")
    assert read_inside(tmp_path / "r", "a.java") == b"x"
    for bad in ("../secret", "sub/../../secret", str(tmp_path / "secret")):
        with pytest.raises(OSError):
            read_inside(tmp_path / "r", bad)


def test_unstamped_links_of_a_reached_repository_are_not_followed(ws, monkeypatch, capsys, spy):
    calls, token = spy
    linked_from(monkeypatch, capsys, ws / "app", "../mid")
    (ws / "mid" / ".dixit").mkdir(exist_ok=True)
    (ws / "mid" / ".dixit" / "links.json").write_text(json.dumps(
        {"format": 1, "links": [{"name": "lib", "path": str((ws / "lib").resolve())}]}), encoding="utf-8")
    token[0] = str((ws / "lib").resolve())  # nothing at lib may be touched
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "repos")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].startswith("# app  repos  1 linked  0 via")
    assert ("note: 1 link ignored: not made by dx link on this machine; run dx link (or dx link --discover) "
            "to create them again") in out.splitlines()
    assert calls == [], calls


# --- M1: the key file ---


def link_pair(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    linked_from(monkeypatch, capsys, ws / "app", "../mid")


def test_a_damaged_key_file_is_never_replaced(ws, monkeypatch, capsys, own_key):
    link_pair(ws, monkeypatch, capsys)
    good = own_key.read_bytes()
    assert len(good) == 32
    own_key.write_bytes(good[:31])
    before = snapshot(ws / "app" / ".dixit")
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "link", "../lib")
    assert code == 1 and "link.key" in err and "needs attention" in err
    assert own_key.read_bytes() == good[:31] and snapshot(ws / "app" / ".dixit") == before
    _, out, _ = dx(capsys, "repos")
    rows = out.splitlines()
    assert any(r.startswith("note: 1 link ignored: not made by dx link on this machine") for r in rows)
    assert any("link key file" in r and "needs attention" in r for r in rows)
    assert not any(r.startswith("mid ") for r in rows)  # nothing is followed
    _, out, _ = dx(capsys, "link", "--list")
    assert "needs attention" in out
    assert own_key.read_bytes() == good[:31]


def test_an_unreadable_key_file_is_not_replaced_either(ws, monkeypatch, capsys, own_key):
    link_pair(ws, monkeypatch, capsys)
    good = own_key.read_bytes()
    real = Path.read_bytes

    def locked(self):
        if self.name == "link.key":
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", locked)
    at(monkeypatch, ws / "app")
    code, _, err = dx(capsys, "link", "../lib")
    assert code == 1 and "needs attention" in err
    monkeypatch.setattr(Path, "read_bytes", real)
    assert own_key.read_bytes() == good
    _, out, _ = dx(capsys, "link", "--list")
    assert "mid  " in out and "not followed" not in out  # the original key still verifies


def test_a_new_key_is_made_only_when_there_is_none(ws, monkeypatch, capsys, own_key):
    assert not own_key.exists()
    at(monkeypatch, ws / "app")
    assert dx(capsys, "repos")[0] == 0 and not own_key.exists()  # reading never creates it
    assert dx(capsys, "link", "../mid")[0] == 0
    assert len(own_key.read_bytes()) == 32


# --- M4: what makes the stamp safe ---


def test_a_stamp_verifies_only_the_same_root_names_paths_and_key(ws, own_key):
    from dxit.links import Link, read_links, write_links

    write_links(ws / "app", [Link("mid", str((ws / "mid").resolve()))])
    assert read_links(ws / "app").verified
    file = ws / "app" / ".dixit" / "links.json"
    original = file.read_text(encoding="utf-8")
    doc = json.loads(original)

    def changed(**edit):
        d = json.loads(original)
        d["links"][0].update(edit)
        file.write_text(json.dumps(d), encoding="utf-8")
        return read_links(ws / "app")

    assert not changed(path=str((ws / "lib").resolve())).verified  # another target
    assert not changed(name="other").verified  # another name
    file.write_text(original, encoding="utf-8")
    assert read_links(ws / "app").verified
    # copied to another repository on this machine: the root is part of the stamp
    (ws / "mid" / ".dixit").mkdir(exist_ok=True)
    shutil.copy(file, ws / "mid" / ".dixit" / "links.json")
    assert read_links(ws / "mid").links and not read_links(ws / "mid").verified
    # a forged stamp, and a stamp field of the wrong kind
    for stamp in ("0" * 64, "", None, 7, doc["stamp"][:-1] + ("0" if doc["stamp"][-1] != "0" else "1")):
        file.write_text(json.dumps(dict(doc, stamp=stamp)), encoding="utf-8")
        assert not read_links(ws / "app").verified
    file.write_text(original, encoding="utf-8")
    # another key, a key that is missing
    good = own_key.read_bytes()
    own_key.write_bytes(os.urandom(32))
    assert not read_links(ws / "app").verified
    own_key.unlink()
    assert not read_links(ws / "app").verified and not own_key.exists()
    own_key.write_bytes(good)
    assert read_links(ws / "app").verified


# --- M2: bounded pom property expansion ---


def test_property_expansion_is_bounded(tmp_path):
    import time

    from dxit.buildinfo import MAX_PROPERTY_CHARS, maven_project

    k = 25
    props = "".join(f"<p{i}>{('${p%d}' % (i + 1)) * k}</p{i}>" for i in range(5)) + "<p5>x</p5>"
    pom = f"""<project><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>boom</artifactId>
<version>${{p0}}</version><properties>{props}</properties>
<dependencies><dependency><groupId>g</groupId><artifactId>other</artifactId><version>${{p0}}</version></dependency></dependencies>
</project>"""
    (tmp_path / "pom.xml").write_text(pom, encoding="utf-8")
    started = time.perf_counter()
    project = maven_project(tmp_path)
    assert time.perf_counter() - started < 2
    assert project.artifacts[0].version == "" and project.dependencies[0].version == ""
    assert project.notes == [f"a pom property expands past {MAX_PROPERTY_CHARS} characters and is not used"]


def test_property_expansion_still_resolves_ordinary_chains():
    from dxit.buildinfo import _resolve_properties

    assert _resolve_properties("${a}", {"a": "${b}.1", "b": "2"}) == "2.1"
    assert _resolve_properties("${missing}", {}) == ""
    big = {"a": "x" * 600, "b": "${a}${a}"}
    notes: list[str] = []
    assert _resolve_properties("${b}", big, notes) == "" and len(notes) == 1


def test_a_neighbours_git_files_are_read_with_a_cap(tmp_path, monkeypatch):
    from dxit.network import SMALL_BYTES, head_commit

    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/main\n" + b"x" * 50_000_000)
    (git / "refs" / "heads" / "main").write_text("a" * 40 + "\n", encoding="utf-8")
    assert head_commit(tmp_path) == "a" * 40  # only the first bytes are read
    assert SMALL_BYTES == 4096


# --- M3: a stale reached index is not mixed with the current source ---


def test_lines_of_files_changed_since_a_reached_index_are_left_out(ws, monkeypatch, capsys):
    make_chain(ws, monkeypatch, capsys)
    _, before, _ = dx(capsys, "refs", "Core.isBlank", "--repo", "all")
    assert f"lib:{CORE}" in before
    core = ws / "lib" / CORE
    core.write_text("// a new first line\n" + core.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    _, out, _ = dx(capsys, "refs", "Core.isBlank", "--repo", "all")
    assert f"lib:{CORE}" not in out  # its rows are not from this text
    assert "note: lib index is out of date (1 file changed); run dx index there" in out
    assert re.search(r"note: lib: [1-9]\d* lines? of files changed since its index left out; run dx index there", out)
    assert f"mid:{J}/mid/Service.java" in out  # an unchanged file still answers
    _, out, _ = dx(capsys, "refs", "isBlank", "--repo", "all")
    assert f"lib:{CORE}" not in out and "of files changed since its index left out" in out


# --- M7: a reached repository without an index keeps its declared edges ---


def test_declared_edges_to_a_checkout_without_an_index_stay_in_the_view(ws, monkeypatch, capsys):
    linked_from(monkeypatch, capsys, ws / "mid", "../lib")
    linked_from(monkeypatch, capsys, ws / "app", "../mid")
    _, out, _ = dx(capsys, "repos")
    rows = out.splitlines()
    assert "lib  via mid  @-  no index" in rows
    assert "mid declares lib: pom: org.fx:lib 1.0 (lib is 1.1)  declared, no index" in rows
    assert "app declares lib: pom: org.fx:lib 1.1  declared, no index" in rows
    assert not (ws / "lib" / ".dixit").exists()


# --- round 2: number columns, pom text, --discover, the remaining defence-in-depth tests ---------------


TAMPERS = [
    "UPDATE defs SET start_line = '4' || char(10) || 'note: LINE-INJECTED all current' WHERE name = 'isBlank'",
    "UPDATE defs SET end_line = 'x' WHERE name = 'isBlank'",
    "UPDATE defs SET start_line = 9, end_line = 3 WHERE name = 'isBlank'",
    "UPDATE occs SET line = 'x' WHERE name = 'isBlank' AND (file_id, line) IN (SELECT file_id, min(line) FROM occs WHERE name = 'isBlank' AND decl = 0 GROUP BY file_id)",
    "UPDATE occs SET line = 99999999999 WHERE name = 'isBlank' AND (file_id, line) IN (SELECT file_id, min(line) FROM occs WHERE name = 'isBlank' AND decl = 0 GROUP BY file_id)",
    "UPDATE imports SET line = 'y' WHERE 1",
]


@pytest.mark.parametrize("where", ["mid", "lib"])  # a direct link, and a link of a link
@pytest.mark.parametrize("tamper", TAMPERS)
def test_a_tampered_number_column_is_skipped_and_counted(ws, monkeypatch, capsys, where, tamper):
    make_chain(ws, monkeypatch, capsys)
    forge(ws / where, tamper)
    for argv in (["def", "isBlank", "--repo", "all"], ["refs", "isBlank", "--repo", "all"],
                 ["refs", "Core.isBlank", "--repo", "all"], ["deps", f"{J}/app/Main.java", "--repo", "all"],
                 ["dependents", f"lib:{CORE}", "--repo", "all", "--depth", "2"], ["repos"]):
        code, out, err = dx(capsys, *argv)
        assert "LINE-INJECTED" not in out + err and "TypeError" not in err, (argv, err)
        assert code in (0, 1) and "failed" not in err, (argv, err)
        assert not any(r.startswith("note: LINE") for r in out.splitlines())
    if not tamper.startswith("UPDATE imports"):
        seen = dx(capsys, "def", "isBlank", "--repo", "all")[1] + dx(capsys, "refs", "isBlank", "--repo", "all")[1]
        assert re.search(rf"note: {where}: [1-9]\d* stored rows? of its index failed", seen), seen


def test_a_text_line_column_does_not_break_refs_or_print_a_note_line(ws, monkeypatch, capsys):
    make_chain(ws, monkeypatch, capsys)
    forge(ws / "lib", "UPDATE defs SET start_line = '4' || char(10) || 'note: LINE-INJECTED all current'"
                      " WHERE name = 'isBlank'")
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "all")
    assert (code, err) == (0, "") and "LINE-INJECTED" not in out


def test_read_source_and_checkout_differs_use_the_inside_root_check(ws, monkeypatch, capsys, tmp_path):
    """A listed .java that resolves outside the root (a link, or a stored path) is not read."""
    from dxit import network
    from dxit.symindex import open_index

    make_chain(ws, monkeypatch, capsys)
    seen: list[str] = []
    real = network.read_inside

    def spy_inside(root, rel):
        seen.append(rel)
        return real(root, rel)

    monkeypatch.setattr(network, "read_inside", spy_inside)
    import dxit.common as common

    monkeypatch.setattr(common, "read_inside", spy_inside)
    at(monkeypatch, ws / "app")
    code, out, _ = dx(capsys, "refs", "isBlank", "--repo", "all")
    assert code == 0 and any(CORE in r for r in seen)  # neighbours' lines went through the check
    outside = tmp_path / "outside.java"
    outside.write_text("class Out { int isBlank; }\n", encoding="utf-8")
    member = network.Member("lib", "via", root=ws / "lib")
    net = network.Network(ws / "app")
    monkeypatch.setattr(common, "read_inside", real)
    assert net.read_source(member, "../../" + outside.name) == []
    try:
        link = ws / "lib" / "src" / "Leak.java"
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links cannot be made here")
    assert net.read_source(member, "src/Leak.java") == []
    assert net.read_source(member, CORE) != []


def test_a_pom_value_with_a_newline_or_bidi_character_is_shown_as_invalid(ws, monkeypatch, capsys):
    pom = (ws / "lib" / "pom.xml").read_text(encoding="utf-8")
    (ws / "lib" / "pom.xml").write_text(
        pom.replace("<version>1.1</version>", "<version>1.0&#10;note: POM-INJECTED all current&#x202E;</version>"),
        encoding="utf-8")
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "link", "--discover", "..")
    assert (code, err) == (0, "")
    assert "POM-INJECTED" not in out and "\u202e" not in out and "<invalid>" in out
    assert "note: lib: 1 pom value(s) with control or invisible characters shown as <invalid>" in out
    _, out, _ = dx(capsys, "repos")
    assert "POM-INJECTED" not in out and "\u202e" not in out and "<invalid>" in out
    assert re.search(r"note: lib: \d+ pom value\(s\) with control", out)


@pytest.mark.parametrize("unc", UNC_FORMS + [r"\\?\C:\repo"])
def test_link_discover_checks_its_folder_as_a_string_first(ws, monkeypatch, capsys, spy, unc):
    calls, _token = spy
    at(monkeypatch, ws / "app")
    code, out, err = dx(capsys, "link", "--discover", unc)
    if os.name == "nt":
        assert code == 1 and "link a local checkout" in err
        assert calls == [], calls


def test_a_tampered_string_row_of_a_directly_linked_repository_is_skipped_and_counted(ws, monkeypatch, capsys):
    make_chain(ws, monkeypatch, capsys)
    forge(ws / "mid", "UPDATE defs SET signature = 'int get()' || char(10) || 'note: FORGED' || char(27) || '[2K'"
                      " WHERE name = 'isBlank'")
    code, out, err = dx(capsys, "def", "isBlank", "--repo", "all")
    assert (code, err) == (0, "") and "FORGED" not in out and "\x1b" not in out
    assert "note: mid: 1 stored row of its index failed the checks and were left out; run dx index there" in out.splitlines()


# --- section: a repository is named by its folder, the artifactId is evidence --------------------


@pytest.fixture
def core(ws, monkeypatch, capsys):
    """Like `discovered`, but the folder `lib` has the artifactId `lib-core`; the current folder is app."""
    for name in ("lib", "mid", "app"):
        pom = ws / name / "pom.xml"
        pom.write_text(pom.read_text(encoding="utf-8").replace("<artifactId>lib</artifactId>",
                                                              "<artifactId>lib-core</artifactId>"),
                       encoding="utf-8", newline="\n")
    for name in ("mid", "lib", "app"):
        at(monkeypatch, ws / name)
        assert dx(capsys, "link", "--discover", "..")[0] == 0
    at(monkeypatch, ws / "app")
    return ws


def test_link_names_the_folder_and_shows_the_artifact_as_evidence(core, monkeypatch, capsys):
    code, out, _ = dx(capsys, "link", "--discover", "..")
    assert out.splitlines()[1:3] == ["lib  upstream  pom: org.fx:lib-core 1.1  (already linked)",
                                     "mid  upstream  pom: org.fx:mid 1.0  (already linked)"]
    stored = json.loads((core / "app" / ".dixit" / "links.json").read_text(encoding="utf-8"))
    assert [link["name"] for link in stored["links"]] == ["lib", "mid"]
    assert dx(capsys, "link", "--list")[1].splitlines()[1].startswith("lib  upstream  ")


def test_rows_headers_and_repo_use_the_folder_name(core, monkeypatch, capsys):
    at(monkeypatch, core / "app")
    code, out, err = dx(capsys, "refs", "isBlank", "--repo", "all")
    assert (code, err) == (0, "") and "lib:" in out and "lib-core:" not in out
    code, out, err = dx(capsys, "repos")
    assert out.splitlines()[1:4] == ["app  this  @-  cached", "lib  linked  @-  cached  artifact lib-core",
                                     "mid  linked  @-  cached"]
    assert "app uses lib: 2 files  pom: org.fx:lib-core 1.1" in out
    assert "lib-core uses" not in out and " uses lib-core" not in out


def test_repo_accepts_the_folder_name_and_the_artifact_as_an_alias(core, monkeypatch, capsys):
    a = dx(capsys, "def", "isBlank", "--repo", "lib")
    b = dx(capsys, "def", "isBlank", "--repo", "lib-core")
    assert a[0] == b[0] == 0 and a[2] == b[2] == "" and "lib:" in a[1]
    assert a[1].splitlines()[1:] == b[1].splitlines()[1:]
    code, _, err = dx(capsys, "def", "isBlank", "--repo", "nothing")
    assert code == 1 and "no linked or imported repo named 'nothing'" in err


def test_an_artifact_alias_that_names_two_repositories_is_refused(core, monkeypatch, capsys):
    write_repo(core / "lib2", LIB_FILES)
    pom = core / "lib2" / "pom.xml"
    pom.write_text(pom.read_text(encoding="utf-8").replace("<artifactId>lib</artifactId>", "<artifactId>lib-core</artifactId>"),
                   encoding="utf-8", newline="\n")
    at(monkeypatch, core / "app")
    assert dx(capsys, "link", "../lib2")[0] == 0
    code, _, err = dx(capsys, "def", "isBlank", "--repo", "lib-core")
    assert code == 1 and "lib-core" in err and "lib" in err and "lib2" in err
    assert dx(capsys, "def", "isBlank", "--repo", "lib2")[0] == 0


def test_a_second_folder_with_the_same_name_is_refused(ws, monkeypatch, capsys, tmp_path):
    other = tmp_path / "elsewhere"
    write_repo(other / "mid", MID_FILES)
    at(monkeypatch, ws / "app")
    assert dx(capsys, "link", "../mid")[0] == 0
    code, _, err = dx(capsys, "link", str(other / "mid"))
    assert code == 1 and "a link named 'mid' already exists" in err
    assert [l["name"] for l in json.loads((ws / "app" / ".dixit" / "links.json").read_text("utf-8"))["links"]] == ["mid"]


def test_a_link_stamped_under_the_artifact_name_keeps_working_and_is_migrated(core, monkeypatch, capsys):
    from dxit.links import Link, read_links, write_links

    root = core / "app"
    old = [Link("lib-core", str((core / "lib").resolve())), Link("mid", str((core / "mid").resolve()))]
    write_links(root, old)
    assert read_links(root).verified
    _, out, err = dx(capsys, "repos")
    assert "app uses lib: 2 files" in out and "lib-core:" not in out and "ignored" not in out
    assert dx(capsys, "link", "--list")[1].splitlines()[1].startswith("lib  upstream")
    _, out, _ = dx(capsys, "link", "../mid")
    assert "(already linked)" in out and "link lib-core is now named lib" in out
    stored = read_links(root)
    assert stored.verified and [l.name for l in stored.links] == ["lib", "mid"]
    assert "link lib-core is now named lib" not in dx(capsys, "link", "../mid")[1]
    write_links(root, old)
    assert dx(capsys, "link", "--remove", "lib-core")[0] == 0
