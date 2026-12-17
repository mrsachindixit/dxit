import json

from dxit.cache import load_outline
from dxit.insights.data import MAX_SOURCE_BYTES, _reading_cost, _source_metrics, build_facts
from dxit.render import render_outline

NOW = "2026-01-01T00:00:00+00:00"


def make_repo(root):
    root.mkdir()
    (root / ".git").mkdir()
    return root


def repo_facts(root, **kwargs):
    return build_facts(root, now=NOW, history_snapshot=([], "fresh", False, False), **kwargs)


def test_reading_cost_uses_utf8_bytes_and_has_portfolio_shape(tmp_path):
    root = make_repo(tmp_path / "repo")
    source = ('def café():\n    return "雪"\n' + "# 雪\n" * 20).encode("utf-8")
    (root / "z.py").write_bytes(source)
    (root / "b.txt").write_bytes(b"12345678")
    (root / "a.txt").write_bytes(b"12345678")

    facts = repo_facts(root, repository_name="lib")
    cost = facts["reading_cost"]
    by_path = {row["path"]: row for row in cost["files"]}
    outline, origin = load_outline(root / "z.py", source)
    outline_tokens = len(render_outline("z.py", outline, "cached").encode("utf-8")) // 4
    whole_tokens = len(source) // 4

    assert origin == "cached"
    assert by_path["lib:z.py"] == {
        "path": "lib:z.py",
        "whole_tokens": whole_tokens,
        "outline_tokens": outline_tokens,
        "saved_tokens": whole_tokens - outline_tokens,
    }
    for name in ("lib:a.txt", "lib:b.txt"):
        assert by_path[name] == {
            "path": name, "whole_tokens": 2, "outline_tokens": None, "saved_tokens": None,
        }
    assert [row["path"] for row in cost["files"]] == ["lib:z.py", "lib:a.txt", "lib:b.txt"]
    assert cost["totals"] == {
        "whole_tokens": whole_tokens + 4,
        "outline_tokens": outline_tokens,
        "saved_tokens": whole_tokens - outline_tokens,
    }
    assert cost["coverage"] == {"files": 3, "known_outlines": 1, "unknown_outlines": 2}

    encoded = json.dumps({"mode": "multi", "repositories": [facts]})
    assert str(root) not in encoded
    assert root.as_posix() not in encoded


def test_read_only_uncached_parse_has_unknown_outline_and_writes_nothing(tmp_path):
    root = tmp_path / "remote"
    root.mkdir()
    source = b"def fresh():\n    return 1\n"
    (root / "fresh.py").write_bytes(source)

    metrics, _languages, unreadable, parse_errors, _skipped = _source_metrics(
        root, ["fresh.py"], writable=False, repository_name="remote",
    )
    cost = _reading_cost(metrics)

    assert unreadable == parse_errors == 0
    assert cost == {
        "files": [{
            "path": "remote:fresh.py",
            "whole_tokens": len(source) // 4,
            "outline_tokens": None,
            "saved_tokens": None,
        }],
        "totals": {"whole_tokens": len(source) // 4, "outline_tokens": 0, "saved_tokens": 0},
        "coverage": {"files": 1, "known_outlines": 0, "unknown_outlines": 1},
    }
    assert not (root / ".dixit").exists()


def test_read_only_cached_outline_is_costed_without_cache_writes(tmp_path):
    root = make_repo(tmp_path / "remote")
    source = b"def cached():\n    return 1\n"
    file = root / "cached.py"
    file.write_bytes(source)
    outline, origin = load_outline(file, source)
    assert origin == "fresh"
    cache_folder = root / ".dixit"
    before = {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in cache_folder.iterdir()}

    metrics, _languages, unreadable, parse_errors, _skipped = _source_metrics(
        root, ["cached.py"], writable=False, repository_name="remote",
    )
    after = {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in cache_folder.iterdir()}

    outline_tokens = len(render_outline("cached.py", outline, "cached").encode("utf-8")) // 4
    assert unreadable == parse_errors == 0
    assert metrics["cached.py"]["outline_tokens"] == outline_tokens
    assert _reading_cost(metrics)["coverage"] == {"files": 1, "known_outlines": 1, "unknown_outlines": 0}
    assert after == before
    assert not list(cache_folder.glob("insights.*.sqlite"))


def test_metrics_cache_hit_retains_reading_cost_without_reading_source(tmp_path, monkeypatch):
    root = make_repo(tmp_path / "repo")
    (root / "cached.py").write_text("def cached():\n    return '雪'\n", encoding="utf-8")
    first = repo_facts(root)
    assert first["source_cache"]["misses"] == 1
    assert first["reading_cost"]["files"][0]["outline_tokens"] is not None

    def forbidden_read(*_args):
        raise AssertionError("a metrics-cache hit reread source")

    monkeypatch.setattr("dxit.insights.data._read_with_status", forbidden_read)
    second = repo_facts(root)

    assert second["source_cache"] == {"hits": 1, "misses": 0, "writable": True}
    assert second["reading_cost"] == first["reading_cost"]


def test_large_file_uses_stat_bytes_and_has_no_outline(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    size = MAX_SOURCE_BYTES + 5
    (root / "large.py").write_bytes(b"x" * size)

    def forbidden_read(*_args):
        raise AssertionError("a large source file was opened")

    monkeypatch.setattr("dxit.insights.data._read_with_status", forbidden_read)
    metrics, _languages, unreadable, parse_errors, skipped = _source_metrics(
        root, ["large.py"], writable=False,
    )
    cost = _reading_cost(metrics)

    assert unreadable == parse_errors == 0
    assert skipped == {"large": 1}
    assert cost["files"] == [{
        "path": "repo:large.py",
        "whole_tokens": size // 4,
        "outline_tokens": None,
        "saved_tokens": None,
    }]
    assert cost["totals"] == {"whole_tokens": size // 4, "outline_tokens": 0, "saved_tokens": 0}
    assert cost["coverage"] == {"files": 1, "known_outlines": 0, "unknown_outlines": 1}
    assert not (root / ".dixit").exists()
