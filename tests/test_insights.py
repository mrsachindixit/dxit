import json
import os
import subprocess
from collections import Counter, defaultdict
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest

from dxit.cli import main
from dxit.common import DxError
from dxit.githistory import db_path, parse_numstat_log
from dxit.insights.data import _knowledge, _read, _source_metrics, build_facts, indentation_complexity
from dxit.insights.render import decode_embedded_facts, render_report, safe_json, validate_link_base

NOW = "2026-01-01T00:00:00+00:00"
PROJECT_URL = "https://github.com/mrsachindixit/dxit"
SVG_NAMESPACE = "http://www.w3.org/2000/svg"


def assert_only_fixed_urls(html):
    remaining = html.replace(PROJECT_URL, "").replace(SVG_NAMESPACE, "")
    assert "http://" not in remaining
    assert "https://" not in remaining


def git(repo, *args, env=None):
    full = {**os.environ, **(env or {})}
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=full,
                   check=True, capture_output=True)


def commit(repo, author, date, changes):
    for path, text in changes.items():
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", "-A", "--", *changes)
    stamp = f"{date}T12:00:00+00:00"
    env = {
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
        "GIT_AUTHOR_NAME": author,
        "GIT_COMMITTER_NAME": author,
        "GIT_AUTHOR_EMAIL": "secret@example.com",
        "GIT_COMMITTER_EMAIL": "secret@example.com",
    }
    git(repo, "commit", "-q", "-m", f"change {date}", env=env)


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("insights") / "sample-repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local")
    git(root, "config", "user.email", "local@example.com")
    commit(root, "Alice", "2024-01-01", {
        "src/old.py": "def old():\n    return 1\n",
        "src/Main.java": 'class Main {\n    void run() {\n        System.out.println("x");\n    }\n}\n',
        "docs/README.md": "# Sample\n",
        "tests/test_old.py": "def test_old():\n    assert True\n",
    })
    commit(root, "Bob", "2025-12-01", {
        "src/Alpha.py": "def alpha():\n    return 1\n",
        "src/Beta.py": "def beta():\n    return 2\n",
    })
    alpha = "def alpha():\n    return 1\n"
    beta = "def beta():\n    return 2\n"
    for day in range(2, 6):
        alpha += f"# alpha {day}\n"
        beta += f"# beta {day}\n"
        commit(root, "Bob", f"2025-12-{day:02d}", {"src/Alpha.py": alpha, "src/Beta.py": beta})
    alpha += "# alpha latest\n"
    commit(root, "Bob", "2025-12-30", {"src/Alpha.py": alpha})
    return root


def facts(repo, **kwargs):
    return build_facts(repo, now=NOW, **kwargs)


class GuideHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.dialogs = []
        self.buttons = []
        self.concepts = defaultdict(list)
        self._button = None
        self._concept = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if attributes.get("id"):
            self.ids.add(attributes["id"])
        if tag == "dialog":
            self.dialogs.append(attributes)
        if tag == "button":
            self._button = {"attrs": attributes, "text": []}
        if tag == "article" and attributes.get("data-concept-definition"):
            self._concept = attributes["data-concept-definition"]

    def handle_data(self, data):
        if self._button is not None:
            self._button["text"].append(data)
        if self._concept is not None:
            self.concepts[self._concept].append(data)

    def handle_endtag(self, tag):
        if tag == "button" and self._button is not None:
            self._button["text"] = "".join(self._button["text"]).strip()
            self.buttons.append(self._button)
            self._button = None
        if tag == "article":
            self._concept = None


def test_parse_numstat_log_handles_binary_spaces_tabs_and_newlines():
    text = ("\x01abc\x00Alice\x002024-01-01T00:00:00+00:00\x00subject\x02\x00"
            "\n2\t1\ta b.py\x00-\t-\tb\tc.py\x00\x01def\x00Bob\x002024-01-02T00:00:00+00:00\x00next\x02\x00")
    rows = parse_numstat_log(text)
    assert rows[0]["hash"] == "abc"
    assert rows[0]["files"] == [
        {"path": "a b.py", "added": 2, "deleted": 1},
        {"path": "b\tc.py", "added": None, "deleted": None},
    ]
    assert rows[1]["author"] == "Bob"


def test_indentation_complexity_detects_tabs_and_space_unit():
    assert indentation_complexity(["def f():", "    if x:", "        return 1", "\treturn 2", ""]) == 4.0


def test_safe_json_never_leaves_script_or_html_delimiters_raw():
    hostile = 'a</script><img src=x onerror=alert(1)>.py\u2028&'
    encoded = safe_json({"path": hostile})
    assert hostile not in encoded
    assert "\\u003c/script\\u003e" in encoded
    assert "\\u0026" in encoded
    assert "\\u2028" in encoded
    with pytest.raises(DxError, match="--link-base scheme"):
        validate_link_base("javascript:x")
    assert validate_link_base("https://example.test/src/") == "https://example.test/src"


def test_render_escapes_hostile_names_and_has_no_external_urls_or_local_paths(tmp_path):
    hostile = 'a</script><img src=x onerror=alert(1)>.py'
    data = {"repository": {"name": "sample"}, "hostile": hostile}
    html = render_report(data, compress=False)
    assert '<script type="application/json" id="facts">' in html
    assert hostile not in html
    assert "a\\u003c/script\\u003e" in html
    assert str(tmp_path) not in html
    assert tmp_path.as_posix() not in html
    assert_only_fixed_urls(html)
    assert "innerHTML" not in html
    compressed = render_report(data)
    assert 'data-encoding="gzip+base64"' in compressed
    assert hostile not in compressed
    assert decode_embedded_facts(compressed) == data
    assert_only_fixed_urls(compressed)
    with pytest.raises(DxError):
        render_report(data, link_base="javascript:x")


def test_branding_uses_the_canonical_mark_and_only_the_fixed_project_link():
    from dxit.cli import _version
    import dxit.insights.render as render_module

    canonical = Path(__file__).parents[1] / "docs" / "images" / "dxit-mark.svg"
    packaged = Path(render_module.__file__).with_name("dxit-mark.svg")
    assert packaged.read_bytes() == canonical.read_bytes()

    html = render_report({"repository": {"name": "sample", "generated_at": NOW}})
    assert "<title>Repository · dx insights</title>" in html
    assert '<span class="product-name"><strong>dx</strong> insights</span>' in html
    assert 'id="dxit-insights-g"' in html and 'fill="url(#dxit-insights-g)"' in html
    assert 'id="dxit-g"' not in html
    assert '<link rel="icon" href="data:image/svg+xml,%3Csvg' in html
    assert "document.title = (activeAll ? \"Portfolio\" : repo) + \" · dx insights\";" in html
    assert f"Made with dx insights, part of dxit · © 2026 Sachin Dixit · " in html
    assert f'<a href="{PROJECT_URL}" rel="noopener" target="_blank">{PROJECT_URL}</a>' in html
    assert f"dx {_version()} · generated" in html
    assert f'<time datetime="{NOW}">{NOW}</time>' in html
    assert html.count(PROJECT_URL) == 2
    assert_only_fixed_urls(html)
    for marker in ("__DXIT_MARK__", "__DXIT_FAVICON__", "__DX_VERSION__", "__GENERATION_TIME__"):
        assert marker not in html


def test_report_guide_has_every_concept_and_valid_section_anchors():
    parser = GuideHTMLParser()
    parser.feed(render_report({"repository": {"name": "sample"}}))
    assert [dialog.get("id") for dialog in parser.dialogs] == ["report-guide"]
    assert parser.dialogs[0].get("aria-labelledby") == "report-guide-title"

    required = {
        "hotspot", "complexity", "coupling", "hidden-dependency", "code-age", "main-author",
        "knowledge-loss", "bus-factor", "active-developer", "precision", "complexity-trend", "collaboration", "coupling-sum",
        "cluster", "central-file", "surprising-connection", "import-path", "reading-cost",
    }
    assert required <= parser.concepts.keys()
    for concept in required:
        assert "".join(parser.concepts[concept]).strip(), concept
        assert f"concept-{concept}" in parser.ids

    sections = {
        "summary", "languages", "activity", "hotspots", "code-graph", "coupling", "code-age", "knowledge",
        "recent-changes", "dependencies", "savings", "scope",
    }
    info_buttons = [button for button in parser.buttons if "section-info" in button["attrs"].get("class", "").split()]
    assert {button["attrs"].get("data-guide-target") for button in info_buttons} == {
        f"guide-{section}" for section in sections
    }
    for button in info_buttons:
        assert button["text"] == "i"
        assert button["attrs"]["data-guide-target"] in parser.ids
        assert button["attrs"].get("aria-controls") == "report-guide"
        assert button["attrs"].get("aria-haspopup") == "dialog"
    opener = next(button for button in parser.buttons if button["attrs"].get("id") == "guide-open")
    assert opener["text"] == "How to read this report"


def test_report_guide_and_hint_use_safe_local_only_dom():
    html = render_report({"repository": {"name": "sample"}})
    assert "innerHTML" not in html
    assert 'id="guide-hint" hidden' in html
    assert 'id="guide-hint-dismiss"' in html
    assert 'window.localStorage.getItem("dx-insights-guide-dismissed")' in html
    assert 'window.localStorage.setItem("dx-insights-guide-dismissed", "1")' in html
    assert "fetch(" not in html
    assert "XMLHttpRequest" not in html


def test_behavioural_views_have_controls_tables_and_guide_targets():
    html = render_report({"repository": {"name": "sample"}})
    for element_id in ("hotspot-fill-mode", "complexity-trends", "coupling-chart", "coupling-tension",
                       "coupling-partners", "coupling-sum-chart", "collaboration-chart", "collaboration-data"):
        assert f'id="{element_id}"' in html
    for mode in ("hotspot", "age", "author", "knowledge"):
        assert f'data-hotspot-fill="{mode}"' in html
    for target in ("complexity-trend", "collaboration", "coupling-sum"):
        assert f'data-concept-definition="{target}"' in html
    assert "innerHTML" not in html


def test_graph_analytics_and_reading_cost_views_have_controls_and_explanations():
    html = render_report({"repository": {"name": "sample"}})
    for element_id in ("path-finder", "path-source", "path-target", "path-result", "graph-cluster-list",
                       "graph-central-list", "graph-surprising-list", "reading-cost-table", "portfolio-reading-cost"):
        assert f'id="{element_id}"' in html
    for mode in ("cluster", "cost"):
        assert f'data-hotspot-fill="{mode}"' in html
    for target in ("cluster", "central-file", "surprising-connection", "import-path", "reading-cost"):
        assert f'data-concept-definition="{target}"' in html
    for style in ("exact · solid", "import-resolved · lighter solid", "name-match · dashed", "inferred coupling · dotted orange"):
        assert style in html
    assert "Central hotspot" in html
    assert "innerHTML" not in html


def test_render_substitutes_both_template_markers_in_one_pass():
    data = {"repository": {"name": "sample"}, "hostile": [
        "__CONFIG_JSON__", "__FACTS_JSON__", "__DXIT_MARK__", "__DXIT_FAVICON__", "__DX_VERSION__", "__GENERATION_TIME__",
    ]}
    html = render_report(data, compress=False)
    encoded = html.split('<script type="application/json" id="facts">', 1)[1].split("</script>", 1)[0]
    assert json.loads(encoded) == data
    assert "__CONFIG_JSON__" in encoded
    encoded_config = html.split('<script type="application/json" id="report-config">', 1)[1].split("</script>", 1)[0]
    assert json.loads(encoded_config) == {"linkBase": None, "remoteLinks": False, "bundle": "lean"}
    full_html = render_report(data, full=True)
    assert decode_embedded_facts(full_html) == data
    full_config = full_html.split('<script type="application/json" id="report-config">', 1)[1].split("</script>", 1)[0]
    assert json.loads(full_config) == {"linkBase": None, "remoteLinks": False, "bundle": "full"}


def test_source_reads_are_confined_and_skip_binary_and_large_files(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "good.py").write_text("def good():\n    return 1\n", encoding="utf-8")
    (root / "binary.py").write_bytes(b"def bad():\x00\n")
    (root / "large.py").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    (tmp_path / "secret.py").write_text("secret = True\n", encoding="utf-8")
    assert _read(root, "good.py").startswith(b"def good")
    assert _read(root, "binary.py") is None
    assert _read(root, "large.py") is None
    assert _read(root, "../secret.py") is None
    assert _read(root, str(tmp_path / "secret.py")) is None
    try:
        (root / "link.py").symlink_to(tmp_path / "secret.py")
    except (OSError, NotImplementedError):
        pass
    else:
        assert _read(root, "link.py") is None
    try:
        (root / "linked").symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass
    else:
        assert _read(root, "linked/secret.py") is None

    metrics, languages, unreadable, parse_errors, skipped = _source_metrics(
        root, ["good.py", "binary.py", "large.py"]
    )
    assert unreadable == parse_errors == 0
    assert skipped == {"binary": 1, "large": 1}
    assert metrics["good.py"]["lines"] == 2
    assert metrics["good.py"]["methods"] == 1
    assert metrics["binary.py"]["lines"] == 0
    assert metrics["large.py"]["lines"] == round((2 * 1024 * 1024 + 1) / 40)
    assert metrics["large.py"]["estimated_lines"] is True
    assert metrics["binary.py"]["complexity"] == metrics["large.py"]["complexity"] == 0
    assert languages[0]["files"] == 3


def test_large_file_metrics_are_estimated_without_opening_the_source(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "large.py").write_bytes(b"x" * (256 * 1024 + 1))

    def forbidden_read(*_args):
        raise AssertionError("a file over 256 KB was opened")

    monkeypatch.setattr("dxit.insights.data._read_with_status", forbidden_read)
    metrics, _languages, unreadable, parse_errors, skipped = _source_metrics(root, ["large.py"])
    assert unreadable == parse_errors == 0
    assert skipped == {"large": 1}
    assert metrics["large.py"]["estimated_lines"] is True
    assert metrics["large.py"]["lines"] == round((256 * 1024 + 1) / 40)
    assert metrics["large.py"]["complexity"] == 0


@pytest.mark.slow
def test_metrics_cache_reopens_only_changed_files_after_a_head_change(tmp_path, monkeypatch):
    root = tmp_path / "cached"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local")
    git(root, "config", "user.email", "local@example.com")
    commit(root, "Alice", "2025-01-01", {"a.py": "value = 1\n", "b.py": "value = 2\n"})
    first = build_facts(root, now=NOW)
    assert first["source_cache"]["hits"] == 0
    assert first["source_cache"]["misses"] == 2

    calls = []
    import dxit.insights.data as data_module
    original = data_module._read_with_status

    def recording_read(root, rel):
        calls.append(rel)
        return original(root, rel)

    monkeypatch.setattr(data_module, "_read_with_status", recording_read)
    commit(root, "Alice", "2025-01-02", {"a.py": "value = 10\n"})
    second = build_facts(root, now=NOW)
    assert calls == ["a.py"]
    assert second["source_cache"] == {"hits": 1, "misses": 1, "writable": True}

    calls.clear()
    third = build_facts(root, now=NOW)
    assert calls == []
    assert third["source_cache"] == {"hits": 2, "misses": 0, "writable": True}


def test_root_knowledge_folder_has_a_label_and_bus_factor():
    metrics = {"root.py": {"path": "sample:root.py", "language": "python", "lines": 2}}
    commits = [{"author": "Alice", "date": NOW}]
    author_added = defaultdict(Counter)
    author_added["root.py"]["Alice"] = 2
    author_commits = defaultdict(Counter)
    author_commits["root.py"]["Alice"] = 1
    knowledge, rows = _knowledge(
        Path("sample"), metrics, commits, author_added, author_commits, Counter({"root.py": 1}),
        {"root.py": "2026-01-01"}, {}, datetime.fromisoformat(NOW), 180, None,
    )
    assert len(rows) == 1
    assert knowledge["folders"][0]["label"] == "(root)"
    assert knowledge["folders"][0]["bus_factor"] == 1


def test_insights_is_a_lightweight_registered_command_not_an_mcp_tool():
    from dxit.cli import build_parser
    from dxit.mcpserver import ALL_TOOL_NAMES

    _parser, sub, failures = build_parser()
    assert failures == []
    assert "insights" in sub.choices
    assert "insights" not in ALL_TOOL_NAMES


def test_lean_progressive_html_and_full_bundle_modes():
    from dxit.insights.render import prepare_facts

    sample = {
        "repository": {"name": "sample", "generated_at": NOW},
        "graph": {
            "enabled": True,
            "mode": "full",
            "files": [{"path": f"sample:src/F{i}.java", "path_index": i} for i in range(40)],
            "edges": [{"source": i, "target": (i + 1) % 40, "cycle": False} for i in range(40)],
            "levels": [{"depth": 1, "nodes": [{"id": 0, "path": "sample:src"}], "edges": [], "coupling": []}],
            "default_level": 1,
        },
    }
    lean_data = prepare_facts(sample, full=False)
    assert sample["graph"]["mode"] == "full" and len(sample["graph"]["edges"]) == 40
    assert lean_data["graph"]["mode"] == "aggregated"
    assert lean_data["graph"]["files"] == []
    assert lean_data["graph"]["edges"] == []
    assert lean_data["graph"]["levels"] == sample["graph"]["levels"]

    lean_html = render_report(sample, full=False, compress=True)
    full_html = render_report(sample, full=True, compress=True)
    plain_full_html = render_report(sample, full=True, compress=False)
    assert 'data-encoding="gzip+base64"' in lean_html
    assert 'data-encoding="gzip+base64"' in full_html
    assert 'id="bundle-badge"' in lean_html
    assert "IntersectionObserver" in lean_html
    assert "DecompressionStream" in lean_html
    assert "--full" in lean_html
    assert decode_embedded_facts(lean_html)["graph"]["mode"] == "aggregated"
    assert decode_embedded_facts(full_html)["graph"]["mode"] == "full"
    assert len(decode_embedded_facts(full_html)["graph"]["edges"]) == 40
    assert len(lean_html) <= len(full_html) < len(plain_full_html)
    # Deterministic gzip output (mtime=0): rendering twice produces identical bytes.
    assert render_report(sample, full=False, compress=True) == lean_html


def test_js_decompression_stream_decoder_round_trip():
    import shutil

    if shutil.which("node") is None:
        pytest.skip("Node.js is needed to exercise the DecompressionStream decoder")
    payload = {"repository": {"name": "sample", "unicode": "雪"}, "items": list(range(200))}
    html = render_report(payload, full=True, compress=True)
    decoder = html.split("// FACTS_DECODER_START", 1)[1].split("\n", 1)[1].split("// FACTS_DECODER_END", 1)[0]
    encoded = html.split('data-encoding="gzip+base64">', 1)[1].split("</script>", 1)[0]
    script = decoder + f"""
(async () => {{
  const decoded = await decodeFactsPayload({json.dumps(encoded)}, "gzip+base64");
  if (JSON.stringify(decoded) !== {json.dumps(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))}) {{
    throw new Error("decoded payload mismatch");
  }}
  const plain = await decodeFactsPayload('{{"ok":true}}', null);
  if (!plain.ok) throw new Error("plain JSON fallback failed");
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
    done = subprocess.run(["node", "--eval", script], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr


@pytest.mark.slow
def test_repository_facts_hotspots_coupling_knowledge_and_html(repo):
    data = facts(repo)
    assert data["repository"]["commit_count"] == 7
    assert data["repository"]["first_commit"] == "2024-01-01"
    assert data["repository"]["last_commit"] == "2025-12-30"
    assert data["totals"] == {
        "files": 6, "lines": 23, "types": 1, "methods": 5, "test_files": 1,
        "active_developers_30": 1, "active_developers_90": 1,
    }
    languages = {row["name"]: row for row in data["languages"]}
    assert languages["python"] == {"name": "python", "files": 4, "lines": 17,
                                   "types": 0, "methods": 4, "test_files": 1}
    assert languages["java"]["files"] == 1
    assert languages["java"]["types"] == 1
    assert languages["java"]["methods"] == 1
    assert languages["markdown"]["files"] == 1

    hotspots = data["hotspots"]
    assert [row["path"].split(":", 1)[1] for row in hotspots] == [
        "src/Alpha.py", "src/Beta.py", "src/Main.java", "src/old.py", "tests/test_old.py", "docs/README.md",
    ]
    assert hotspots[0]["hotspot"] == 6
    assert hotspots[1]["hotspot"] == 5
    assert isinstance(hotspots[0]["hotspot"], int)
    assert isinstance(hotspots[0]["complexity"], int)
    assert isinstance(hotspots[0]["age_months"], float)
    pair = next(row for row in data["coupling"] if row["a"].endswith("src/Alpha.py"))
    assert pair["b"].endswith("src/Beta.py")
    assert pair["shared"] == 5
    assert pair["degree"] == 1
    assert pair["hidden"] is True
    assert pair["label"] == "inferred from history"
    assert {row["path"].split(":", 1)[1]: (row["partners"], row["shared_commits"])
            for row in data["coupling_sums"]} == {"src/Alpha.py": (1, 5), "src/Beta.py": (1, 5)}
    assert data["complexity_trends"] is None

    lost = {row["path"].split(":", 1)[1] for row in data["knowledge"]["files"] if row["knowledge_loss"]}
    assert lost == {"src/old.py", "src/Main.java", "docs/README.md", "tests/test_old.py"}
    old = next(row for row in data["knowledge"]["files"] if row["path"].endswith("src/old.py"))
    assert old["main_author"] == "Alice"
    assert old["share"] == 1
    contributors = data["activity"]["contributors"]
    assert contributors[0] == {"author": "Bob", "commits": 6, "lines_changed": 13}
    assert contributors[1] == {"author": "Alice", "commits": 1, "lines_changed": 10}
    files = data["files"]
    assert len(files["rows"]) == 6
    assert sum(row["count"] for row in data["code_age"]["buckets"]) == 6
    python = files["languages"].index("python")
    java = files["languages"].index("java")
    src_python_events = [event for event in data["activity"]["events"] if any(
        files["paths"][path].startswith("src/") and files["path_languages"][path] == python
        for path, _lines in event[2]
    )]
    assert len(src_python_events) == 7
    assert sum(any(files["path_languages"][path] == java for path, _lines in event[2])
               for event in data["activity"]["events"]) == 1
    bounded = facts(repo, top=1)
    assert len(bounded["hotspots"]) == 1
    assert len(bounded["knowledge"]["files"]) == 1
    assert len(bounded["code_age"]["oldest"]) == 1
    assert len(bounded["coupling_table"]) == 1
    assert len(bounded["coupling"]) == len(data["coupling"])
    assert len(bounded["files"]["rows"]) == 6
    assert len(bounded["activity"]["events"]) == 7
    assert len(bounded["activity"]["contributors"]) == 2
    assert sum(row["count"] for row in bounded["code_age"]["buckets"]) == 6
    assert data["recent_commits"][0]["subject"] == "change 2025-12-30"
    assert len(data["recent_commits"][0]["subject"]) <= 100

    encoded = json.dumps(data)
    assert str(repo) not in encoded
    assert repo.as_posix() not in encoded
    assert "secret@example.com" not in encoded
    assert "secret@example.com" not in db_path(repo).read_bytes().decode("latin1")
    html = render_report(data)
    assert str(repo) not in html
    assert repo.as_posix() not in html
    assert_only_fixed_urls(html)


@pytest.mark.slow
def test_no_names_since_cap_and_cache(repo):
    anonymous = facts(repo, no_names=True)
    assert anonymous["activity"]["contributors"][0]["author"] == "dev 1"
    assert anonymous["activity"]["contributors"][1]["author"] == "dev 2"
    assert anonymous["recent_commits"][0]["author"] == "dev 1"
    old = next(row for row in anonymous["knowledge"]["files"] if row["path"].endswith("src/old.py"))
    assert old["main_author"] == "dev 2"
    encoded = json.dumps(anonymous)
    assert "Alice" not in encoded
    assert "Bob" not in encoded

    selected = facts(repo, since="2025-12-03")
    assert selected["repository"]["commit_count"] == 4
    assert selected["history"]["since"] == "2025-12-03"
    assert selected["coupling"] == []
    capped = facts(repo, cap=2)
    assert capped["repository"]["commit_count"] == 2
    assert capped["history"]["capped"] is True
    assert any("History capped at the last 2 commits" in note for note in capped["notes"])
    assert facts(repo, cap=2)["history"]["origin"] == "cached"


@pytest.mark.slow
def test_text_views_report_command_and_legacy_aliases(repo, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    coupling = main(["insights", "coupling", "src/Alpha.py"])
    assert coupling == 0
    assert "inferred from history" in capsys.readouterr().out
    knowledge = main(["insights", "knowledge", "src/old.py", "--no-names"])
    assert knowledge == 0
    output = capsys.readouterr().out
    assert "src/old.py" in output
    assert "dev 2" in output
    assert "knowledge loss" in output

    target = tmp_path / "report.html"
    assert main(["insights", "report", str(repo), "--out", str(target), "--no-names"]) == 0
    report_output = capsys.readouterr().out
    assert len(report_output.splitlines()) == 4
    assert report_output.startswith("# sample-repo  insights report  ")
    assert "../../" not in report_output.splitlines()[0]
    assert str(target) in report_output.splitlines()[0]
    assert target.is_file()

    from dxit.githistory import load_history
    load_history(repo)  # both aliases now have the same cached origin
    capsys.readouterr()
    for argv in (["history", "src/Alpha.py"], ["hotspots", "src", "--top", "3"]):
        assert main(argv) == 0
        legacy = capsys.readouterr().out
        assert main(["insights", *argv]) == 0
        moved = capsys.readouterr().out
        assert moved == legacy
