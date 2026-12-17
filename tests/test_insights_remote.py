import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dxit.cli import main
from dxit.insights.multi import build_multi_facts
from dxit.insights.remotes import complete_remote, parse_remote_url, remote_facts
from dxit.insights.render import decode_embedded_facts, render_report

HEAD = "a" * 40


@pytest.mark.parametrize(("raw", "provider", "base", "file_part", "commit_part"), [
    ("https://user:secret@github.com/org/repo.git", "github", "https://github.com/org/repo", "/blob/", "/commit/"),
    ("ssh://git@github.com/org/repo.git", "github", "https://github.com/org/repo", "/blob/", "/commit/"),
    ("git@github.com:org/repo.git", "github", "https://github.com/org/repo", "/blob/", "/commit/"),
    ("https://user:secret@gitlab.example.com/group/sub/repo.git", "gitlab", "https://gitlab.example.com/group/sub/repo", "/-/blob/", "/-/commit/"),
    ("git@gitlab.example.com:group/repo.git", "gitlab", "https://gitlab.example.com/group/repo", "/-/blob/", "/-/commit/"),
    ("https://example.test/group/repo/-/tree/main", "gitlab", "https://example.test/group/repo", "/-/blob/", "/-/commit/"),
    ("ssh://git@bitbucket.org/workspace/repo.git", "bitbucket", "https://bitbucket.org/workspace/repo", "/src/", "/commit/"),
    ("https://user:secret@bitbucket.example.com/scm/PROJ/repo.git", "bitbucket", "https://bitbucket.example.com/projects/PROJ/repos/repo", "/src/", "/commit/"),
    ("ssh://git@stash.example.com:7999/PROJ/repo.git", "bitbucket", "https://stash.example.com/projects/PROJ/repos/repo", "/src/", "/commit/"),
    ("https://user:secret@dev.azure.com/org/project/_git/repo", "azure", "https://dev.azure.com/org/project/_git/repo", "?path=/", "/commit/"),
    ("git@ssh.dev.azure.com:v3/org/project/repo", "azure", "https://dev.azure.com/org/project/_git/repo", "?path=/", "/commit/"),
    ("https://user:secret@org.visualstudio.com/DefaultCollection/project/_git/repo", "azure", "https://org.visualstudio.com/DefaultCollection/project/_git/repo", "?path=/", "/commit/"),
])
def test_remote_url_forms_are_sanitized_and_completed(raw, provider, base, file_part, commit_part):
    descriptor, note = parse_remote_url(raw)
    assert note is None
    assert descriptor == {"provider": provider, "host": descriptor["host"], "base": base}
    remote = complete_remote(descriptor, HEAD)
    assert remote["head"] == HEAD
    assert file_part in remote["file_prefix"]
    assert remote["commit_prefix"].endswith(commit_part)
    encoded = json.dumps(remote)
    assert "user" not in encoded and "secret" not in encoded


@pytest.mark.parametrize("raw", [
    "javascript:alert(1)",
    'https://github.com/org/repo"onclick=alert(1)',
    "https://github.com/org/<repo>",
    "https://github.com/org/repo\\evil",
    "https://user:secret@github.com/org/repo.git?access_token=secret",
    "https://user:secret@github.com/org/repo.git#secret",
    "https://github.com/org/repo.git%0Asecret",
    "https://user:secret@github.com.evil.test/org/repo.git",
])
def test_hostile_or_unknown_remotes_produce_no_link_and_never_echo_secrets(raw):
    descriptor, note = parse_remote_url(raw)
    assert descriptor is None
    assert note
    assert "secret" not in note
    assert "<" not in note and '"' not in note and "javascript:" not in note


def test_unknown_host_has_a_sanitized_note():
    descriptor, note = parse_remote_url("https://user:secret@example.com/org/repo.git")
    assert descriptor is None
    assert "example.com" in note
    assert "user" not in note and "secret" not in note


def test_remote_facts_uses_only_hardened_config_and_rev_parse(monkeypatch):
    calls = []

    def fake_git(root, *args, timeout=None):
        calls.append(args)
        if args[0] == "config":
            return SimpleNamespace(returncode=0, stdout=b"https://user:secret@github.com/org/repo.git\n")
        return SimpleNamespace(returncode=0, stdout=(HEAD + "\n").encode())

    monkeypatch.setattr("dxit.insights.remotes.run_git", fake_git)
    remote, note = remote_facts(Path("repo"))
    assert note is None
    assert remote["base"] == "https://github.com/org/repo"
    assert calls == [("config", "--get", "remote.origin.url"), ("rev-parse", "HEAD")]
    assert "secret" not in json.dumps(remote)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is needed to execute the remote-link helpers")
@pytest.mark.parametrize(("raw", "expected_file", "line_suffix"), [
    ("git@github.com:org/repo.git", "https://github.com/org/repo/blob/" + HEAD + "/src/a%20b%23.py", "#L10-L20"),
    ("git@gitlab.example.com:group/repo.git", "https://gitlab.example.com/group/repo/-/blob/" + HEAD + "/src/a%20b%23.py", "#L10-20"),
    ("git@bitbucket.org:workspace/repo.git", "https://bitbucket.org/workspace/repo/src/" + HEAD + "/src/a%20b%23.py", "#lines-10:20"),
    ("git@ssh.dev.azure.com:v3/org/project/repo", "https://dev.azure.com/org/project/_git/repo?path=/src/a%20b%23.py&version=GC" + HEAD, "&line=10&lineEnd=20"),
])
def test_javascript_file_commit_and_line_urls(raw, expected_file, line_suffix):
    descriptor, note = parse_remote_url(raw)
    assert note is None
    remote = complete_remote(descriptor, HEAD)
    html = render_report({"repository": {"name": "sample"}})
    helpers = html.split("// REMOTE_LINK_HELPERS_START", 1)[1].split("\n", 1)[1].split("// REMOTE_LINK_HELPERS_END", 1)[0]
    script = helpers + "\nconst remote = " + json.dumps(remote) + ";\n" + f"""
const expected = {json.dumps(expected_file + line_suffix)};
if (remoteFileHref(remote, 'src/a b#.py', 10, 20) !== expected) throw new Error(remoteFileHref(remote, 'src/a b#.py', 10, 20));
if (remoteCommitHref(remote, {json.dumps(HEAD)}) !== remote.commit_prefix + {json.dumps(HEAD)}) throw new Error('commit URL');
if (remoteFileHref(remote, '../secret') !== null) throw new Error('parent path accepted');
if (remoteCommitHref(remote, 'not-a-sha') !== null) throw new Error('invalid SHA accepted');
const hostile = {{...remote, file_prefix: 'javascript:alert(1)'}};
if (remoteFileHref(hostile, 'a.py') !== null) throw new Error('hostile prefix accepted');
"""
    result = subprocess.run(["node", "--eval", script], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def git(repo, *args, env=None):
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env={**os.environ, **(env or {})},
                   check=True, capture_output=True)


@pytest.mark.slow
def test_cli_remote_links_opt_in_and_off_has_no_urls(tmp_path, capsys):
    root = tmp_path / "remote-repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Local")
    git(root, "config", "user.email", "local@example.com")
    (root / "a.py").write_text("value = 1\n", encoding="utf-8")
    git(root, "add", "a.py")
    stamp = "2025-01-01T12:00:00+00:00"
    git(root, "commit", "-q", "-m", "initial", env={
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
        "GIT_AUTHOR_NAME": "Alice", "GIT_COMMITTER_NAME": "Alice",
        "GIT_AUTHOR_EMAIL": "private@example.com", "GIT_COMMITTER_EMAIL": "private@example.com",
    })
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    git(root, "remote", "add", "origin", "https://user:secret@github.com/org/repo.git")

    target = tmp_path / "remote.html"
    assert main(["insights", "report", str(root), "--no-graph", "--remote-links", "--out", str(target)]) == 0
    capsys.readouterr()
    html = target.read_text(encoding="utf-8")
    decoded = json.dumps(decode_embedded_facts(html))
    assert "secret" not in html and "user:secret" not in html and "user@github" not in html
    assert "secret" not in decoded and "user:secret" not in decoded and "user@github" not in decoded
    assert "Contains links to " in html
    assert f"https://github.com/org/repo/blob/{head}/" in decoded
    assert f"https://github.com/org/repo/commit/" in decoded
    assert '"remoteLinks":true' in html

    off = build_multi_facts(root, graph=False)
    off_html = render_report(off)
    remaining = off_html.replace("https://github.com/mrsachindixit/dxit", "").replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in remaining and "https://" not in remaining
    assert "remote" not in off["repositories"][0]["repository"]
