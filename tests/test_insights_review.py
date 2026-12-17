"""Tests for dx insights review (fast unit + slow real-git integration)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dxit import githistory
from dxit.cli import main
from dxit.insights.review import build_review, format_review_text, render_review_html


def _dx(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def _git(repo: Path, *args: str, env: dict | None = None) -> None:
    subprocess.run(
        [
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=repo, check=True, capture_output=True, env=env,
    )


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def test_review_fast_detects_hotspot_knowledge_loss_coupling_and_html(tmp_path, monkeypatch, capsys):
    root = tmp_path / "revrepo"
    (root / ".git").mkdir(parents=True)
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/core.py", "def run(x: int) -> int:\n    if x > 0:\n        return x\n    return 0\n")
    _write(root, "pkg/partner.py", "VAL = 1\n")
    _write(root, "tests/test_core.py", "from pkg.core import run\n\ndef test_it():\n    assert run(1) == 1\n")

    # Stub working tree change on pkg/core.py with a signature change from old blob.
    old_core = b"def run(x: int, old: int) -> int:\n    return x + old\n"
    monkeypatch.setattr(
        "dxit.impact.diff_entries",
        lambda r, **kw: ([
            type("CF", (), {
                "rel": "pkg/core.py", "old_blob": "1" * 40, "old_bytes": old_core,
                "new_bytes": (root / "pkg/core.py").read_bytes(), "is_new": False,
            })()
        ], "working tree"),
    )

    # Stub numstat history (4 old commits by Retired Dev on core.py + partner.py; 1 recent commit by Active Dev on __init__.py).
    commits = [
        {"hash": "1" * 40, "author": "Active Dev", "date": "2026-12-01T10:00:00+00:00",
         "subject": "recent", "files": [{"path": "pkg/__init__.py", "added": 1, "deleted": 0}]},
        *[
            {"hash": f"{i}" * 40, "author": "Retired Dev", "date": f"2025-01-0{i}T10:00:00+00:00",
             "subject": f"old {i}",
             "files": [{"path": "pkg/core.py", "added": 10, "deleted": 1},
                       {"path": "pkg/partner.py", "added": 4, "deleted": 0}]}
            for i in range(2, 6)
        ],
    ]
    monkeypatch.setattr(
        "dxit.insights.review.load_history_snapshot",
        lambda r, **kw: (commits, "fresh", False, False),
    )
    plain_log = "".join(
        f"\x01Retired Dev\x002025-01-0{i}T10:00:00+00:00\x02\x00\npkg/core.py\x00pkg/partner.py\x00"
        for i in range(2, 6)
    )
    monkeypatch.setattr(
        githistory,
        "git",
        lambda r, *a: (0, "true\n.git\n" + "a" * 40 + "\n") if a[0] == "rev-parse" else (0, plain_log),
    )

    review = build_review(root, now="2026-12-09T00:00:00+00:00", inactive_days=180)
    assert review["risk"] == "high"
    assert len(review["hotspots_touched"]) == 1
    assert len(review["knowledge_loss_touched"]) == 1
    assert review["knowledge_loss_touched"][0]["main_author"] == "Retired Dev"
    assert len(review["missing_coupling"]) == 1
    assert review["missing_coupling"][0]["partner"] == "pkg/partner.py"
    assert len(review["signature_changes"]) == 1
    assert any(t["path"] == "tests/test_core.py" for t in review["affected_tests"])

    # --no-names anonymizes authors cleanly.
    anon = build_review(root, now="2026-12-09T00:00:00+00:00", no_names=True)
    assert anon["knowledge_loss_touched"][0]["main_author"].startswith("dev ")
    assert "Retired Dev" not in format_review_text(anon)

    # HTML output is self-contained, local-only, and escapes special characters.
    html_out = render_review_html(review)
    assert "<!doctype html>" in html_out
    assert "RISK: HIGH" in html_out
    assert "pkg/partner.py" in html_out
    assert "http://" not in html_out and "https://" not in html_out

    # CLI flags: --json and --html
    monkeypatch.chdir(root)
    html_file = root / ".dixit" / "review.html"
    code, out, err = _dx(capsys, "insights", "review", "--html", str(html_file))
    assert (code, err) == (0, "")
    assert out.startswith("# revrepo  insights review  working tree  1 file(s)  risk high  ")
    assert html_file.is_file()

    code, out_json, err = _dx(capsys, "insights", "review", "--json")
    assert (code, err) == (0, "")
    parsed = json.loads(out_json)
    assert parsed["risk"] == "high"


def test_review_clean_working_tree_fast(tmp_path, monkeypatch, capsys):
    root = tmp_path / "cleanrepo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr("dxit.impact.diff_entries", lambda r, **kw: ([], "working tree"))
    monkeypatch.setattr("dxit.insights.review.load_history_snapshot", lambda r, **kw: ([], "fresh", False, False))
    monkeypatch.chdir(root)

    code, out, err = _dx(capsys, "insights", "review")
    assert (code, err) == (0, "")
    assert out.startswith("# cleanrepo  insights review  working tree  0 file(s)  risk clean  git  fresh\n")
    assert "no changed files to review" in out


@pytest.mark.slow
def test_review_real_git_branch_range(tmp_path, monkeypatch, capsys):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path / "gitrev"
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/svc.py", "def handle(x):\n    return x\n")
    _write(root, "pkg/config.py", "MODE = 1\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    for i in range(1, 5):
        _write(root, "pkg/svc.py", f"def handle(x):\n    return x + {i}\n")
        _write(root, "pkg/config.py", f"MODE = {i}\n")
        _git(root, "commit", "-q", "-a", "-m", f"pair {i}")

    # Now make a branch commit changing only pkg/svc.py (missing coupled pkg/config.py).
    _write(root, "pkg/svc.py", "def handle(x, y):\n    return x + y\n")
    _git(root, "commit", "-q", "-a", "-m", "break sig without config")

    monkeypatch.chdir(root)
    code, out, err = _dx(capsys, "insights", "review", "--base", "HEAD~1")
    assert (code, err) == (0, "")
    assert "risk high" in out.splitlines()[0]
    assert "pkg/config.py" in out
    assert "handle" in out
