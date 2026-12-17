import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dxit.insights.metrics_cache import MetricsCache, db_path
from dxit.insights.trends import BLOB_READ_CAP, MAX_BLOB_BYTES, build_complexity_trends


def git(repo, *args, env=None):
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env={**os.environ, **(env or {})},
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return done.stdout.strip()


def source(indentation):
    return "root\n" + "\tvalue\n" * indentation


def history_rows(paths=("pkg/a.py",), shas=("new", "middle", "old")):
    return [
        {"hash": sha, "date": f"2025-01-{index + 1:02d}T12:00:00+00:00",
         "files": [{"path": path} for path in paths]}
        for index, sha in enumerate(shas)
    ]


def metadata(blob_id, path, size):
    return f"100644 blob {blob_id} {size}\t{path}\0".encode()


@pytest.mark.slow
def test_temp_repository_rising_and_falling_samples_values_and_endpoints(tmp_path):
    root = tmp_path / "trend-repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local")
    git(root, "config", "user.email", "local@example.com")

    revisions = []
    paths = ("src/rising.py", "src/falling.py")
    for index in range(23):
        stamp = f"2025-01-{index + 1:02d}T12:00:00+00:00"
        for path, level in zip(paths, (index, 22 - index)):
            file = root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source(level), encoding="utf-8", newline="\n")
        git(root, "add", "-A", "--", *paths)
        env = {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        git(root, "commit", "-q", "-m", f"revision {index}", env=env)
        revisions.append({
            "hash": git(root, "rev-parse", "HEAD"),
            "date": stamp,
            "files": [{"path": path} for path in paths],
        })

    hotspots = [
        {"path": f"{root.name}:src/rising.py", "hotspot": 100},
        {"path": f"{root.name}:src/falling.py", "hotspot": 90},
    ]
    facts, notes = build_complexity_trends(root, list(reversed(revisions)), hotspots)

    assert facts["sample_limit"] == 20
    assert facts["blob_read_cap"] == 400
    assert facts["capped"] is False
    assert [row["path"] for row in facts["files"]] == [row["path"] for row in hotspots]
    sampled = [round(index * 22 / 19) for index in range(20)]
    rising, falling = facts["files"]
    for row in (rising, falling):
        assert row["total_revisions"] == 23
        assert len(row["points"]) == 20
        assert [point["sha"] for point in row["points"]] == [revisions[index]["hash"] for index in sampled]
        assert [point["date"] for point in row["points"]] == [revisions[index]["date"] for index in sampled]
    assert [point["complexity"] for point in rising["points"]] == sampled
    assert [point["complexity"] for point in falling["points"]] == [22 - index for index in sampled]
    assert (rising["first"], rising["last"], rising["growing"]) == (0, 22, True)
    assert (falling["first"], falling["last"], falling["growing"]) == (22, 0, False)

    # Every falling sample has the same content as a rising sample, so it is served by blob id.
    assert facts["blob_reads"] == 20
    assert facts["cache_hits"] == 20
    encoded = json.dumps(facts)
    assert str(tmp_path) not in encoded and tmp_path.as_posix() not in encoded
    assert all(str(tmp_path) not in note and tmp_path.as_posix() not in note for note in notes)


def batch_check_output(rows):
    return "".join(f"blob\t{blob_id}\t{size}\n" for blob_id, size in rows).encode()


def batch_blob_output(entries):
    chunks = []
    for blob_id, body in entries:
        data = body.encode() if isinstance(body, str) else body
        chunks.append(f"{blob_id} blob {len(data)}\n".encode() + data + b"\n")
    return b"".join(chunks)


def test_blob_cache_and_counters_are_shared_without_global_state(monkeypatch):
    history = history_rows()
    batch_calls = []

    def fake_git(_root, *args, input=None):
        if args[0] == "cat-file" and args[1].startswith("--batch-check"):
            specs = input.decode().splitlines()
            return SimpleNamespace(
                returncode=0,
                stdout=batch_check_output([("blob-one", len(source(1).encode())) for _ in specs]),
            )
        assert args == ("cat-file", "--batch")
        blob_ids = input.decode().splitlines()
        batch_calls.append(blob_ids)
        return SimpleNamespace(
            returncode=0,
            stdout=batch_blob_output([(blob_id, source(1)) for blob_id in blob_ids]),
        )

    monkeypatch.setattr("dxit.insights.trends.run_git", fake_git)
    budget = {}
    first, _notes = build_complexity_trends(
        Path("one"), history, [{"path": "one:pkg/a.py"}], blob_budget=budget,
    )
    second, _notes = build_complexity_trends(
        Path("two"), history, [{"path": "two:pkg/a.py"}], blob_budget=budget,
    )

    assert batch_calls == [["blob-one"]]
    assert first["blob_reads"] == 1
    assert first["cache_hits"] == 2
    assert second["blob_reads"] == 1
    assert second["cache_hits"] == 5
    assert len(second["files"][0]["points"]) == 3
    assert second["files"][0]["first"] == second["files"][0]["last"] == 1
    assert budget["blob_reads"] == 1 and budget["cache_hits"] == 5

    isolated, _notes = build_complexity_trends(Path("three"), history, [{"path": "three:pkg/a.py"}])
    assert isolated["blob_reads"] == 1
    assert isolated["cache_hits"] == 2
    assert budget["blob_reads"] == 1 and budget["cache_hits"] == 5


def test_shared_read_cap_allows_one_remaining_read_and_omits_uncached_points(monkeypatch):
    history = history_rows(shas=("new", "old"))
    contents = {"blob-old": source(1), "blob-new": source(2)}
    batch_calls = []

    def fake_git(_root, *args, input=None):
        if args[0] == "cat-file" and args[1].startswith("--batch-check"):
            specs = input.decode().splitlines()
            rows = [("blob-old" if spec.startswith("old:") else "blob-new", 20) for spec in specs]
            return SimpleNamespace(returncode=0, stdout=batch_check_output(rows))
        assert args == ("cat-file", "--batch")
        blob_ids = input.decode().splitlines()
        batch_calls.append(blob_ids)
        return SimpleNamespace(
            returncode=0,
            stdout=batch_blob_output([(blob_id, contents[blob_id]) for blob_id in blob_ids]),
        )

    monkeypatch.setattr("dxit.insights.trends.run_git", fake_git)
    budget = {"blob_reads": BLOB_READ_CAP - 1}
    facts, notes = build_complexity_trends(
        Path("repo"), history, [{"path": "repo:pkg/a.py"}], blob_budget=budget,
    )

    assert batch_calls == [["blob-old"]]
    assert facts["blob_reads"] == BLOB_READ_CAP
    assert facts["cache_hits"] == 0
    assert facts["capped"] is True
    assert facts["files"][0]["total_revisions"] == 2
    assert len(facts["files"][0]["points"]) == 1
    assert facts["files"][0]["points"][0]["sha"] == "old"
    assert any(f"{BLOB_READ_CAP}-read cap" in note for note in notes)


def test_blob_over_256_kb_is_never_content_read(monkeypatch):
    history = history_rows(shas=("new", "old"))
    batch_calls = []

    def fake_git(_root, *args, input=None):
        if args[0] == "cat-file" and args[1].startswith("--batch-check"):
            specs = input.decode().splitlines()
            rows = []
            for spec in specs:
                sha = spec.split(":", 1)[0]
                size = MAX_BLOB_BYTES + 1 if sha == "old" else len(source(3).encode())
                rows.append((f"blob-{sha}", size))
            return SimpleNamespace(returncode=0, stdout=batch_check_output(rows))
        assert args == ("cat-file", "--batch")
        blob_ids = input.decode().splitlines()
        batch_calls.append(blob_ids)
        return SimpleNamespace(
            returncode=0,
            stdout=batch_blob_output([(blob_id, source(3)) for blob_id in blob_ids]),
        )

    monkeypatch.setattr("dxit.insights.trends.run_git", fake_git)
    facts, notes = build_complexity_trends(Path("repo"), history, [{"path": "repo:pkg/a.py"}])

    assert batch_calls == [["blob-new"]]
    assert facts["blob_reads"] == 1
    assert facts["capped"] is False
    assert [point["sha"] for point in facts["files"][0]["points"]] == ["new"]
    assert facts["files"][0]["first"] == facts["files"][0]["last"] == 3
    assert any("over 256 KB" in note for note in notes)


def test_persistent_revision_cache_avoids_git_and_read_only_hits_do_not_write(tmp_path, monkeypatch):
    root = tmp_path / "trend-cache"
    root.mkdir()
    history = history_rows()

    def fake_git(_root, *args, input=None):
        if args[0] == "cat-file" and args[1].startswith("--batch-check"):
            specs = input.decode().splitlines()
            return SimpleNamespace(
                returncode=0,
                stdout=batch_check_output([("blob-one", len(source(1).encode())) for _ in specs]),
            )
        blob_ids = input.decode().splitlines()
        return SimpleNamespace(
            returncode=0,
            stdout=batch_blob_output([(blob_id, source(1)) for blob_id in blob_ids]),
        )

    monkeypatch.setattr("dxit.insights.trends.run_git", fake_git)
    first, _notes = build_complexity_trends(
        root, history, [{"path": "repo:pkg/a.py"}], persistent_cache=MetricsCache(root),
    )
    assert first["blob_reads"] == 1
    store = db_path(root)
    assert store.is_file()
    before = store.read_bytes()

    def forbidden_git(*_args, **_kwargs):
        raise AssertionError("a persistent trend-cache hit called git")

    monkeypatch.setattr("dxit.insights.trends.run_git", forbidden_git)
    second, _notes = build_complexity_trends(
        root, history, [{"path": "repo:pkg/a.py"}], persistent_cache=MetricsCache(root, writable=False),
    )
    assert second["blob_reads"] == 0
    assert second["cache_hits"] == 3
    assert second["files"][0]["points"] == first["files"][0]["points"]
    assert store.read_bytes() == before


def test_only_the_first_ten_full_ranked_rows_are_selected_in_order(monkeypatch):
    def forbidden_git(*_args):
        raise AssertionError("git is unnecessary when the selected files have no history")

    monkeypatch.setattr("dxit.insights.trends.run_git", forbidden_git)
    hotspots = [{"path": f"repo:file-{index}.py", "hotspot": index} for index in range(11)]
    facts, _notes = build_complexity_trends(Path("repo"), [], hotspots)

    assert [row["path"] for row in facts["files"]] == [row["path"] for row in hotspots[:10]]
    assert all(row["points"] == [] and row["first"] is None and row["last"] is None
               and row["growing"] is False for row in facts["files"])
    assert json.loads(json.dumps(facts)) == facts
