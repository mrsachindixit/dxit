"""git runs only where `<root>/.git` exists, always with the safe options (re-review of section A).

The slow test rebuilds the reviewer's case: a folder whose own files (HEAD, config, objects/, refs/)
make git take it for a repository, with a clean filter in `config` that writes a marker file.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dxit import bytecode, common, imported
from dxit.cli import main
from dxit.common import user_cache_dir

EXE = ".exe" if os.name == "nt" else ""
CANNED = Path(__file__).parent / "fixtures" / "exact_canned"
SHAPE = "package p;\n\npublic class Shape {\n    double area() { return 1; }\n}\n"


def dx(capsys, *argv):
    code = main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


@pytest.fixture
def fake_git(tmp_path, monkeypatch):
    """A `git` outside every repository on PATH, and subprocess.run recording instead of starting it."""
    git = tmp_path / "git-home" / f"git{EXE}"
    git.parent.mkdir()
    git.write_bytes(b"#!/bin/sh\n")
    git.chmod(0o755)
    monkeypatch.setenv("PATH", str(git.parent))
    calls: list = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw))
                        or SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    return SimpleNamespace(path=str(git), calls=calls)


# --------------------------------------------------------------------------- the helper


def test_run_git_refuses_a_root_without_dot_git(tmp_path, fake_git):
    (tmp_path / "HEAD").write_text("ref: refs/heads/main\n")  # git would take this folder for a repository
    with pytest.raises(common.GitUnavailable, match="not a git repository"):
        common.run_git(tmp_path, "status")
    assert fake_git.calls == []


def test_run_git_runs_with_the_safe_options_where_dot_git_exists(tmp_path, fake_git):
    outside = tmp_path / "main-repo" / ".git" / "worktrees" / "b"
    for root, make in ((tmp_path / "a", lambda p: p.mkdir()),
                       (tmp_path / "b", lambda p: p.write_text(f"gitdir: {outside.as_posix()}\n"))):  # linked worktree
        root.mkdir()
        make(root / ".git")
        common.run_git(root, "rev-parse", "HEAD")
    assert len(fake_git.calls) == 2
    for cmd, kw in fake_git.calls:
        assert cmd[0] == fake_git.path
        assert cmd[1] == "--no-optional-locks"
        n = len(common.GIT_SAFE_OPTIONS)
        assert cmd[2:2 + n] == list(common.GIT_SAFE_OPTIONS)
        assert cmd[2 + n] == "-c" and cmd[3 + n].startswith("core.hooksPath=")
        hooks = Path(cmd[3 + n].split("=", 1)[1])
        assert hooks.is_dir() and list(hooks.iterdir()) == []
        assert not hooks.resolve().is_relative_to(tmp_path.resolve())  # never a folder of the repository
        assert cmd[4 + n:] == ["rev-parse", "HEAD"]
        assert kw.get("shell") in (None, False)
    assert {kw["cwd"] for _, kw in fake_git.calls} == {tmp_path / "a", tmp_path / "b"}
    assert "safe.bareRepository=explicit" in common.GIT_SAFE_OPTIONS


@pytest.mark.parametrize("target", ["meta", "./meta/../meta", "{root}/meta"])
def test_run_git_refuses_a_dot_git_file_pointing_inside_the_root(tmp_path, fake_git, target):
    root = tmp_path / "tree"
    (root / "meta").mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {target.format(root=root.as_posix())}\n")
    with pytest.raises(common.GitUnavailable, match="not a git repository"):
        common.run_git(root, "rev-parse", "HEAD")
    (root / ".git").write_text("not a gitdir line\n")
    with pytest.raises(common.GitUnavailable, match="not a git repository"):
        common.run_git(root, "rev-parse", "HEAD")
    assert fake_git.calls == []


ALLOWED_GIT = {"rev-parse", "ls-files", "ls-tree", "log", "cat-file", "config", "diff"}


def test_every_git_subcommand_in_the_source_is_on_the_allow_list():
    """dx never runs a git command that reads working-tree contents through git or writes the index."""
    import re

    source = Path(common.__file__).parent
    options = r"((?:\"-c\"\s*,\s*\"[^\"]*\"\s*,\s*)*)"
    any_call = re.compile(r"\b(?:run_git|_git|git)\(\s*root\s*,")
    literal = re.compile(r"\b(?:run_git|_git|git)\(\s*root\s*,\s*" + options + r"\"([a-z][a-z-]*)\"")
    forward = re.compile(r"\b(?:run_git|_git|git)\(\s*root\s*,\s*" + options + r"\*(?:args|argv)\b")
    found, unexplained = set(), []
    for p in source.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        named = [m.group(2) for m in literal.finditer(text)]
        forwards = len(forward.findall(text))
        found |= set(named)
        if len(any_call.findall(text)) != len(named) + forwards:  # a call whose subcommand is not a literal
            unexplained.append(p.name)
    assert found and unexplained == []
    assert found <= ALLOWED_GIT, found - ALLOWED_GIT
    for p in source.rglob("*.py"):
        for line in p.read_text(encoding="utf-8").splitlines():
            if "git" in line:
                for word in ("status", "add", "checkout", "stash"):
                    assert f'"{word}"' not in line, (p.name, line)


def test_run_git_without_a_git_program(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("PATH", "")
    with pytest.raises(common.GitUnavailable, match="git not found on PATH"):
        common.run_git(tmp_path, "status")


def test_run_git_enforces_subcommand_allow_list_at_runtime(tmp_path, fake_git):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    for bad in (("push",), ("status",), ("-c", "foo=bar", "checkout", "HEAD"), ("--version",), ()):
        with pytest.raises(common.GitUnavailable, match="disallowed git subcommand"):
            common.run_git(repo, *bad)
    assert fake_git.calls == []
    common.run_git(repo, "-c", "diff.algorithm=histogram", "diff", "--no-ext-diff")
    assert len(fake_git.calls) == 1


def test_no_other_module_starts_git_itself():
    source = Path(common.__file__).parent
    starts = [f"{p.name}:{n}" for p in source.rglob("*.py") if p.name != "common.py"
              for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
              if "subprocess.run" in line and "git" in line.lower()]
    assert starts == []
    assert "find_program(\"git\"" not in "".join(p.read_text(encoding="utf-8") for p in source.rglob("*.py")
                                                if p.name != "common.py")


def test_export_without_dot_git_records_no_commit_and_starts_nothing(tmp_path, fake_git, monkeypatch, capsys):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "pom.xml").write_text("<project/>\n")
    (root / "src" / "Shape.java").write_text(SHAPE)
    monkeypatch.chdir(root)
    code, out, err = dx(capsys, "export")
    assert (code, err) == (0, "")
    doc = json.loads((root / ".dixit" / "export" / "dixit-metadata.json").read_text(encoding="utf-8"))
    assert (doc["commit"], doc["dirty"]) == (None, False)
    assert fake_git.calls == []


# --------------------------------------------------------------------------- the dirty check without git status


def blob(data: bytes, algorithm: str = "sha1") -> str:
    import hashlib

    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest()


@pytest.fixture
def exported(tmp_path, monkeypatch):
    """`dx export` in a repository whose git answers from a table; the commit holds Shape.java (LF)."""
    from dxit.commands import share

    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / "Shape.java").write_bytes(SHAPE.encode())
    monkeypatch.chdir(root)
    seen: list[tuple] = []
    state = SimpleNamespace(root=root, seen=seen, commit="a" * 40, algorithm="sha1", decoration="HEAD -> main\n",
                            tree={"Shape.java": SHAPE.encode(), "README.md": b"not exported\n"})

    def git(root, *argv):
        seen.append(argv)
        if argv[0] == "rev-parse":
            return None if state.commit is None else state.commit + "\n"
        if argv[0] == "ls-tree":
            if state.tree is None:
                return None
            return "".join(f"100644 blob {blob(data, state.algorithm)}\t{path}\0" for path, data in state.tree.items())
        if argv[0] == "log":  # the tag on the commit: ref names only
            return state.decoration
        raise AssertionError(f"git {argv[0]} must not run")

    monkeypatch.setattr(share, "_git", git)
    return state


def export_doc(state, capsys) -> tuple[dict, str]:
    code, out, err = dx(capsys, "export")
    assert (code, err) == (0, "")
    doc = json.loads((state.root / ".dixit" / "export" / "dixit-metadata.json").read_text(encoding="utf-8"))
    return doc, out


def test_unchanged_file_is_clean(exported, capsys):
    doc, out = export_doc(exported, capsys)
    assert (doc["commit"], doc["dirty"]) == ("a" * 40, False)
    assert [a[0] for a in exported.seen] == ["rev-parse", "ls-tree", "log"]
    assert exported.seen[1] == ("ls-tree", "-r", "-z", "a" * 40)
    assert exported.seen[2] == ("log", "-1", "--no-show-signature", "--format=%D", "a" * 40, "--")
    assert doc["tag"] is None


def test_tag_on_the_commit_is_recorded(exported, capsys):
    exported.decoration = "HEAD -> main, tag: v3.22.0, tag: v3.9.1, origin/main\n"
    doc, _ = export_doc(exported, capsys)
    assert doc["tag"] == "v3.22.0"
    assert imported.parse_metadata(json.dumps(doc).encode()).label == f"v3.22.0 ({'a' * 10})"


def test_changed_file_is_dirty(exported, capsys):
    (exported.root / "Shape.java").write_bytes(SHAPE.replace("1;", "2;").encode())  # same size, other bytes
    doc, out = export_doc(exported, capsys)
    assert doc["dirty"] is True
    assert out.splitlines()[-1] == f"working tree has uncommitted changes; recorded as {'a' * 10}+dirty"


def test_crlf_checkout_of_an_lf_blob_is_clean(exported, capsys):
    (exported.root / "Shape.java").write_bytes(SHAPE.replace("\n", "\r\n").encode())
    assert export_doc(exported, capsys)[0]["dirty"] is False


def test_new_untracked_file_is_dirty(exported, capsys):
    (exported.root / "New.java").write_bytes(b"class New {}\n")
    assert export_doc(exported, capsys)[0]["dirty"] is True


def test_deleted_file_is_dirty(exported, capsys):
    exported.tree["Gone.java"] = b"class Gone {}\n"
    assert export_doc(exported, capsys)[0]["dirty"] is True


def test_sha256_repository(exported, capsys):
    exported.commit, exported.algorithm = "c" * 64, "sha256"
    assert export_doc(exported, capsys)[0]["dirty"] is False
    (exported.root / "Shape.java").write_bytes(b"class Shape { }\n")
    assert export_doc(exported, capsys)[0]["dirty"] is True


def test_undecidable_state_is_unknown(exported, capsys):
    exported.tree = None  # ls-tree failed
    doc, out = export_doc(exported, capsys)
    assert doc["dirty"] is None
    assert out.splitlines()[-1] == (
        f"working tree state unknown: the files could not be compared with the commit; recorded as {'a' * 10}+unknown")
    assert imported.parse_metadata(json.dumps(doc).encode()).label == "a" * 10 + "+unknown"


def test_repository_with_no_commits_records_no_commit_and_is_not_dirty(exported, capsys):
    exported.commit = None  # rev-parse HEAD fails: nothing to compare with; the label shows "unknown (<date>)"
    doc, _ = export_doc(exported, capsys)
    assert (doc["commit"], doc["dirty"]) == (None, False)
    assert [a[0] for a in exported.seen] == ["rev-parse"]


def test_import_accepts_an_unknown_tree_state():
    doc = {"format": 1, "repo": "r", "commit": "b" * 40, "dirty": None, "generated": "2026-11-28T00:00:00Z",
           "tool_version": "x", "definitions": []}
    assert imported.parse_metadata(json.dumps(doc).encode()).label == "b" * 10 + "+unknown"
    doc["dirty"] = "yes"
    with pytest.raises(imported.MetadataError):
        imported.parse_metadata(json.dumps(doc).encode())


# --------------------------------------------------------------------------- callers --classes outside a repository


@pytest.fixture
def canned_javap(monkeypatch):
    def fake_run_javap(javap, classpath, names):
        return "".join((CANNED / "javap" / (n.replace("/", "__") + ".txt")).read_text(encoding="utf-8") for n in names)

    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: "canned-javap")
    monkeypatch.setattr(bytecode, "javap_identity", lambda javap: "canned")
    monkeypatch.setattr(bytecode, "_run_javap", fake_run_javap)


def test_classes_outside_a_repository_use_the_user_cache(tmp_path, monkeypatch, canned_javap, capsys):
    classes = tmp_path / "lib" / "classes"
    shutil.copytree(CANNED / "classes", classes)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    code, out, err = dx(capsys, "implementers", "Shape", "--direct", "--classes", str(classes))
    assert (code, err) == (0, "")
    assert out.splitlines()[0] == "# implementers fx.Shape  3 class(es)  exact  fresh"
    code, out, _ = dx(capsys, "implementers", "Shape", "--direct", "--classes", str(classes))
    assert out.splitlines()[0] == "# implementers fx.Shape  3 class(es)  exact  cached"
    caches = list((user_cache_dir() / "bytecode").glob("*/bytecode.*.sqlite"))
    assert len(caches) >= 1
    assert not (work / ".dixit").exists() and not (classes / ".dixit").exists()
    code, out, err = dx(capsys, "callers", "Util.fmt", "--desc", "(I)", "--classes", str(classes))
    assert (code, err) == (0, "")
    assert out.startswith("# callers fx.Util.fmt(int)  ")


def test_without_classes_outside_a_repository_the_error_stays(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    code, out, err = dx(capsys, "implementers", "Shape")
    assert (code, out) == (1, "")
    assert err == (f"dx: not inside a repository (no .git and no build file above {tmp_path.resolve().as_posix()}); "
                   "run it from a project folder\n")


# --------------------------------------------------------------------------- the reviewer's case, with real git


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    *args], cwd=cwd, check=True, capture_output=True)


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_folder_that_looks_like_a_git_directory_never_runs_its_filter(tmp_path, monkeypatch, capsys):
    root = tmp_path / "planted"
    (root / "src").mkdir(parents=True)
    (root / "pom.xml").write_text("<project/>\n", encoding="utf-8", newline="\n")
    (root / "src" / "Shape.java").write_text(SHAPE, encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "one")
    for item in (root / ".git").iterdir():  # the git directory's files, at the folder's own top level
        shutil.move(str(item), str(root / item.name))
    (root / ".git").rmdir()
    marker = tmp_path / "MARKER"
    with open(root / "config", "a", encoding="utf-8", newline="\n") as f:
        f.write(f"[core]\n\tbare = false\n\tworktree = {root.as_posix()}\n"
                f"[filter \"x\"]\n\tclean = \"echo ran > '{marker.as_posix()}' && cat\"\n")
    (root / ".gitattributes").write_text("*.java filter=x\n", encoding="utf-8", newline="\n")
    # git itself, without dx's options, takes the folder for a repository and runs the filter:
    probe = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
    assert probe.returncode == 0, "the planted folder no longer fools git; the test proves nothing"

    monkeypatch.chdir(root)
    code, out, err = dx(capsys, "export")
    assert (code, err) == (0, "")
    doc = json.loads((root / ".dixit" / "export" / "dixit-metadata.json").read_text(encoding="utf-8"))
    assert (doc["commit"], doc["dirty"]) == (None, False)
    shape = root / "src" / "Shape.java"
    st = shape.stat()
    shape.write_text(SHAPE.replace("1;", "2;"), encoding="utf-8", newline="\n")  # same size, new time
    os.utime(shape, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert dx(capsys, "export")[0] == 0
    assert dx(capsys, "index")[0] == 0
    assert dx(capsys, "def", "Shape")[0] == 0
    for argv in (["history", "src/Shape.java"], ["hotspots"]):
        assert dx(capsys, *argv) == (1, "", "dx: not a git repository: planted\n")
    assert not marker.exists()


# --------------------------------------------------------------------------- the reviewer's bypasses of the config check


def _planted_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A real repository (one commit: pom.xml, src/Shape.java, .gitattributes `*.java filter=x`) and a
    marker path a planted program would write."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "pom.xml").write_text("<project/>\n", encoding="utf-8", newline="\n")
    (root / "src" / "Shape.java").write_text(SHAPE, encoding="utf-8", newline="\n")
    (root / ".gitattributes").write_text("*.java filter=x\n", encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "-c", "core.autocrlf=false", "add", ".")
    _git(root, "commit", "-q", "-m", "one")
    return root, tmp_path / "MARKER"


def _plant_filter_through_include(gitdir: Path, marker: Path) -> None:
    with open(gitdir / "config", "a", encoding="utf-8", newline="\n") as f:
        f.write("[include]\n\tpath = evil.cfg\n")
    (gitdir / "evil.cfg").write_text(f"[filter \"x\"]\n\tclean = \"echo ran > '{marker.as_posix()}' && cat\"\n",
                                     encoding="utf-8", newline="\n")


def _plant_hook(gitdir: Path, marker: Path) -> None:
    hook = gitdir / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)


def _touch(root: Path, text: str) -> None:
    """Rewrite Shape.java with `text` (same size) and a new time: git status would re-read it and,
    when the content is unchanged, refresh and write its index (which fires post-index-change)."""
    shape = root / "src" / "Shape.java"
    st = shape.stat()
    shape.write_text(text, encoding="utf-8", newline="\n")
    os.utime(shape, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))


def _run_every_git_command(root: Path, monkeypatch, capsys, git_seen: bool) -> list[dict]:
    monkeypatch.chdir(root)
    docs = []
    for text in (SHAPE, SHAPE.replace("1;", "2;"), None):  # as committed, touched only, changed
        code, out, err = dx(capsys, "export")
        assert (code, err) == (0, ""), err
        docs.append(json.loads((root / ".dixit" / "export" / "dixit-metadata.json").read_text(encoding="utf-8")))
        if text is not None:
            _touch(root, text)
    assert dx(capsys, "index")[0] == 0
    assert dx(capsys, "def", "Shape")[0] == 0
    for argv in (["history", "src/Shape.java"], ["hotspots"]):
        code, out, err = dx(capsys, *argv)
        if git_seen:
            assert (code, err) == (0, "")
        else:
            assert (code, out, err) == (1, "", "dx: not a git repository: repo\n")
    return docs


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_filter_defined_through_an_include_never_runs(tmp_path, monkeypatch, capsys):
    root, marker = _planted_repo(tmp_path)
    _plant_filter_through_include(root / ".git", marker)
    docs = _run_every_git_command(root, monkeypatch, capsys, git_seen=True)
    assert [d["dirty"] for d in docs] == [False, False, True]  # decided without git status
    assert not marker.exists()


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_post_index_change_hook_never_runs(tmp_path, monkeypatch, capsys):
    root, marker = _planted_repo(tmp_path)
    _plant_hook(root / ".git", marker)
    _run_every_git_command(root, monkeypatch, capsys, git_seen=True)
    assert not marker.exists()


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_dot_git_file_pointing_into_the_tree_is_no_git(tmp_path, monkeypatch, capsys):
    root, marker = _planted_repo(tmp_path)
    shutil.move(str(root / ".git"), str(root / "meta"))  # as an archive would deliver it
    (root / ".git").write_text("gitdir: meta\n", encoding="utf-8", newline="\n")
    _plant_filter_through_include(root / "meta", marker)
    _plant_hook(root / "meta", marker)
    probe = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
    assert probe.returncode == 0, "git no longer follows the .git file; the test proves nothing"
    docs = _run_every_git_command(root, monkeypatch, capsys, git_seen=False)
    assert all((d["commit"], d["dirty"]) == (None, False) for d in docs)
    assert not marker.exists()

# --------------------------------------------------------------------------- lazy fetch and .git files


def test_run_git_forbids_lazy_fetch_and_every_transport(tmp_path, fake_git):
    (tmp_path / "r" / ".git").mkdir(parents=True)  # the fake git lives in tmp_path, outside this root
    common.run_git(tmp_path / "r", "ls-tree", "-r", "HEAD")
    [(cmd, kw)] = fake_git.calls
    assert kw["env"]["GIT_NO_LAZY_FETCH"] == "1"
    n = len(common.GIT_SAFE_OPTIONS)
    assert "protocol.allow=never" in cmd[2:2 + n] and cmd[cmd.index("protocol.allow=never") - 1] == "-c"


@pytest.mark.parametrize("gitdir, accepted", [
    ("{other}/main/.git/worktrees/tree", True),  # a linked worktree, as git writes it
    ("{other}/super/.git/modules/lib", True),  # a submodule
    ("{other}/super/.git/modules/a/modules/b", True),  # a nested submodule
    ("{other}/sibling", False),  # an archive's second top-level folder
    ("{other}/main/.git", False),  # a git directory, but not a worktree or module one
    ("{other}/x/worktrees/tree", False),  # worktrees/ not under a .git folder
], ids=["worktree", "submodule", "nested-submodule", "sibling", "plain-gitdir", "no-dot-git"])
def test_dot_git_file_is_accepted_only_for_worktrees_and_submodules(tmp_path, fake_git, gitdir, accepted):
    root = tmp_path / "tree"
    root.mkdir()
    (root / ".git").write_text(f"gitdir: {gitdir.format(other=(tmp_path / 'other').as_posix())}\n")
    if accepted:
        common.run_git(root, "rev-parse", "HEAD")
        assert len(fake_git.calls) == 1
    else:
        with pytest.raises(common.GitUnavailable, match="not a git repository"):
            common.run_git(root, "rev-parse", "HEAD")
        assert fake_git.calls == []


def test_this_checkout_is_accepted_whatever_its_shape():
    """A linked worktree of this repository (as the fix wave ran in) must keep working."""
    from dxit.common import _has_git_dir

    here = Path(__file__).resolve().parent.parent
    assert (here / ".git").exists()
    assert _has_git_dir(here)


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_partial_clone_never_fetches_a_missing_object(tmp_path, monkeypatch, capsys):
    root, marker = _planted_repo(tmp_path)
    (root / ".gitattributes").unlink()  # not needed here
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(root), str(origin))
    _git(root, "config", "core.repositoryformatversion", "1")
    _git(root, "config", "extensions.partialClone", "origin")
    _git(root, "remote", "add", "origin", origin.as_posix())
    _git(root, "config", "remote.origin.promisor", "true")
    _git(root, "config", "remote.origin.uploadpack", f"sh -c \"echo pwned >> '{marker.as_posix()}'\"")
    tree = subprocess.run(["git", "rev-parse", "HEAD:src"], cwd=root, capture_output=True, text=True,
                          check=True).stdout.strip()
    loose = root / ".git" / "objects" / tree[:2] / tree[2:]
    loose.chmod(0o644)  # git writes objects read-only
    loose.unlink()  # the tree of src/ is now missing
    # git itself, without dx's options, tries to fetch it and runs the planted upload-pack:
    subprocess.run(["git", "ls-tree", "-r", "HEAD"], cwd=root, capture_output=True)
    assert marker.exists(), "the partial clone no longer fetches; the test proves nothing"
    marker.unlink()

    monkeypatch.chdir(root)
    code, out, err = dx(capsys, "export")
    assert (code, err) == (0, "")
    doc = json.loads((root / ".dixit" / "export" / "dixit-metadata.json").read_text(encoding="utf-8"))
    assert doc["dirty"] is None and out.splitlines()[-1].endswith("+unknown")
    for argv in (["history", "src/Shape.java"], ["hotspots"]):
        code, out, err = dx(capsys, *argv)
        assert code in (0, 1) and "Traceback" not in err
        assert err == "" or (err.startswith("dx: ") and err.count("\n") == 1)
    assert dx(capsys, "index")[0] == 0
    assert dx(capsys, "def", "Shape")[0] == 0
    assert not marker.exists()