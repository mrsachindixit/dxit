"""Tests for opt-in git hooks (post-commit/post-checkout/post-merge), lockfile-guarded refresh,
and incremental insights caching."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dxit import githooks
from dxit.cli import main
from dxit.common import DxError
from dxit.githistory import db_path as history_db_path, load_history, load_numstat_history
from dxit.insights.data import build_facts
from dxit.insights.metrics_cache import db_path as metrics_db_path
from dxit.pyindex import db_path as py_db_path


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def _git(repo: Path, *args: str, env=None) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=Local", "-c", "user.email=local@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env={**os.environ, **(env or {})},
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return done.stdout.strip()


def test_git_install_preserves_existing_user_hooks_is_idempotent_and_uninstalls_cleanly(tmp_path, monkeypatch, capsys):
    root = tmp_path / "proj"
    (root / ".git" / "hooks").mkdir(parents=True)
    user_hook = root / ".git" / "hooks" / "post-commit"
    user_hook.write_text("#!/bin/sh\necho user-hook\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(githooks, "_custom_hooks_path", lambda _root: None)

    code, out, err = dx(capsys, "hooks", "git-install", "--root", str(root))
    assert (code, err) == (0, "")
    assert out.startswith("# proj  hooks git-install  3 hook(s)  detected  written\n")
    assert str(tmp_path) not in out and tmp_path.as_posix() not in out

    # Existing user hook code stays intact above the managed block.
    pc_text = user_hook.read_text(encoding="utf-8")
    assert "echo user-hook" in pc_text
    assert pc_text.count(githooks.BLOCK_BEGIN) == 1
    assert pc_text.count(githooks.BLOCK_END) == 1
    assert "dx hooks refresh --background" in pc_text
    for name in ("post-checkout", "post-merge"):
        text = (root / ".git" / "hooks" / name).read_text(encoding="utf-8")
        assert text.startswith("#!/bin/sh\n")
        assert githooks.BLOCK_BEGIN in text and githooks.BLOCK_END in text

    # Re-running install is idempotent.
    code, _out, err = dx(capsys, "hooks", "git-install", "--root", str(root))
    assert (code, err) == (0, "")
    assert user_hook.read_text(encoding="utf-8").count(githooks.BLOCK_BEGIN) == 1

    # git-status reports all 3 installed.
    code, out, err = dx(capsys, "hooks", "git-status", "--root", str(root))
    assert (code, err) == (0, "")
    assert "# proj  hooks git-status  3 of 3 installed  detected  cached" in out
    assert "post-commit: installed" in out

    # Uninstall removes dx-only hooks completely and restores the user hook cleanly.
    code, out, err = dx(capsys, "hooks", "git-uninstall", "--root", str(root))
    assert (code, err) == (0, "")
    assert "updated .git/hooks/post-commit" in out
    assert "removed .git/hooks/post-checkout" in out
    assert "removed .git/hooks/post-merge" in out
    assert user_hook.read_text(encoding="utf-8") == "#!/bin/sh\necho user-hook\n"
    assert not (root / ".git" / "hooks" / "post-checkout").exists()
    assert not (root / ".git" / "hooks" / "post-merge").exists()


def test_git_install_refuses_non_git_folder_and_malformed_markers(tmp_path, monkeypatch, capsys):
    plain = tmp_path / "no-git"
    plain.mkdir()
    code, out, err = dx(capsys, "hooks", "git-install", "--root", str(plain))
    assert (code, out) == (1, "")
    assert err == "dx: not a git repository: no-git\n"

    repo = tmp_path / "bad-markers"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "post-commit").write_text(f"#!/bin/sh\n{githooks.BLOCK_END}\n{githooks.BLOCK_BEGIN}\n",
                                                         encoding="utf-8", newline="\n")
    monkeypatch.setattr(githooks, "_custom_hooks_path", lambda _root: None)
    with pytest.raises(DxError, match="malformed dx-refresh markers"):
        githooks.install_git_hooks(repo)


def test_git_install_warns_about_custom_hooks_path_without_writing_to_it(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    outside = tmp_path / "custom-hooks"
    outside.mkdir()
    monkeypatch.setattr(githooks, "_custom_hooks_path", lambda _root: str(outside))

    code, out, err = dx(capsys, "hooks", "git-install", "--root", str(repo))
    assert (code, err) == (0, "")
    assert "core.hooksPath is set" in out
    assert list(outside.iterdir()) == []  # never writes to arbitrary paths from repo config


def test_lockfile_blocks_concurrent_refresh_and_reclaims_stale_lock(tmp_path, monkeypatch):
    root = tmp_path / "locked"
    (root / ".dixit").mkdir(parents=True)
    lock = root / ".dixit" / githooks.LOCK_FILE
    lock.write_text(json.dumps({"pid": os.getpid(), "started": time.time()}), encoding="utf-8")

    # Live lock causes both refresh_caches and spawn_background_refresh to skip.
    result = githooks.refresh_caches(root)
    assert result["skipped"] is True
    assert githooks.spawn_background_refresh(root) is False
    assert lock.is_file()

    # Stale lock (dead PID) is reclaimed and cleaned up after refresh.
    monkeypatch.setattr(githooks, "_pid_alive", lambda _pid: False)
    assert githooks._is_lock_stale(lock) is True
    assert githooks._acquire_lock(lock) is True
    assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    lock.unlink()


def test_spawn_background_refresh_uses_detached_process_flags(tmp_path, monkeypatch, capsys):
    root = tmp_path / "bg"
    root.mkdir()
    captured = []

    def fake_popen(cmd, **kw):
        captured.append((cmd, kw))
        return SimpleNamespace(pid=99999)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    code, out, err = dx(capsys, "hooks", "refresh", "--background", "--root", str(root))
    assert (code, err) == (0, "")
    assert out == "# bg  hooks refresh --background  spawned  detected  fresh\n"
    assert len(captured) == 1
    cmd, kw = captured[0]
    assert cmd[1:5] == ["-m", "dxit", "hooks", "refresh"]
    assert kw["stdin"] == subprocess.DEVNULL
    assert kw["stdout"] == subprocess.DEVNULL
    assert kw["stderr"] == subprocess.DEVNULL
    assert kw["close_fds"] is True
    if os.name == "nt":
        assert kw["creationflags"] & subprocess.DETACHED_PROCESS
        assert kw["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert kw["start_new_session"] is True


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_incremental_numstat_history_and_background_refresh_warm_insights_caches(tmp_path, capsys):
    root = tmp_path / "warm"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8", newline="\n")
    (root / "src" / "b.py").write_text("from src.a import a\n\nval = a()\n", encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "initial")

    # Name-only history and numstat history coexist without clobbering each other.
    _h1, origin1, _ = load_history(root)
    assert origin1 == "fresh"
    commits1, n_origin1, _, _ = load_numstat_history(root)
    assert n_origin1 == "fresh" and len(commits1) == 1
    _h2, origin2, _ = load_history(root)
    assert origin2 == "cached"

    # Second linear commit updates numstat history incrementally and matches a cold build.
    (root / "src" / "a.py").write_text("def a():\n    return 2\n", encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "second")
    commits2, n_origin2, _, _ = load_numstat_history(root)
    assert n_origin2 == "fresh"
    assert [c["subject"] for c in commits2] == ["second", "initial"]

    # Compare incremental result against a fresh cold history build.
    history_db_path(root).unlink()
    cold_commits, cold_origin, _, _ = load_numstat_history(root)
    assert cold_origin == "fresh"
    assert commits2 == cold_commits

    # dx hooks refresh warms symbol index, history, and per-file insights metrics cache.
    code, out, err = dx(capsys, "hooks", "refresh", "--root", str(root))
    assert (code, err) == (0, "")
    assert out.startswith("# warm  hooks refresh  detected  fresh\n")
    assert py_db_path(root).is_file()
    assert history_db_path(root).is_file()
    assert metrics_db_path(root).is_file()
    assert not (root / ".dixit" / githooks.LOCK_FILE).exists()

    # Subsequent build_facts hits every warm cache with 0 source misses.
    facts = build_facts(root, graph=True, trends=True)
    assert facts["history"]["origin"] == "cached"
    assert facts["source_cache"]["misses"] == 0
    assert facts["source_cache"]["hits"] == 2

    # Installing git hooks and running a real commit never breaks git commit,
    # and never emits a false core.hooksPath warning from run_git's own -c override.
    code, install_out, err = dx(capsys, "hooks", "git-install", "--root", str(root))
    assert (code, err) == (0, "")
    assert "core.hooksPath" not in install_out
    code, status_out, err = dx(capsys, "hooks", "git-status", "--root", str(root))
    assert (code, err) == (0, "")
    assert "core.hooksPath" not in status_out
    (root / "src" / "a.py").write_text("def a():\n    return 3\n", encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "third")
    # Clean up any brief background refresh before pytest tears down tmp_path.
    for _ in range(40):
        if not (root / ".dixit" / githooks.LOCK_FILE).exists():
            break
        time.sleep(0.1)


def test_crafted_commondir_outside_git_is_ignored(tmp_path):
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    (root / ".git").mkdir(parents=True)
    outside.mkdir()
    (root / ".git" / "commondir").write_text(str(outside), encoding="utf-8")
    assert githooks._hooks_dir(root) == (root / ".git" / "hooks").resolve()
    assert not (outside / "hooks").exists()


def test_custom_hooks_path_ignores_command_scope_override(tmp_path, monkeypatch):
    from types import SimpleNamespace

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(
        githooks,
        "run_git",
        lambda r, *a: SimpleNamespace(
            returncode=0,
            stdout=b"command\t/tmp/no-hooks\n",
        ),
    )
    assert githooks._custom_hooks_path(root) is None
    monkeypatch.setattr(
        githooks,
        "run_git",
        lambda r, *a: SimpleNamespace(
            returncode=0,
            stdout=b"local\t.githooks\ncommand\t/tmp/no-hooks\n",
        ),
    )
    assert githooks._custom_hooks_path(root) == ".githooks"
