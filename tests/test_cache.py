from pathlib import Path

from dxit import cache
from dxit.cache import load_outline, repo_root

FIXTURE = Path(__file__).parent / "fixtures" / "Sample.java"


def test_cache_second_call_is_cached(tmp_repo):
    f = tmp_repo / "src" / "Sample.java"
    o1, origin1 = load_outline(f)
    o2, origin2 = load_outline(f)
    assert (origin1, origin2) == ("fresh", "cached")
    assert o1 == o2


def test_cache_miss_after_edit(tmp_repo):
    f = tmp_repo / "src" / "Sample.java"
    load_outline(f)
    f.write_bytes(f.read_bytes() + b"\n// edit\n")
    _, origin = load_outline(f)
    assert origin == "fresh"


def test_dixit_dir_is_self_ignored(tmp_repo):
    load_outline(tmp_repo / "src" / "Sample.java")
    assert (tmp_repo / ".dixit" / ".gitignore").read_text() == "*\n"


def test_corrupt_cache_still_answers(tmp_repo):
    f = tmp_repo / "src" / "Sample.java"
    load_outline(f)
    cache.db_path(tmp_repo).write_bytes(b"garbage" * 100)
    outline, origin = load_outline(f)
    assert origin == "fresh"
    assert outline.line_count == 59


def test_no_repo_root_means_no_cache(tmp_path):
    f = tmp_path / "Sample.java"
    f.write_bytes(FIXTURE.read_bytes())
    outline, origin = load_outline(f)
    assert origin == "fresh"
    assert outline.line_count == 59
    assert not (tmp_path / ".dixit").exists()
    assert repo_root(f) is None


def test_repo_root_finds_git_entry(tmp_repo):
    assert repo_root(tmp_repo / "src" / "Sample.java") == tmp_repo.resolve()


def test_cache_key_includes_parser_source(tmp_repo, monkeypatch):
    import dxit.cache as cache

    f = tmp_repo / "src" / "Sample.java"
    load_outline(f)
    assert load_outline(f)[1] == "cached"
    # a different parser (java_outline.py or model.py contents) must not be served the old outline
    monkeypatch.setattr(cache, "_PARSER_HASH", "0" * 64)
    assert load_outline(f)[1] == "fresh"


def test_parser_hash_covers_parser_and_model_sources():
    import hashlib

    import dxit.cache as cache
    import dxit.java_outline
    import dxit.model

    h = hashlib.sha256()
    for mod in (dxit.java_outline, dxit.model):
        h.update(Path(mod.__file__).read_bytes() + b"\0")
    assert cache.parser_hash() == h.hexdigest()


def test_corrupt_cache_file_is_deleted_and_heals(tmp_repo):
    f = tmp_repo / "src" / "Sample.java"
    load_outline(f)
    db = cache.db_path(tmp_repo)
    db.write_bytes(b"garbage" * 100)
    assert load_outline(f)[1] == "fresh"
    assert load_outline(f)[1] == "cached"


def test_locked_cache_is_not_deleted(tmp_repo, monkeypatch):
    import sqlite3

    monkeypatch.setattr(cache, "BUILD_WAIT", 0.1)
    f = tmp_repo / "src" / "Sample.java"
    load_outline(f)
    db = cache.db_path(tmp_repo)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache, "_read", locked)
    assert load_outline(f)[1] == "fresh"
    assert db.exists()
