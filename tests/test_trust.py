"""What dx runs: nothing in a repository decides which program runs or with which options.

The programs here are empty files that are never started: every place that would start a process
is replaced by a recorder.
"""

import json
import os
from pathlib import Path

import pytest

from dxit import buildinfo, bytecode, common, githistory, symindex
from dxit.common import DxError, find_program, trusted_program, user_cache_dir

EXE = ".exe" if os.name == "nt" else ""


def make_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository as the current folder, no JAVA_HOME, nothing probed yet in this process."""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr(bytecode, "_probed_in_process", {})
    return root


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    """A folder outside the repository holding only a javac launcher (no javap), alone on PATH."""
    javac = make_exe(tmp_path / "launchers" / f"javac{EXE}")
    monkeypatch.setenv("PATH", str(javac.parent))
    return javac


@pytest.fixture
def probes(monkeypatch):
    """Records each `java.home` probe instead of starting a JVM; it answers nothing."""
    calls: list[str] = []
    monkeypatch.setattr(bytecode, "_java_home_of", lambda exe, args: calls.append(exe) or None)
    return calls


def remember(entries: dict[str, str]) -> Path:
    memory = user_cache_dir() / "javap.json"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text(json.dumps(entries), encoding="utf-8")
    return memory


@pytest.fixture(autouse=True)
def _fresh_memory():
    (user_cache_dir() / "javap.json").unlink(missing_ok=True)
    yield
    (user_cache_dir() / "javap.json").unlink(missing_ok=True)


# --------------------------------------------------------------------------- javap


def test_planted_javap_json_in_the_repository_is_ignored(repo, launcher, probes):
    planted = make_exe(repo / "tools" / f"javap{EXE}")
    (repo / ".dixit").mkdir()
    (repo / ".dixit" / "javap.json").write_text(
        json.dumps({str(launcher.resolve()): str(planted)}), encoding="utf-8")
    assert bytecode.find_javap(repo) is None
    assert probes == [str(launcher)]  # asked javac instead of trusting the file


def test_remembered_javap_inside_the_repository_is_refused(repo, launcher, probes, tmp_path, monkeypatch):
    planted = make_exe(repo / "tools" / f"javap{EXE}")
    remember({str(launcher.resolve()): str(planted)})
    assert bytecode.find_javap(repo) is None
    monkeypatch.chdir(tmp_path)  # not started inside it either: the root alone refuses it
    assert bytecode.find_javap(repo) is None


def test_remembered_javap_with_another_file_name_is_refused(repo, launcher, probes, tmp_path):
    other = make_exe(tmp_path / "elsewhere" / f"tool{EXE}")
    remember({str(launcher.resolve()): str(other)})
    assert bytecode.find_javap(repo) is None


def test_remembered_javap_in_the_current_folder_is_refused(tmp_path, launcher, probes, monkeypatch):
    monkeypatch.setattr(bytecode, "_probed_in_process", {})
    monkeypatch.delenv("JAVA_HOME", raising=False)
    here = tmp_path / "work"
    planted = make_exe(here / f"javap{EXE}")
    monkeypatch.chdir(here)
    remember({str(launcher.resolve()): str(planted)})
    assert bytecode.find_javap(None) is None


def test_remembered_javap_outside_is_used_without_a_probe(repo, launcher, probes, tmp_path):
    javap = make_exe(tmp_path / "jdk" / "bin" / f"javap{EXE}")
    remember({str(launcher.resolve()): str(javap)})
    assert bytecode.find_javap(repo) == str(javap)
    assert probes == []


def test_probe_answer_is_remembered_per_user_not_in_the_repository(repo, launcher, tmp_path, monkeypatch):
    javap = make_exe(tmp_path / "jdk" / "bin" / f"javap{EXE}")
    monkeypatch.setattr(bytecode, "_java_home_of", lambda exe, args: str(tmp_path / "jdk"))
    assert bytecode.find_javap(repo) == str(javap)
    memory = json.loads((user_cache_dir() / "javap.json").read_text(encoding="utf-8"))
    assert memory == {str(launcher.resolve()): str(javap)}
    assert not (repo / ".dixit").exists()


def test_java_home_reported_inside_the_repository_is_refused(repo, launcher, monkeypatch):
    make_exe(repo / "jdk" / "bin" / f"javap{EXE}")
    monkeypatch.setattr(bytecode, "_java_home_of", lambda exe, args: str(repo / "jdk"))
    assert bytecode.find_javap(repo) is None
    assert not (user_cache_dir() / "javap.json").exists()


def test_java_home_variable_inside_the_repository_is_refused(repo, probes, monkeypatch):
    make_exe(repo / "jdk" / "bin" / f"javap{EXE}")
    monkeypatch.setenv("JAVA_HOME", str(repo / "jdk"))
    monkeypatch.setenv("PATH", "")
    assert bytecode.find_javap(repo) is None


def test_javap_in_the_current_folder_or_a_relative_path_entry_is_not_found(repo, probes, monkeypatch):
    make_exe(repo / f"javap{EXE}")
    monkeypatch.setenv("PATH", os.pathsep.join([".", ""]))
    assert bytecode.find_javap(repo) is None


def test_javap_on_path_but_inside_the_repository_is_refused(repo, probes, monkeypatch):
    make_exe(repo / "bin" / f"javap{EXE}")
    monkeypatch.setenv("PATH", str(repo / "bin"))
    assert bytecode.find_javap(repo) is None


def test_javap_on_path_outside_is_found(repo, probes, tmp_path, monkeypatch):
    javap = make_exe(tmp_path / "jdk" / "bin" / f"javap{EXE}")
    monkeypatch.setenv("PATH", str(javap.parent))
    assert bytecode.find_javap(repo) == str(javap)


def test_class_names_that_javap_would_read_as_options_are_not_passed(repo, monkeypatch):
    classes = repo / "target" / "classes"
    classes.mkdir(parents=True)
    for name in ("-J-Dplanted=1.class", "@argfile.class"):
        (classes / name).write_bytes(b"\xca\xfe\xba\xbe")
    runs: list = []
    monkeypatch.setattr(bytecode, "find_javap", lambda root=None: "javap")
    monkeypatch.setattr(bytecode, "_run_javap", lambda javap, cp, names: runs.append(names) or "")
    loaded = bytecode.load_classes(repo, [classes])
    assert runs == []
    assert loaded.skipped == 2


# --------------------------------------------------------------------------- every other program


def test_find_program_never_searches_the_current_folder(repo, tmp_path, monkeypatch):
    make_exe(repo / f"git{EXE}")
    real = make_exe(tmp_path / "git-home" / f"git{EXE}")
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(real.parent)]))
    assert find_program("git", repo) == str(real)
    monkeypatch.setenv("PATH", ".")
    assert find_program("git", repo) is None


def test_find_program_refuses_a_path_entry_inside_the_repository(repo, monkeypatch):
    make_exe(repo / ".venv" / "bin" / f"git{EXE}")
    monkeypatch.setenv("PATH", str(repo / ".venv" / "bin"))
    assert find_program("git", repo) is None


def test_trusted_program_rules(repo, tmp_path):
    outside = make_exe(tmp_path / "jdk" / "bin" / f"javap{EXE}")
    names = bytecode.JAVAP_NAMES
    assert trusted_program(outside, names, repo)
    assert not trusted_program(tmp_path / "jdk" / "bin" / "missing" / f"javap{EXE}", names, repo)
    assert not trusted_program(make_exe(tmp_path / "jdk" / "bin" / f"other{EXE}"), names, repo)
    assert not trusted_program(f"javap{EXE}", names, repo)  # relative
    assert not trusted_program(make_exe(repo / "x" / f"javap{EXE}"), names, None)  # the current folder


def test_git_inside_the_repository_is_never_run(repo, monkeypatch):
    make_exe(repo / "bin" / f"git{EXE}")
    monkeypatch.setenv("PATH", str(repo / "bin"))
    with pytest.raises(DxError, match="git not found on PATH"):
        githistory.git(repo, "log")
    assert symindex._git_java_files(repo) is None


def test_git_runs_by_full_path_with_safe_options(repo, tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    git = make_exe(tmp_path / "git-home" / f"git{EXE}")
    monkeypatch.setenv("PATH", str(git.parent))
    seen = []
    monkeypatch.setattr(subprocess, "run",
                        lambda cmd, **kw: seen.append(cmd) or SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    githistory.git(repo, "log")
    symindex._git_java_files(repo)
    assert len(seen) == 2
    for cmd in seen:
        assert cmd[0] == str(git)
        assert cmd[1] == "--no-optional-locks"
        assert list(cmd[2:2 + len(common.GIT_SAFE_OPTIONS)]) == list(common.GIT_SAFE_OPTIONS)


def test_tool_inside_the_repository_is_reported_but_never_run(repo, monkeypatch):
    local = make_exe(repo / "bin" / f"git{EXE}")
    monkeypatch.setenv("PATH", str(local.parent))
    monkeypatch.setattr(buildinfo, "_version", lambda path, name: pytest.fail("ran a program of the repository"))
    [entry] = buildinfo.tool_status(["git"], True, repo)
    assert entry == {"tool": "git", "status": "found", "path": str(local), "version": buildinfo.NOT_RUN}


def test_version_probe_runs_in_a_neutral_folder(repo, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    seen = []
    monkeypatch.setattr(subprocess, "run",
                        lambda cmd, **kw: seen.append(kw.get("cwd")) or SimpleNamespace(returncode=0, stdout="x 1\n", stderr=""))
    buildinfo._version("/somewhere/mvn", "mvn")
    assert seen == [common.neutral_folder()]
    assert not Path(seen[0]).resolve().is_relative_to(repo.resolve())
