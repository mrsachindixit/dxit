import json
import os
import shutil
import subprocess
from contextlib import chdir
from pathlib import Path

import pytest

from dxit.cli import main
from dxit.githistory import db_path as history_db_path
from dxit.insights.multi import NETWORK_TEST_NOTE, _version_comparison, _version_key, build_multi_facts, latest_tag
from dxit.insights.render import decode_embedded_facts, render_report
from dxit.symindex import db_path as java_db_path

NOW = "2026-01-01T00:00:00+00:00"


def git(repo, *args, env=None):
    full = {**os.environ, **(env or {})}
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=full,
                   check=True, capture_output=True)


def initialise(root):
    root.mkdir(parents=True)
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local")
    git(root, "config", "user.email", "local@example.com")


def commit(repo, author, date, changes, subject):
    for path, text in changes.items():
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "-A")
    stamp = f"{date}T12:00:00+00:00"
    env = {
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
        "GIT_AUTHOR_NAME": author, "GIT_COMMITTER_NAME": author,
        "GIT_AUTHOR_EMAIL": "private@example.com", "GIT_COMMITTER_EMAIL": "private@example.com",
    }
    git(repo, "commit", "-q", "--allow-empty", "-m", subject, env=env)


def pom(artifact, version, dependency=None):
    dependencies = ""
    if dependency:
        dep_artifact, dep_version = dependency
        dependencies = (f"<dependencies><dependency><groupId>test</groupId><artifactId>{dep_artifact}</artifactId>"
                        f"<version>{dep_version}</version></dependency></dependencies>")
    return ("<project><modelVersion>4.0.0</modelVersion><groupId>test</groupId>"
            f"<artifactId>{artifact}</artifactId><version>{version}</version>{dependencies}</project>\n")


def embedded_facts(html):
    return decode_embedded_facts(html)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is needed to execute the report route codec")
def test_hash_route_round_trip_as_data():
    html = render_report({"repository": {"name": "sample"}})
    codec = html.split("// ROUTE_CODEC_START", 1)[1].split("\n", 1)[1].split("// ROUTE_CODEC_END", 1)[0]
    script = codec + r'''
const cases = [
  { repo: "jsoup", view: "hotspots", folder: "src/main", language: "java" },
  { repo: "a b&=#雪", view: "code-graph", folder: "src/a b&=#雪", language: "all" },
  { repo: null, view: "portfolio-summary", folder: "", language: "python" },
];
for (const expected of cases) {
  const got = decodeRouteHash(encodeRouteHash(expected));
  const actual = { repo: got.repo, view: got.view, folder: got.folder, language: got.language };
  if (JSON.stringify(actual) !== JSON.stringify(expected)) throw new Error(JSON.stringify({ expected, actual }));
}
if (decodeRouteHash("#hotspots").view !== "hotspots") throw new Error("legacy view fragment");
if (decodeRouteHash("#repo=jsoup&view=javascript%3Aalert(1)").view !== "summary") throw new Error("invalid view accepted");
'''
    result = subprocess.run(["node", "--eval", script], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_version_selection_is_natural_and_unknown_comparisons_are_not_skew():
    assert sorted(["v1.9.0", "v1.10.0", "v1.2.0"], key=_version_key) == ["v1.2.0", "v1.9.0", "v1.10.0"]
    assert _version_comparison("maven", "1.0", "v1.0.0") == "matches"
    assert _version_comparison("maven", "1.0", "v2.0.0") == "skew"
    assert _version_comparison("npm", "latest", "2.0.0") == "unknown"
    assert _version_comparison("npm", "^1.0.0", "2.0.0") == "skew"
    assert _version_comparison("npm", "^1.0.0", "1.9.0") == "matches"
    assert _version_comparison("maven", "", "2.0.0") == "unknown"


@pytest.mark.slow
def test_latest_tag_includes_a_tag_outside_the_current_branch(tmp_path):
    root = tmp_path / "tags"
    initialise(root)
    commit(root, "Alice", "2025-01-01", {"pom.xml": pom("tags", "1.0.0")}, "base")
    git(root, "switch", "-q", "-c", "release")
    commit(root, "Alice", "2025-01-02", {"docs.md": "release\n"}, "release")
    git(root, "tag", "v9.0.0")
    git(root, "switch", "-q", "-")
    assert latest_tag(root) == "v9.0.0"


@pytest.fixture(scope="module")
def network(tmp_path_factory):
    workspace = tmp_path_factory.mktemp("insights-multi") / "ws"
    app, mid, lib, gone = (workspace / name for name in ("app", "mid", "lib", "gone"))
    for root in (app, mid, lib, gone):
        initialise(root)

    commit(lib, "Alice", "2025-09-01", {
        "pom.xml": pom("lib-core", "2.0.0"),
        "src/main/java/test/lib/Core.java": "package test.lib; public class Core { }\n",
    }, "PROJ-8 old lib change")
    git(lib, "tag", "v1.9.0")
    commit(lib, "Alice", "2025-11-01", {
        "src/main/java/test/lib/Core.java": "package test.lib; public class Core { public static int n = 2; }\n",
    }, "release lib 2")
    git(lib, "tag", "v2.0.0")  # HEAD moves beyond this tag below.
    commit(lib, "Alice", "2025-11-02", {"docs/history.md": "two\n"}, "document lib two")
    commit(lib, "Alice", "2025-11-03", {"docs/history.md": "two\nthree\n"}, "document lib three")
    commit(lib, "Bob", "2025-12-01", {"docs/current.md": "current\n"}, "PROJ-7 coordinate lib")

    commit(mid, "Bob", "2025-09-20", {
        "pom.xml": pom("mid-art", "1.0.0", ("lib-core", "1.0.0")),
        "src/main/java/test/mid/Service.java": "package test.mid; import test.lib.Core; public class Service { Core value; }\n",
    }, "PROJ-8 outside the window")
    commit(mid, "Bob", "2025-11-04", {"docs/mid.md": "one\n"}, "document mid one")
    commit(mid, "Bob", "2025-11-05", {"docs/mid.md": "one\ntwo\n"}, "document mid two")
    commit(mid, "Bob", "2025-12-08", {"docs/current.md": "current\n"}, "PROJ-7 coordinate mid")
    commit(mid, "Alice", "2025-12-09", {"docs/current.md": "current\nnext\n"}, "ordinary mid follow-up")

    commit(app, "Alice", "2025-10-01", {
        "pom.xml": pom("app", "1.0.0", ("mid-art", "1.0.0")),
        "src/main/java/test/app/Main.java": "package test.app; import test.mid.Service; public class Main { Service value; }\n",
    }, "initial app")
    commit(app, "Alice", "2025-10-02", {"docs/app.md": "one\n"}, "document app")
    commit(app, "Bob", "2025-10-03", {"docs/app.md": "one\ntwo\n"}, "update <img src=x onerror=alert(1)>")
    commit(gone, "Alice", "2025-10-01", {"pom.xml": pom("gone", "1.0.0")}, "initial gone")

    # Links are made through dx itself, so their stamps exercise the normal trusted-network path.
    with chdir(mid):
        assert main(["link", "../lib"]) == 0
    with chdir(app):
        assert main(["link", "../mid"]) == 0
        assert main(["link", "../gone"]) == 0
    gone.rename(workspace / "moved")  # the stamped link now names a missing checkout (Windows-safe)

    assert not (lib / ".dixit").exists()
    facts = build_multi_facts(app, now=NOW, graph=True)  # automatic portfolio default with live links
    return {"workspace": workspace, "app": app, "mid": mid, "lib": lib,
            "facts": facts, "html": render_report(facts)}


@pytest.mark.slow
def test_multi_switcher_structured_uses_skew_coupling_and_canonical_paths(network):
    document, html = network["facts"], network["html"]
    assert document["mode"] == "multi"
    assert document["current"] == "app"
    assert document["initial_view"] == "all"
    assert document["requested_repositories"] == "auto"
    assert document["selection"] == "all"
    assert document["repository_order"] == ["app", "mid", "lib"]
    assert [row["name"] for row in document["network"]["repositories"]] == ["app", "mid", "lib"]
    assert 'id="repository-switcher"' in html
    assert "Portfolio" in html
    assert "applyRoute(initialRoute" in html
    assert "hasMultipleRepositories" in html
    assert 'data-guide-target="guide-repository-network"' in html
    assert 'id="portfolio-findings"' in html
    assert 'id="network-health-table"' in html
    for row in document["network"]["repositories"]:
        assert row["files"] > 0 and row["lines"] > 0
        assert row["languages"] and row["weeks"]
        assert {"bus_factor", "last_commit", "index_freshness", "index_status"} <= row.keys()
    pair = document["network"]["cross_repository_coupling"][0]
    assert pair["languages"]["markdown"]["matching_commits"] == 2

    edges = {(row["source"], row["target"]): row for row in document["network"]["edges"]}
    assert set(edges) == {("app", "mid"), ("mid", "lib")}
    assert edges[("app", "mid")]["files"] == 1
    assert edges[("mid", "lib")]["files"] == 1
    skew = edges[("mid", "lib")]
    assert skew["version_skew"] is True
    declaration = skew["declarations"][0]
    assert declaration["artifact"] == "lib-core"
    assert declaration["declared_version"] == "1.0.0"
    assert declaration["used_version"] == "v2.0.0"
    assert declaration["version_source"] == "latest tag"
    assert declaration["comparison"] == "skew"
    fallback = edges[("app", "mid")]["declarations"][0]
    assert fallback["used_version"] == "1.0.0"
    assert fallback["version_source"] == "project version"
    assert fallback["comparison"] == "matches"
    assert edges[("app", "mid")]["version_skew"] is False
    assert "⚠ version skew" in html

    pairs = document["network"]["cross_repository_coupling"]
    assert len(pairs) == 1
    pair = pairs[0]
    assert (pair["a"], pair["b"], pair["label"], pair["tickets"]) == ("mid", "lib", "inferred", ["PROJ-7"])
    assert pair["first_date"] == "2025-12-01"
    assert pair["last_date"] == "2025-12-08"  # exactly seven days is inclusive
    assert pair["matching_commits"] == 2
    assert {row["subject"] for row in pair["evidence"]} == {"PROJ-7 coordinate lib", "PROJ-7 coordinate mid"}
    assert all(len(row["hash"]) == 40 and row["date"] for row in pair["evidence"])
    assert "PROJ-8" not in json.dumps(pairs)

    collaboration = document["network"]["collaboration"]
    assert collaboration["nodes"] == [{"author": "Alice", "commits": 7}, {"author": "Bob", "commits": 6}]
    assert collaboration["edges"] == [
        {"a": "Alice", "b": "Bob", "weight": 2,
         "evidence": ["app:docs/app.md", "mid:docs/current.md"], "evidence_omitted": 0},
    ]
    for repository in document["repositories"]:
        trends = repository["complexity_trends"]
        assert trends["sample_limit"] == 20 and trends["blob_read_cap"] == 400
        assert len(trends["files"]) <= 10 and len(trends["files"][0]["points"]) <= 20

    people = {row["author"]: row for row in document["network"]["people"]}
    assert set(people) == {"Alice", "Bob"}
    assert all(row["repository_count"] == 3 for row in people.values())
    assert [row["repository"] for row in people["Alice"]["repositories"]] == ["app", "mid", "lib"]
    assert people["Alice"]["commits"] == 7
    assert people["Bob"]["commits"] == 6

    for facts in document["repositories"]:
        name = facts["repository"]["name"]
        prefix = name + ":"
        assert all(path.startswith(prefix) for path in facts["files"]["paths"])
        assert all(row["path"].startswith(prefix) for row in facts["hotspots"])
        assert all(row["path"].startswith(prefix) for row in facts["knowledge"]["files"])
        assert all(path.startswith(prefix) for row in facts["recent_commits"] for path in row["files"])
    risk = {row["repository"]: row for row in document["network"]["knowledge_risk"]}
    assert risk["mid"]["measured_files"] == 4
    assert risk["mid"]["files_with_main_author"] + risk["mid"]["files_without_main_author"] == 4
    assert NETWORK_TEST_NOTE in document["network"]["notes"]
    assert any(row["kind"] == "missing" and "gone" in row["reason"] and "not a folder" in row["reason"]
               for row in document["network"]["skipped"])
    assert any("gone" in note for note in document["network"]["notes"])

    encoded = json.dumps(document)
    assert str(network["workspace"]) not in encoded
    assert network["workspace"].as_posix() not in encoded
    assert str(network["workspace"]) not in html
    assert network["workspace"].as_posix() not in html
    assert "update <img src=x onerror=alert(1)>" not in html
    assert "update <img src=x onerror=alert(1)>" in json.dumps(embedded_facts(html))
    plain_html = render_report(document, compress=False)
    assert "update \\u003cimg src=x onerror=alert(1)\\u003e" in plain_html
    assert "innerHTML" not in html
    remaining = html.replace("https://github.com/mrsachindixit/dxit", "").replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in remaining
    assert "https://" not in remaining


@pytest.mark.slow
def test_cli_all_no_names_is_global_and_indirect_checkout_stays_unwritten(network, tmp_path, capsys):
    target = tmp_path / "anonymous.html"
    assert main(["insights", "report", str(network["app"]), "--repo", "all", "--no-names",
                 "--no-graph", "--out", str(target)]) == 0
    capsys.readouterr()
    html = target.read_text(encoding="utf-8")
    document = embedded_facts(html)
    by_name = {row["repository"]["name"]: row for row in document["repositories"]}
    # Alice leads globally, while Bob leads inside mid. Labels therefore differ from a local mapping.
    assert by_name["lib"]["activity"]["contributors"][0]["author"] == "dev 1"
    assert [row["author"] for row in by_name["mid"]["activity"]["contributors"]] == ["dev 2", "dev 1"]
    assert {row["author"] for row in document["network"]["people"]} == {"dev 1", "dev 2"}
    assert "Alice" not in json.dumps(document)
    assert "Bob" not in json.dumps(document)
    assert "Alice" not in html and "Bob" not in html
    assert str(network["workspace"]) not in html and network["workspace"].as_posix() not in html
    assert all(not row["graph"]["enabled"] for row in document["repositories"])
    assert all(not edge["code_use_checked"] for edge in document["network"]["edges"])
    assert any("--no-graph" in note and "declarations only" in note for note in document["network"]["notes"])

    # app and mid may use normal caches; lib is indirect and even graph=True above stayed memory-only.
    assert history_db_path(network["app"]).is_file()
    assert history_db_path(network["mid"]).is_file()
    assert java_db_path(network["mid"]).is_file()
    assert not (network["lib"] / ".dixit").exists()
    assert by_name["lib"]["history"]["cache_writable"] is False
    assert any("read-only" in note.lower() and "memory" in note.lower() for note in by_name["lib"]["notes"])


@pytest.mark.slow
def test_cli_selected_repositories_aliases_and_unknown_or_malformed_selection(network, tmp_path, capsys):
    selected = tmp_path / "selected.html"
    assert main(["insights", "report", str(network["app"]), "--repo", "mid,lib", "--no-graph",
                 "--out", str(selected)]) == 0
    capsys.readouterr()
    document = embedded_facts(selected.read_text(encoding="utf-8"))
    assert document["selection"] == "selected"
    assert document["repository_order"] == ["app", "mid", "lib"]
    assert {(row["source"], row["target"]) for row in document["network"]["edges"]} == {("app", "mid"), ("mid", "lib")}

    alias = tmp_path / "alias.html"
    assert main(["insights", "report", str(network["app"]), "--repo", "lib-core", "--no-graph",
                 "--out", str(alias)]) == 0
    capsys.readouterr()
    assert embedded_facts(alias.read_text(encoding="utf-8"))["repository_order"] == ["app", "lib"]

    one = tmp_path / "one.html"
    assert main(["insights", "report", str(network["app"]), "--repo", ".", "--no-graph",
                 "--out", str(one)]) == 0
    capsys.readouterr()
    document = embedded_facts(one.read_text(encoding="utf-8"))
    assert document["repository_order"] == ["app"]
    assert document["selection"] == "one"
    assert document["initial_view"] == "repository"
    assert document["requested_repositories"] == "."

    for value in ("unknown", "mid,,lib", ""):
        refused = tmp_path / ("refused-" + value.replace(",", "-") + ".html")
        assert main(["insights", "report", str(network["app"]), "--repo", value, "--no-graph",
                     "--out", str(refused)]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "dx:" in captured.err
        assert not refused.exists()
